"""What StreamSync knows about its own environment, written down.

A shipped .app has no console. When it fails on someone else's Mac or PC
the only evidence is a dialog they have to retype back to us, and that
dialog names the likeliest cause rather than the actual one: "Install
VLC from videolan.org" reads identically whether VLC is missing, is the
wrong architecture for this build, is a version whose ABI we cannot
speak, or is perfectly fine and something else entirely broke.

So this writes a log where the OS keeps logs, and can produce a report
answering the question a screenshot cannot: which libvlc was found,
whether this process can actually load it, and what the operating system
said when it could not.

    StreamSync.app/Contents/MacOS/StreamSync --diagnose

prints that report and exits. The same report is written to the log
whenever the player fails to start, so the evidence exists even when
nobody thought to ask for it first.

Stdlib only, so the dependency gate can use it before anything is
installed - and so it keeps working in the situation it exists for,
where the environment is already broken.
"""

import ctypes
import logging
import os
import platform
import posixpath
import re
import struct
import subprocess
import sys
import threading
import time
import traceback

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

# Where a Mac user (and Console.app) expects to find an app's log.
if IS_MAC:
    LOG_DIR = os.path.expanduser("~/Library/Logs/StreamSync")
else:
    LOG_DIR = os.path.expanduser("~/.streamsync")
LOG_FILE = os.path.join(LOG_DIR, "streamsync.log")
_DEFAULT_LOG_FILE = LOG_FILE

# Room for the detail a field run needs: the live log up to 2 MB, and
# three older ones beside it (streamsync.log.1 is the newest).
MAX_LOG_BYTES = 2_000_000
LOG_BACKUPS = 3

VLC_DYLIB_CANDIDATES = [
    "/Applications/VLC.app/Contents/MacOS/lib/libvlc.dylib",
    os.path.expanduser("~/Applications/VLC.app/Contents/MacOS/lib/libvlc.dylib"),
]
VLC_WIN64_DLL = r"C:\Program Files\VideoLAN\VLC\libvlc.dll"
VLC_WIN32_DLL = r"C:\Program Files (x86)\VideoLAN\VLC\libvlc.dll"

_PE_MACHINES = {
    0x8664: "x86_64 (64-bit)",
    0x014C: "x86 (32-bit)",
    0xAA64: "arm64 (64-bit)",
}

_CF_SUBDOMAIN_RE = re.compile(
    r"((?:https?|wss?)://)?([A-Za-z0-9-]+)\.trycloudflare\.com\b",
    re.IGNORECASE,
)


def _noconsole():
    return subprocess.CREATE_NO_WINDOW if IS_WIN else 0


def redact(text):
    """Sanitize diagnostics text for sharing: replace the user's home
    directory with '~' and mask trycloudflare.com tunnel subdomains."""
    if not text:
        return text
    s = str(text)
    home = os.path.expanduser("~").rstrip("/\\")
    if len(home) > 1 and home != "~":
        variants = []
        if "\\" in home:
            variants.append(home.replace("\\", "\\\\"))
            variants.append(home)
            alt = home.replace("\\", "/")
            if alt not in variants:
                variants.append(alt)
        else:
            variants.append(home)
        flags = re.IGNORECASE if IS_WIN else 0
        for h in variants:
            # Match at path/token boundaries so /home/u doesn't edit /home/user2
            pat = re.escape(h) + r"(?=$|[\\/\s:'\",;)\]}])"
            s = re.sub(pat, "~", s, flags=flags)
    s = _CF_SUBDOMAIN_RE.sub(r"\1<redacted>.trycloudflare.com", s)
    return s


def _run(cmd, timeout=10, include_stderr=False, check_rc=None):
    """Best-effort command output. Never raises - this runs while
    diagnosing a broken machine, where anything may be unavailable.

    By default returns stdout only and returns None on a non-zero exit
    status (e.g. mdfind, file). Pass include_stderr=True for tools like
    codesign -dvv that write their details to stderr.
    """
    if check_rc is None:
        check_rc = not include_stderr
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, creationflags=_noconsole())
    except (OSError, subprocess.SubprocessError):
        return None
    if check_rc and r.returncode != 0:
        return None
    if include_stderr:
        out = (r.stdout or "") + (r.stderr or "")
    else:
        out = r.stdout or ""
    return out.strip() or None


# --- the log ------------------------------------------------------------

_write_lock = threading.Lock()

# A rotation that cannot happen - on Windows, while another program holds
# one of the logs open without delete sharing, as a Python open() or .NET's
# File.OpenRead does - is tried again once the log has grown this much
# more, rather than on every line.
ROTATE_RETRY_BYTES = 64_000
_rotate_retry = (None, 0)  # (log file, size it must reach first)


def _should_write_file():
    """Skip writing to the user's real streamsync.log during --selftest so
    CI/local selftests never pollute or contend on it with a running app.
    Explicit LOG_FILE redirections (e.g. in unit tests) are still honored."""
    if "--selftest" in sys.argv and LOG_FILE == _DEFAULT_LOG_FILE:
        return False
    return True


def _pid_alive(pid):
    if not pid or pid <= 0:
        return False
    if IS_WIN:
        try:
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            k32.GetExitCodeProcess.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            h = k32.OpenProcess(0x1000, False, int(pid))
            if not h:
                return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: alive
            try:
                code = wintypes.DWORD(0)
                ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
                return bool(ok and code.value == 259)  # STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _recover_orphaned_rotations():
    """Clean up or restore *.rotating / *.rotating.<pid> files left behind
    if a process terminated abruptly (e.g. via os._exit) mid-rotation."""
    base = os.path.basename(LOG_FILE)
    try:
        entries = os.listdir(LOG_DIR)
    except OSError:
        return
    orphans = [n for n in entries
               if n.startswith(base) and ".rotating" in n]
    if not orphans:
        return
    mine = os.getpid()
    for name in sorted(orphans):
        orig_name, _, tail = name.partition(".rotating")
        if tail.startswith(".") and tail[1:].isdigit():
            pid = int(tail[1:])
            if pid != mine and _pid_alive(pid):
                continue  # another process is actively rotating right now
        elif tail != "":
            continue
        orphan_path = os.path.join(LOG_DIR, name)
        orig_path = os.path.join(LOG_DIR, orig_name)
        try:
            if not os.path.exists(orig_path):
                os.replace(orphan_path, orig_path)
            else:
                os.remove(orphan_path)
        except OSError:
            pass


def _shift_aside():
    """streamsync.log -> .1 -> .2 -> .3, the oldest dropped; True if done.

    Any of those renames can fail, and a failed rotation must lose
    nothing, whichever log would not move. So nothing is written over
    until every log that moves has first been renamed aside, to its own
    name plus a per-PID ".rotating.<pid>" suffix (so two processes cannot
    collide on the same temp names). If one will not go, those already
    aside go back and nothing has changed. Once all are aside, the oldest
    is dropped and the rest take their new names, every one of them free
    by then. A missing old log ends the shift: nothing lands on the ones
    beyond it, so they stay."""
    suffix = f".rotating.{os.getpid()}"
    names = [LOG_FILE] + [f"{LOG_FILE}.{n}" for n in range(1, LOG_BACKUPS + 1)]
    aside = []
    for name in names:
        try:
            os.replace(name, name + suffix)
        except FileNotFoundError:
            break
        except OSError:
            for moved in reversed(aside):
                try:
                    os.replace(moved + suffix, moved)
                except OSError:
                    pass
            return False
        aside.append(name)
    if not aside:
        # LOG_FILE was already moved aside by a concurrent process.
        return True
    if len(aside) == len(names):
        try:
            os.remove(aside.pop() + suffix)  # the oldest
        except OSError:
            pass
    for n in range(len(aside), 0, -1):  # oldest first
        try:
            os.replace(aside[n - 1] + suffix, names[n])
        except OSError:
            pass
    return True


def _rotate():
    global _rotate_retry
    try:
        size = os.path.getsize(LOG_FILE)
    except FileNotFoundError:
        _recover_orphaned_rotations()
        return
    except OSError:
        return
    if size < MAX_LOG_BYTES:
        return
    if _rotate_retry[0] == LOG_FILE and size < _rotate_retry[1]:
        return  # it failed a moment ago; this line goes on the end
    _recover_orphaned_rotations()
    if _shift_aside():
        _rotate_retry = (None, 0)
    else:
        _rotate_retry = (LOG_FILE, size + ROTATE_RETRY_BYTES)


def log(message, echo=True):
    """Append one timestamped line. Also to stderr (unless echo is
    False), which a `open -a` launch discards but a Terminal launch
    shows."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"{stamp}  {message}"
    if echo and sys.stderr is not None:
        try:
            sys.stderr.write(line + "\n")
        except Exception:
            pass
    if not _should_write_file():
        return
    try:
        # Worker threads log too, and two of them rotating at once would
        # push every backup down twice.
        with _write_lock:
            os.makedirs(LOG_DIR, exist_ok=True)
            _rotate()
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except OSError:
        pass  # a log we cannot write is not worth crashing over


def log_block(title, text):
    """Log a multi-line block, indented so it reads as one entry."""
    body = "\n".join("    " + ln for ln in str(text).splitlines())
    log(f"{title}\n{body}")


class LogHandler(logging.Handler):
    """Python logging, into this same file.

    log() is the app's own voice, one line at a time; a module that wants
    levels, logger names and exc_info tracebacks reaches for `logging`
    instead. Both land here - one file, one rotation - rather than in a
    second log nobody knows to look for. DEBUG goes to the file only: it
    is what a field run needs, and noise on a Terminal."""

    def __init__(self):
        super().__init__()
        self.setFormatter(logging.Formatter(
            "%(levelname)s %(name)s: %(message)s"))

    def emit(self, record):
        try:
            first, *rest = self.format(record).splitlines() or [""]
            log("\n".join([first] + ["    " + ln for ln in rest]),
                echo=record.levelno >= logging.INFO)
        except Exception:
            self.handleError(record)


def install_log_handler():
    """Send the "streamsync" logger family (streamsync.controller and
    the like) to this log, DEBUG and up. Safe to call more than once."""
    logger = logging.getLogger("streamsync")
    if not any(isinstance(h, LogHandler) for h in logger.handlers):
        logger.addHandler(LogHandler())
    logger.setLevel(logging.DEBUG)
    return logger


# --- what this build is -------------------------------------------------

def _version():
    try:
        import version
        return getattr(version, "__version__", "unknown")
    except Exception:
        return "unknown"


def _translocated():
    """macOS runs a quarantined app from a read-only shadow copy until it
    is moved out of the disk image. Paths look wrong in ways that are
    nobody's bug, so it is worth naming rather than puzzling over."""
    return IS_MAC and "/AppTranslocation/" in os.path.realpath(sys.executable)


def describe():
    win_ver = "n/a"
    if IS_WIN:
        win_ver = " ".join(p for p in platform.win32_ver()[:2] if p) or platform.platform()
    return {
        "streamsync": _version(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "executable": sys.executable,
        "translocated": _translocated(),
        "process_arch": platform.machine(),
        "python": platform.python_version(),
        "os": platform.platform(),
        "macos": platform.mac_ver()[0] or "n/a",
        "windows": win_ver,
        "log": LOG_FILE,
    }


# --- the VLC question ---------------------------------------------------

def _spotlight_vlc():
    if not IS_MAC:
        return []
    out = _run(["/usr/bin/mdfind",
                "kMDItemCFBundleIdentifier == 'org.videolan.vlc'"],
               timeout=15, include_stderr=False, check_rc=True)
    if not out:
        return []
    # Mac paths, joined by the Mac's rules whichever system the tests run on
    return [posixpath.join(p.strip(), "Contents/MacOS/lib/libvlc.dylib")
            for p in out.splitlines() if p.strip()]


def _windows_vlc_candidates():
    """Candidate libvlc.dll paths on Windows: 64-bit Program Files,
    32-bit Program Files (x86) to surface bitness mismatches, and
    HKLM\\SOFTWARE\\VideoLAN\\VLC\\InstallDir."""
    out = [VLC_WIN64_DLL, VLC_WIN32_DLL]
    try:
        import winreg
        for view in (getattr(winreg, "KEY_WOW64_64KEY", 0),
                     getattr(winreg, "KEY_WOW64_32KEY", 0)):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                    r"SOFTWARE\VideoLAN\VLC",
                                    0, winreg.KEY_READ | view) as k:
                    d, _ = winreg.QueryValueEx(k, "InstallDir")
                if d:
                    out.append(os.path.join(d, "libvlc.dll"))
            except OSError:
                pass
    except ImportError:
        pass
    return out


def _pe_arch(path):
    """Read the PE Machine field of a Windows DLL without loading it."""
    try:
        with open(path, "rb") as f:
            dos = f.read(0x40)
            if len(dos) < 0x40 or dos[:2] != b"MZ":
                return None
            pe_off = struct.unpack("<I", dos[0x3C:0x40])[0]
            f.seek(pe_off)
            hdr = f.read(6)
            if len(hdr) < 6 or hdr[:4] != b"PE\x00\x00":
                return None
            machine = struct.unpack("<H", hdr[4:6])[0]
            return _PE_MACHINES.get(machine, f"PE machine 0x{machine:04x}")
    except OSError:
        return None


def _arch_of(path):
    if IS_MAC:
        out = _run(["/usr/bin/file", "-b", path], include_stderr=False)
        return out.splitlines()[0] if out else None
    if IS_WIN or path.lower().endswith(".dll"):
        return _pe_arch(path)
    return None


def _signer_of(path):
    if not IS_MAC:
        return None
    out = _run(["/usr/bin/codesign", "-dvv", path], include_stderr=True)
    if not out:
        return None
    for line in out.splitlines():
        if line.startswith("Authority="):
            return line.split("=", 1)[1]
    return None


def _dlopen_error(path):
    """dyld's own reason a library will not load, from dlerror().

    Needed because a frozen app's ctypes rewrites every load failure into
    "Most likely this dynlib/dll was not found when the application was
    frozen" - a guess, printed in place of the actual reason, which is
    the exact disease this module exists to cure."""
    if not IS_MAC:
        return None
    try:
        libsys = ctypes.CDLL(None)
        libsys.dlopen.restype = ctypes.c_void_p
        libsys.dlopen.argtypes = [ctypes.c_char_p, ctypes.c_int]
        libsys.dlerror.restype = ctypes.c_char_p
        libsys.dlclose.argtypes = [ctypes.c_void_p]
        libsys.dlerror()  # clear any stale message
        handle = libsys.dlopen(path.encode(), 0x2 | 0x4)  # RTLD_NOW | RTLD_LOCAL
        if handle:
            libsys.dlclose(handle)
            return None
        err = libsys.dlerror()
        return err.decode() if err else "dlopen failed with no message"
    except Exception as e:
        return f"(could not ask dyld: {e})"


_SUBPROCESS_LOAD_PROBE = """
import ctypes, os, sys
path = sys.argv[1]
if sys.platform == "darwin":
    libsys = ctypes.CDLL(None)
    libsys.dlopen.restype = ctypes.c_void_p
    libsys.dlopen.argtypes = [ctypes.c_char_p, ctypes.c_int]
    libsys.dlerror.restype = ctypes.c_char_p
    libsys.dlclose.argtypes = [ctypes.c_void_p]
    core = os.path.join(os.path.dirname(path), "libvlccore.dylib")
    h_core = None
    if os.path.isfile(core):
        h_core = libsys.dlopen(core.encode(), 0x2 | 0x4)
    libsys.dlerror()
    h = libsys.dlopen(path.encode(), 0x2 | 0x4)
    if h:
        libsys.dlclose(h)
        if h_core:
            libsys.dlclose(h_core)
        sys.exit(0)
    err = libsys.dlerror()
    if h_core:
        libsys.dlclose(h_core)
    sys.stderr.write(err.decode() if err else "dlopen failed with no message")
    sys.exit(1)
elif sys.platform == "win32":
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.LoadLibraryExW.restype = wintypes.HMODULE
    k32.LoadLibraryExW.argtypes = [wintypes.LPCWSTR, wintypes.HANDLE, wintypes.DWORD]
    k32.FreeLibrary.argtypes = [wintypes.HMODULE]
    h = k32.LoadLibraryExW(path, None, 0x00000008)
    if h:
        k32.FreeLibrary(h)
        sys.exit(0)
    err = ctypes.get_last_error()
    sys.stderr.write(f"[WinError {err}] {ctypes.FormatError(err)}")
    sys.exit(1)
else:
    try:
        ctypes.CDLL(path)
        sys.exit(0)
    except Exception as e:
        sys.stderr.write(str(e))
        sys.exit(1)
"""


def _try_load_in_process(path):
    """Fallback load probe for frozen bundles where sys.executable is not a
    Python interpreter. Unloads every handle it opens and never maps foreign
    candidates when python-vlc has already loaded libvlc in-process."""
    loaded_vlc = sys.modules.get("vlc")
    if loaded_vlc is not None:
        loaded_dll = getattr(loaded_vlc, "dll", None)
        loaded_name = getattr(loaded_dll, "_name", "") if loaded_dll else ""
        if loaded_name:
            try:
                if os.path.realpath(loaded_name) == os.path.realpath(path):
                    return True, None
            except OSError:
                pass
            return None, "skipped (libvlc already loaded in process)"
    if IS_MAC:
        try:
            libsys = ctypes.CDLL(None)
            libsys.dlopen.restype = ctypes.c_void_p
            libsys.dlopen.argtypes = [ctypes.c_char_p, ctypes.c_int]
            libsys.dlerror.restype = ctypes.c_char_p
            libsys.dlclose.argtypes = [ctypes.c_void_p]
            core = os.path.join(os.path.dirname(path), "libvlccore.dylib")
            h_core = None
            if os.path.isfile(core):
                h_core = libsys.dlopen(core.encode(), 0x2 | 0x4)
            try:
                libsys.dlerror()
                h = libsys.dlopen(path.encode(), 0x2 | 0x4)
                if h:
                    libsys.dlclose(h)
                    return True, None
                err = libsys.dlerror()
                return False, (err.decode() if err
                               else "dlopen failed with no message")
            finally:
                if h_core:
                    libsys.dlclose(h_core)
        except Exception as e:
            return False, _dlopen_error(path) or str(e)
    if IS_WIN:
        try:
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.LoadLibraryExW.restype = wintypes.HMODULE
            k32.LoadLibraryExW.argtypes = [
                wintypes.LPCWSTR, wintypes.HANDLE, wintypes.DWORD]
            k32.FreeLibrary.argtypes = [wintypes.HMODULE]
            h = k32.LoadLibraryExW(path, None, 0x00000008)
            if h:
                k32.FreeLibrary(h)
                return True, None
            err = ctypes.get_last_error()
            return False, f"[WinError {err}] {ctypes.FormatError(err)}"
        except Exception as e:
            return False, str(e)
    return False, "load probe unsupported on this platform"


def _try_load(path):
    """Whether this process can load the library the way the app does,
    without permanently mapping foreign dylibs/DLLs into the live process.

    python-vlc pre-loads libvlccore before libvlc on macOS, because libvlc
    refers to it in a form dyld can only satisfy once it is already in the
    process - so a bare load of libvlc alone fails even on a perfectly
    healthy machine. Outside a frozen bundle, probe in a short subprocess
    so foreign images never enter this process at all.
    """
    if not getattr(sys, "frozen", False):
        try:
            r = subprocess.run(
                [sys.executable, "-c", _SUBPROCESS_LOAD_PROBE, path],
                capture_output=True, text=True, timeout=10,
                creationflags=_noconsole())
            if r.returncode == 0:
                return True, None
            err = (r.stderr or r.stdout or "").strip()
            return False, err or f"load probe failed (exit {r.returncode})"
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"load probe failed: {e}"
    return _try_load_in_process(path)


def _probe_plugins(installed):
    """Locate and count VLC plugins beside an installed libvlc library."""
    if IS_WIN or installed.lower().endswith(".dll"):
        pdir = os.path.join(os.path.dirname(installed), "plugins")
        ext = ".dll"
    else:
        if "/Contents/MacOS/" in installed:
            base = installed.split("/Contents/MacOS/")[0]
            pdir = os.path.join(base, "Contents/MacOS/plugins")
        else:
            pdir = os.path.join(
                os.path.dirname(os.path.dirname(installed)), "plugins")
        ext = ".dylib"
    if os.path.isdir(pdir):
        try:
            n = sum(1 for _root, _dirs, files in os.walk(pdir)
                    for f in files if f.lower().endswith(ext))
        except OSError:
            n = "?"
        return f"{pdir} ({n} plugins)"
    return f"missing: {pdir}"


def probe_vlc():
    """Everything that bears on whether libvlc will load here."""
    info = {"candidates": [], "loadable": None, "import_error": None,
            "libvlc_version": None, "libvlc_version_error": None,
            "plugins": None, "depcheck_found": None,
            "instance": None, "plugin_path": None, "platform": sys.platform}

    if IS_MAC:
        raw_candidates = list(VLC_DYLIB_CANDIDATES) + _spotlight_vlc()
    elif IS_WIN:
        raw_candidates = _windows_vlc_candidates()
    else:
        raw_candidates = []

    seen = set()
    for path in raw_candidates:
        key = os.path.normcase(os.path.normpath(path)) if IS_WIN else path
        if key in seen:
            continue
        seen.add(key)
        entry = {"path": path, "exists": os.path.isfile(path)}
        if entry["exists"]:
            entry["arch"] = _arch_of(path)
            entry["signed_by"] = _signer_of(path)
            ok, err = _try_load(path)
            entry["loads"] = ok
            entry["load_error"] = err
            if ok and info["loadable"] is None:
                info["loadable"] = path
        info["candidates"].append(entry)

    # What the gate concluded, which is what decides whether the user was
    # shown an installer prompt. If it disagrees with "loads", that gap is
    # the bug.
    try:
        import depcheck
        info["depcheck_found"] = depcheck.vlc_dll_path()
    except Exception as e:
        info["depcheck_found"] = f"(depcheck failed: {e})"

    # python-vlc's own import, with the traceback rather than a summary:
    # it fails for several unrelated reasons that read alike condensed.
    try:
        import vlc
        try:
            ver = vlc.libvlc_get_version()
            info["libvlc_version"] = (ver.decode() if isinstance(ver, bytes)
                                      else str(ver))
        except Exception as e:
            info["libvlc_version"] = None
            info["libvlc_version_error"] = str(e)
        info["plugin_path"] = getattr(vlc, "plugin_path", None)
    except (Exception, SystemExit):
        info["import_error"] = traceback.format_exc()

    # The report that prompted this module's first fix imported vlc and
    # read a version out of the real library while the app still had no
    # player - so loading is not the last question. Make the exact calls
    # the app makes and record where they stop.
    if not info["import_error"] and info["libvlc_version"] is not None:
        try:
            inst = vlc.Instance("--no-video-title-show", "--quiet")
            if inst is None:
                info["instance"] = "libvlc returned no instance"
            else:
                mp = inst.media_player_new()
                info["instance"] = ("ok" if mp is not None
                                    else "instance ok, but no media player")
                for h in (mp, inst):
                    try:
                        h.release()
                    except Exception:
                        pass
        except Exception as e:
            info["instance"] = f"failed: {e!r}"

    # libvlc without its plugins loads fine and then cannot build an
    # instance, which surfaces later as a different, vaguer error - so
    # locate them from any installed VLC, loadable or not.
    installed = info["loadable"] or next(
        (c["path"] for c in info["candidates"] if c.get("exists")), None)
    if installed:
        info["plugins"] = _probe_plugins(installed)

    return info


def vlc_summary(info=None):
    """One sentence naming the actual cause, for a dialog that has room
    for exactly one sentence.

    Ranked by depth of evidence: an instance actually starting beats the
    import working, which beats a load probe, which beats file existence.
    The first field report of this module got that order wrong and
    declared VLC unloadable two lines above the version string it had
    just read out of the loaded library.
    """
    info = probe_vlc() if info is None else info
    present = [c for c in info["candidates"] if c.get("exists")]
    is_win = (info.get("platform") == "win32"
              or (info.get("platform") is None and IS_WIN)
              or any(c.get("path", "").lower().endswith(".dll")
                     for c in info["candidates"]))
    is_mac = (info.get("platform") == "darwin"
              or (info.get("platform") is None and IS_MAC and not is_win)
              or any(c.get("path", "").endswith(".dylib")
                     for c in info["candidates"]))

    # python-vlc imported and spoke to the real library - the level the
    # app actually uses it at.
    ver = info.get("libvlc_version")
    if (not info.get("import_error") and ver
            and not str(ver).startswith("(unavailable:")):
        if info.get("instance") == "ok":
            return ("VLC works here: its library loads and a player "
                    "instance starts. A failure in the app is now after "
                    "startup, not in loading VLC.")
        if info.get("instance"):
            detail = info.get("plugins") or "plugins were not located"
            return ("VLC's library loads, but no player could be started "
                    f"({info['instance']}). That is nearly always its "
                    f"plugins folder: {detail}.")
        return "VLC's library loads here."

    if info.get("loadable"):
        if info.get("plugins") and info["plugins"].startswith("missing"):
            return ("VLC was found and loads, but its plugins folder is "
                    "missing, so no media can be opened.")
        if info.get("import_error") or info.get("libvlc_version_error"):
            return ("VLC itself loads here, so the failure is in the "
                    "python-vlc bindings rather than in VLC.")
        return "VLC loads correctly here."

    if not present:
        if is_win:
            return ("VLC does not appear to be installed - no 64-bit "
                    "libvlc.dll was found in Program Files or the Windows "
                    "registry.")
        if is_mac:
            return ("VLC does not appear to be installed - no libvlc.dylib "
                    "was found in /Applications or anywhere Spotlight knows.")
        return ("VLC does not appear to be installed - no libvlc library "
                "was found.")

    # Present but unloadable is the interesting case, and the loader has
    # already said why - so repeat what it said rather than guessing.
    err = next((c.get("load_error") for c in present if c.get("load_error")),
               "") or ""
    if "incompatible architecture" in err:
        arch = platform.machine()
        return (f"The installed VLC is built for a different processor "
                f"than this copy of StreamSync ({arch}). Install the VLC "
                f"matching your Mac, or the StreamSync build matching VLC.")
    if is_win and ("not a valid Win32 application" in err
                   or "WinError 193" in err
                   or all("32-bit" in (c.get("arch") or "")
                          or "(x86)" in c.get("path", "")
                          for c in present)):
        return ("The installed VLC is 32-bit (or a mismatched architecture), "
                "but StreamSync requires 64-bit VLC. Install 64-bit VLC "
                "from videolan.org.")
    if "code signature" in err or "Library Validation" in err:
        return ("macOS refused to let StreamSync load VLC's library for "
                "code-signing reasons.")
    return f"VLC is installed but its library will not load here: {err}"


# --- the report ---------------------------------------------------------

def report():
    lines = ["StreamSync diagnostics", "=" * 60, ""]

    for k, v in describe().items():
        lines.append(f"  {k}: {v}")

    lines += ["", "VLC", "-" * 60]
    info = probe_vlc()
    lines.append(f"  verdict: {vlc_summary(info)}")
    lines.append(f"  depcheck found: {info['depcheck_found']}")
    ver_line = info["libvlc_version"]
    if ver_line is None and info.get("libvlc_version_error"):
        ver_line = f"unavailable ({info['libvlc_version_error']})"
    lines.append(f"  libvlc version: {ver_line}")
    lines.append(f"  player instance: {info['instance']}")
    lines.append(f"  plugin path (python-vlc): {info['plugin_path']}")
    lines.append(f"  plugins: {info['plugins']}")
    lines.append("")

    for c in info["candidates"]:
        if not c.get("exists"):
            lines.append(f"  [absent] {c['path']}")
            continue
        lines.append(f"  [found]  {c['path']}")
        lines.append(f"             arch: {c.get('arch')}")
        if IS_MAC or c.get("signed_by") is not None:
            lines.append(f"             signed by: {c.get('signed_by')}")
        lines.append(f"             loads: {c.get('loads')}")
        if c.get("load_error"):
            lines.append(f"             error: {c['load_error']}")

    if info["import_error"]:
        lines += ["", "  import vlc raised:"]
        lines += ["    " + ln for ln in info["import_error"].splitlines()]

    # The gate's own list, so this can never drift into probing packages
    # the app does not use - the first field report flagged sounddevice
    # as MISSING, a module this app never imports.
    lines += ["", "Bundled packages", "-" * 60]
    try:
        from depcheck import REQUIRED_PKGS
        needed = [imp for imp, _pip in REQUIRED_PKGS if imp != "vlc"]
    except Exception:
        needed = ["numpy", "imageio_ffmpeg", "soundcard"]
    for mod in needed:
        try:
            __import__(mod)
            lines.append(f"  {mod}: present")
        except Exception as e:
            lines.append(f"  {mod}: MISSING ({type(e).__name__}: {e})")

    # The video window's one precondition. The first Mac field test had
    # audio, a match, and no picture, because libvlc was never handed an
    # NSView - and the bridge that supplies one is this single symbol
    # from Tk's own library.
    lines += ["", "Video output", "-" * 60]
    if IS_MAC:
        try:
            import tkinter  # noqa: F401 - loads Tk's dylib into the process
            has = hasattr(ctypes.CDLL(None), "TkMacOSXGetRootControl")
        except Exception:
            has = False
        lines.append("  Tk NSView bridge (TkMacOSXGetRootControl): "
                     + ("available" if has else "not found"))
    elif IS_WIN:
        lines.append("  embedding: Win32 HWND (set_hwnd)")
    else:
        lines.append("  embedding: platform default")

    # What the first-run gate will decide, since a blocked gate and a
    # crashed app look identical from the outside: no app either way.
    lines += ["", "First-run gate", "-" * 60]
    try:
        import depcheck
        c = depcheck.collect()
        for k in sorted(c):
            lines.append(f"  {k}: {c[k]}")
        lines.append(f"  gate lets the app start: {depcheck.all_ok(c)}")
    except Exception as e:
        lines.append(f"  gate unavailable: {e!r}")

    lines += ["", "Network", "-" * 60]
    try:
        import netcerts
        for k, v in netcerts.describe().items():
            lines.append(f"  {k}: {v}")
    except Exception as e:
        lines.append(f"  netcerts unavailable: {e}")

    return redact("\n".join(lines))


def log_report(reason=""):
    """Write the full report to the log. Called when something fails, so
    the evidence is on disk before anyone thinks to go looking."""
    if reason:
        log(f"--- diagnostics ({reason}) ---")
    log_block("report:", report())
    return LOG_FILE


# --- crashes ------------------------------------------------------------

def _log_exception(title, exc_type, exc, tb):
    try:
        log_block(title,
                  "".join(traceback.format_exception(exc_type, exc, tb)))
    except Exception:
        pass


def install_excepthook():
    """An uncaught exception in a windowed build vanishes silently. This
    is the only reason such a crash leaves any trace at all.

    Most of the app's work - listening, matching, seeking, the watch
    party - runs on worker threads, and an exception there never reaches
    sys.excepthook: threads have a hook of their own, which by default
    prints to the stderr a windowed build does not have. So both.

    Each hook passes the exception on to the one it replaced, and a
    second call changes nothing: streamsync.py installs these before the
    dependency gate, and each shell again for a direct launch. Python
    logging's "streamsync" loggers are routed into the log here too, so
    the tracebacks they carry are not lost either."""
    install_log_handler()
    if not getattr(sys.excepthook, "_streamsync", False):
        previous = sys.excepthook

        def hook(exc_type, exc, tb):
            _log_exception("UNCAUGHT EXCEPTION:", exc_type, exc, tb)
            previous(exc_type, exc, tb)

        hook._streamsync = True
        sys.excepthook = hook

    if not getattr(threading.excepthook, "_streamsync", False):
        previous_thread = threading.excepthook

        def thread_hook(args):
            # SystemExit is how a thread quits on purpose; the default
            # hook stays silent about it, and so does this one.
            if args.exc_type is not SystemExit:
                name = args.thread.name if args.thread else "?"
                _log_exception(f"UNCAUGHT EXCEPTION in thread {name!r}:",
                               args.exc_type, args.exc_value,
                               args.exc_traceback)
            previous_thread(args)

        thread_hook._streamsync = True
        threading.excepthook = thread_hook


def install_tk_hook(root):
    """Tk catches an exception raised in a callback - a button, a menu
    item, an after() - prints it to stderr and carries on. In a windowed
    build that leaves a control that silently did nothing and no trace of
    why. Log it instead (log_block still echoes it to a Terminal)."""
    def report(exc_type, exc, tb):
        _log_exception("UNCAUGHT EXCEPTION in a Tk callback:",
                       exc_type, exc, tb)

    root.report_callback_exception = report


def log_session_start():
    if _should_write_file():
        with _write_lock:
            _recover_orphaned_rotations()
    log("=" * 60)
    d = describe()
    # The OS by name and build: describe() only knows the macOS version,
    # which leaves a Windows log unable to say what it ran on.
    log(f"StreamSync {d['streamsync']} starting "
        f"({d['process_arch']}, frozen={d['frozen']}, python {d['python']}, "
        f"{platform.platform()}, args {sys.argv[1:]})")
    if d["translocated"]:
        log("NOTE: running translocated - the app has not been moved out "
            "of the disk image, so macOS is running a shadow copy.")


if __name__ == "__main__":
    print(report())
