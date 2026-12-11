"""First-run dependency gate for StreamSync.

Checks - before the app itself loads - that VLC, the bundled ffmpeg and
the required Python packages are present, and offers one-click fixes:
pip for Python packages, winget (Windows' built-in, signature-verified
package manager) for VLC. Stdlib-only on purpose: it must run even when
none of the app's packages are installed yet.
"""

import importlib.util
import os
import platform
import queue
import shutil
import struct
import subprocess
import sys
import threading

# (import name, pip spec)
REQUIRED_PKGS = [
    ("numpy", "numpy"),
    ("imageio_ffmpeg", "imageio-ffmpeg"),
    ("vlc", "python-vlc"),
    ("soundcard", "soundcard==0.4.6"),
    ("websockets", "websockets"),   # watch parties
    ("certifi", "certifi"),         # CA bundle for verified HTTPS
]

IS_MAC = sys.platform == "darwin"
VLC64_DLL = r"C:\Program Files\VideoLAN\VLC\libvlc.dll"
VLC32_DLL = r"C:\Program Files (x86)\VideoLAN\VLC\libvlc.dll"
VLC_MAC_DYLIBS = [
    "/Applications/VLC.app/Contents/MacOS/lib/libvlc.dylib",
    os.path.expanduser("~/Applications/VLC.app/Contents/MacOS/lib/libvlc.dylib"),
]
TAP_MACOS = (14, 2)  # Core Audio taps - "This Mac's sound" (audio_capture.py)
# An .app launched from Finder inherits a minimal PATH (no ~/.zprofile), so
# Homebrew's bin is missing from it - look in its two standard locations.
BREW_PATHS = ["/opt/homebrew/bin/brew", "/usr/local/bin/brew"]
VLC_SITE = ("https://www.videolan.org/vlc/download-macosx.html" if IS_MAC
            else "https://www.videolan.org/vlc/download-windows.html")

if IS_MAC:
    UI_FONT, MONO_FONT = ("Helvetica Neue", 13, "bold"), ("Menlo", 11)
elif sys.platform == "win32":
    UI_FONT, MONO_FONT = ("Segoe UI", 10, "bold"), ("Consolas", 9)
else:
    UI_FONT, MONO_FONT = ("DejaVu Sans", 10, "bold"), ("DejaVu Sans Mono", 9)

_DEMO_NO_VLC = False  # test hook

_MACHO_CPU_ARCHS = {
    0x01000007: "x86_64",
    0x0100000C: "arm64",
}


def _noconsole():
    return subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def frozen():
    return bool(getattr(sys, "frozen", False))


def missing_packages():
    if frozen():
        return []
    return [pip for mod, pip in REQUIRED_PKGS
            if importlib.util.find_spec(mod) is None]


def _macho_archs(path):
    """Architectures present in a Mach-O thin or universal binary, or None
    if the file is not a recognized Mach-O image."""
    try:
        with open(path, "rb") as f:
            head = f.read(8)
            if len(head) < 8:
                return None
            magic_be, second_be = struct.unpack(">II", head)
            if magic_be == 0xCAFEBABE:  # FAT_MAGIC (universal 32-bit offsets)
                n = min(second_be, 32)
                archs = set()
                for _ in range(n):
                    rec = f.read(20)
                    if len(rec) < 20:
                        break
                    cputype = struct.unpack(">I", rec[:4])[0]
                    if cputype in _MACHO_CPU_ARCHS:
                        archs.add(_MACHO_CPU_ARCHS[cputype])
                return archs
            if magic_be == 0xCAFEBABF:  # FAT_MAGIC_64 (universal 64-bit offsets)
                n = min(second_be, 32)
                archs = set()
                for _ in range(n):
                    rec = f.read(32)
                    if len(rec) < 32:
                        break
                    cputype = struct.unpack(">I", rec[:4])[0]
                    if cputype in _MACHO_CPU_ARCHS:
                        archs.add(_MACHO_CPU_ARCHS[cputype])
                return archs
            magic_le, cputype_le = struct.unpack("<II", head)
            if magic_le == 0xFEEDFACF:  # MH_MAGIC_64 (little-endian)
                return ({_MACHO_CPU_ARCHS[cputype_le]}
                        if cputype_le in _MACHO_CPU_ARCHS else set())
            if magic_be == 0xFEEDFACF:  # MH_MAGIC_64 (big-endian)
                return ({_MACHO_CPU_ARCHS[second_be]}
                        if second_be in _MACHO_CPU_ARCHS else set())
            if magic_le == 0xFEEDFACE or magic_be == 0xFEEDFACE:  # 32-bit Mach-O
                return set()
    except OSError:
        return None
    return None


def _mac_arch_matches(path):
    """True if `path` contains a Mach-O slice matching this process's arch."""
    want = platform.machine().lower()
    archs = _macho_archs(path)
    if archs is not None:
        return want in archs
    try:
        r = subprocess.run(["/usr/bin/lipo", "-archs", path],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            return want in r.stdout.split()
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def _mac_plugins_dir(dylib_path):
    """Expected Contents/MacOS/plugins directory for a macOS libvlc.dylib."""
    return os.path.join(os.path.dirname(os.path.dirname(dylib_path)), "plugins")


def _mac_vlc_ok(dylib_path):
    """True if `dylib_path` exists, matches this CPU arch, and has plugins."""
    return (os.path.isfile(dylib_path)
            and _mac_arch_matches(dylib_path)
            and os.path.isdir(_mac_plugins_dir(dylib_path)))


def _mac_vlc_from_spotlight():
    """Ask Spotlight for VLC.app installs outside /Applications."""
    try:
        r = subprocess.run(
            ["/usr/bin/mdfind",
             "kMDItemCFBundleIdentifier == 'org.videolan.vlc'"],
            capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    out = []
    for app in r.stdout.splitlines():
        app = app.strip()
        if app:
            out.append(os.path.join(app, "Contents/MacOS/lib/libvlc.dylib"))
    return out


def _mac_vlc_candidates():
    seen = set()
    out = []
    for p in list(VLC_MAC_DYLIBS) + _mac_vlc_from_spotlight():
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def vlc_dll_path():
    """Path to a loadable libvlc matching this process's architecture, or None."""
    if _DEMO_NO_VLC:
        return None
    if IS_MAC:
        for p in _mac_vlc_candidates():
            if _mac_vlc_ok(p):
                return p
        return None
    is_64 = sys.maxsize > 2**32
    if is_64:
        if os.path.isfile(VLC64_DLL):
            return VLC64_DLL
        try:
            import winreg
            # 64-bit registry view only: a 32-bit VLC can't load into 64-bit Python
            flags = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0)
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SOFTWARE\VideoLAN\VLC", 0, flags) as k:
                d, _ = winreg.QueryValueEx(k, "InstallDir")
            p = os.path.join(d, "libvlc.dll")
            if os.path.isfile(p):
                return p
        except (OSError, ImportError):  # ImportError: no winreg off Windows
            pass
        return None
    # 32-bit Python cannot load 64-bit libvlc.dll
    if os.path.isfile(VLC32_DLL):
        return VLC32_DLL
    try:
        import winreg
        flags = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_32KEY", 0)
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\VideoLAN\VLC", 0, flags) as k:
            d, _ = winreg.QueryValueEx(k, "InstallDir")
        p = os.path.join(d, "libvlc.dll")
        if os.path.isfile(p):
            return p
    except (OSError, ImportError):
        pass
    return None


def _vlc_loads(dll):
    """Whether this libvlc loads into this process: the very call
    python-vlc makes for PYTHON_VLC_LIB_PATH."""
    try:
        import ctypes
        ctypes.CDLL(dll)
        return True
    except OSError:
        return False


def configure_vlc_env(dll=None):
    """Export PYTHON_VLC_LIB_PATH and PYTHON_VLC_MODULE_PATH when VLC is
    found outside python-vlc's standard path and the env vars aren't set."""
    if dll is None:
        dll = vlc_dll_path()
    if not dll:
        return False
    if IS_MAC:
        if os.path.normpath(dll) == os.path.normpath(VLC_MAC_DYLIBS[0]):
            return False
        plugins = _mac_plugins_dir(dll)
    else:
        std_dll = VLC64_DLL if sys.maxsize > 2**32 else VLC32_DLL
        if (os.path.normcase(os.path.normpath(dll))
                == os.path.normcase(os.path.normpath(std_dll))):
            return False
        p = os.path.join(os.path.dirname(dll), "plugins")
        plugins = p if os.path.isdir(p) else os.path.dirname(dll)
    changed = False
    if not os.environ.get("PYTHON_VLC_LIB_PATH"):
        if IS_MAC:
            # python-vlc skips preloading libvlccore.dylib when
            # PYTHON_VLC_LIB_PATH is set, causing @rpath/libvlccore.dylib
            # load failure and sys.exit(1) unless libvlccore is loaded first.
            core = os.path.join(os.path.dirname(dll), "libvlccore.dylib")
            if os.path.isfile(core):
                try:
                    import ctypes
                    ctypes.CDLL(core)
                except OSError:
                    pass
        # Only a library that loads is named: python-vlc ends the whole
        # process (sys.exit) when the one it is pointed at does not, which
        # nothing catches - the app would just not open, with no message.
        # Left to look for VLC itself, it raises instead, and the app says
        # what is wrong.
        if not _vlc_loads(dll):
            return False
        os.environ["PYTHON_VLC_LIB_PATH"] = dll
        changed = True
    if not os.environ.get("PYTHON_VLC_MODULE_PATH") and os.path.isdir(plugins):
        os.environ["PYTHON_VLC_MODULE_PATH"] = plugins
        changed = True
    return changed


def system_audio():
    """macOS only: can StreamSync hear this Mac's sound by itself? "ok";
    "build" from a source checkout whose sstap helper is not built yet;
    "missing" in a frozen app whose bundled sstap is missing or not
    executable; "old" before macOS 14.2, which has no audio taps. None
    off macOS.

    The same rules as audio_capture's, repeated here because this file
    stays stdlib-only and audio_capture needs numpy.
    """
    if not IS_MAC:
        return None
    try:
        version = tuple(int(p) for p in platform.mac_ver()[0].split(".")[:2])
    except ValueError:
        version = (0, 0)
    if version < TAP_MACOS:
        return "old"
    if frozen():
        bundled = os.path.join(os.path.dirname(sys.executable), "sstap")
        if not os.access(bundled, os.X_OK):
            return "missing"
    else:
        here = os.path.dirname(os.path.abspath(__file__))
        if not os.access(os.path.join(here, "mac", "build", "sstap"), os.X_OK):
            return "build"
    return "ok"


def ffmpeg_ok():
    """True/False, or None if imageio-ffmpeg isn't installed yet."""
    if not frozen() and importlib.util.find_spec("imageio_ffmpeg") is None:
        return None
    try:
        import imageio_ffmpeg
        r = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-version"],
                           capture_output=True, timeout=15,
                           creationflags=_noconsole())
        return r.returncode == 0
    except Exception:
        return False


def pkgmgr_path():
    """Path to Homebrew (macOS) / winget (Windows), or None.

    Returns a full path rather than a bare name: with Finder's minimal PATH
    neither the lookup nor a later subprocess call would find brew by name.
    """
    found = shutil.which("brew" if IS_MAC else "winget")
    if found or not IS_MAC:
        return found
    return next((p for p in BREW_PATHS if os.path.isfile(p)), None)


def _pip_install_cmd(pkgs):
    """Build the pip install command, preferring requirements.txt and
    constraints.txt when they sit beside depcheck.py."""
    here = os.path.dirname(os.path.abspath(__file__))
    req = os.path.join(here, "requirements.txt")
    con = os.path.join(here, "constraints.txt")
    cmd = [sys.executable, "-m", "pip", "install",
           "--disable-pip-version-check"]
    if os.path.isfile(req):
        cmd += ["-r", req]
        if os.path.isfile(con):
            cmd += ["-c", con]
        return cmd
    return cmd + list(pkgs)


def collect():
    pkgs = missing_packages()
    vlc = vlc_dll_path()
    vlc_wrong_arch = False
    if IS_MAC and vlc is None and not _DEMO_NO_VLC:
        for p in _mac_vlc_candidates():
            if os.path.isfile(p) and not _mac_arch_matches(p):
                vlc_wrong_arch = True
                break
    return {
        "packages": pkgs,
        "vlc": vlc,
        "vlc32_only": (not IS_MAC and sys.maxsize > 2**32 and vlc is None
                       and os.path.isfile(VLC32_DLL)),
        "vlc_wrong_arch": vlc_wrong_arch,
        "ffmpeg": None if pkgs else ffmpeg_ok(),
        "pkgmgr": pkgmgr_path(),
        "sysaudio": system_audio(),
    }


def all_ok(c):
    return not c["packages"] and c["vlc"] is not None and c["ffmpeg"] is True


def ensure_ready(force_dialog=False):
    """Return True when the app may start. Shows a fix-it dialog if needed."""
    # DPI awareness before any Tk window (process-wide, one-shot)
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
    checks = collect()
    if all_ok(checks) and not force_dialog:
        configure_vlc_env(checks["vlc"])
        return True
    ok = _Dialog(checks).run()
    if ok:
        configure_vlc_env()
    return ok


def present_window(root):
    """Force a Tk window to actually draw itself before its mainloop.

    A packaged .app starts out behind whatever the user was looking at and
    without keyboard focus; on macOS that can leave Tk showing a titled but
    completely empty window, because the contents are never painted.
    Claiming focus and nudging the geometry once makes Aqua lay it out for
    real. The nudge still works on a resizable(False, False) window - that
    only stops the *user* dragging the frame, not a programmatic resize.
    """
    root.update_idletasks()
    if IS_MAC:
        w, h = root.winfo_reqwidth(), root.winfo_reqheight()
        root.geometry(f"{w}x{h + 1}")
        root.update_idletasks()
        root.geometry(f"{w}x{h}")
        root.lift()
        root.attributes("-topmost", True)
        root.after_idle(root.attributes, "-topmost", False)
        try:
            root.focus_force()
        except Exception:
            pass
    root.update()


class _Dialog:
    def __init__(self, checks, demo=False):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk = tk, ttk
        self.checks = checks
        self.demo = demo
        self.proceed = False
        self.q = queue.Queue()
        self._busy = False
        self._checking = False
        self._auto_after = None
        self._poll_after = None
        self._closed = False

        self.root = tk.Tk()
        self.root.title("StreamSync - first-run check")
        # Fixed-size everywhere except macOS, where leaving the window
        # resizable is the user's escape hatch if it ever comes up unpainted.
        self.root.resizable(IS_MAC, IS_MAC)
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        frm = ttk.Frame(self.root, padding=12)
        frm.grid(sticky="nsew")

        ttk.Label(frm, text="StreamSync needs a couple of things before it "
                            "can start:", font=UI_FONT
                  ).grid(row=0, column=0, columnspan=2, sticky="w")

        self.row_lbls = {}
        for i, key in enumerate(("packages", "vlc", "ffmpeg", "sysaudio"),
                                start=1):
            lbl = ttk.Label(frm, text="")
            lbl.grid(row=i, column=0, columnspan=2, sticky="w", pady=(6, 0))
            self.row_lbls[key] = lbl

        btns = ttk.Frame(frm)
        btns.grid(row=6, column=0, columnspan=2, sticky="w", pady=(10, 0))
        self.pip_btn = ttk.Button(btns, text="Install Python packages",
                                  command=self._fix_pip)
        self.pip_btn.pack(side="left")
        self.vlc_btn = ttk.Button(btns, text="Install VLC automatically",
                                  command=self._fix_vlc)
        self.vlc_btn.pack(side="left", padx=(8, 0))
        ttk.Button(btns, text="Open videolan.org",
                   command=self._open_vlc_site).pack(side="left", padx=(8, 0))

        self.out = tk.Text(frm, height=10, width=78, state="disabled",
                           font=MONO_FONT)
        self.out.grid(row=7, column=0, columnspan=2, pady=(10, 0))

        self.status = ttk.Label(frm, text="", foreground="#245")
        self.status.grid(row=8, column=0, columnspan=2, sticky="w", pady=(6, 0))

        bottom = ttk.Frame(frm)
        bottom.grid(row=9, column=0, columnspan=2, sticky="e", pady=(10, 0))
        self.recheck_btn = ttk.Button(bottom, text="Re-check",
                                      command=self._recheck)
        self.recheck_btn.pack(side="left", padx=(0, 8))
        self.cont_btn = ttk.Button(bottom, text="Start StreamSync",
                                   command=self._continue)
        self.cont_btn.pack(side="left")
        ttk.Button(bottom, text="Exit",
                   command=self._close).pack(side="left", padx=(8, 0))

        self._refresh()
        self._poll_after = self.root.after(120, self._poll)

    # ---------------------------------------------------------------- checks

    def _refresh(self):
        c = self.checks
        if frozen():
            app_name = "StreamSync.app" if IS_MAC else "StreamSync.exe"
            self.row_lbls["packages"].config(
                text=f"[OK] Python packages: bundled inside {app_name}")
        elif c["packages"]:
            self.row_lbls["packages"].config(
                text="[MISSING] Python packages: " + ", ".join(c["packages"]))
        else:
            self.row_lbls["packages"].config(text="[OK] Python packages: all installed")

        if c["vlc"]:
            self.row_lbls["vlc"].config(text=f"[OK] VLC: {c['vlc']}")
        elif c.get("vlc_wrong_arch"):
            self.row_lbls["vlc"].config(
                text=f"[MISSING] VLC: installed copy is built for a different "
                     f"processor ({platform.machine()} required)")
        elif c["vlc32_only"]:
            self.row_lbls["vlc"].config(
                text="[MISSING] VLC: only 32-bit found - 64-bit VLC is required")
        else:
            self.row_lbls["vlc"].config(
                text="[MISSING] VLC media player - get it at videolan.org/vlc")

        sysaudio = {
            "ok": "[OK] This Mac's sound: StreamSync hears it directly - "
                  "macOS asks once for permission",
            "build": "[BUILD ONCE] This Mac's sound: run sh mac/build_sstap.sh "
                     "(needs Xcode's command-line tools)",
            "missing": "[MISSING] This Mac's sound: bundled sstap helper is "
                       "missing or not executable",
            "old": "[NEEDS macOS 14.2] to hear this Mac's sound - before it, "
                   "use BlackHole (existential.audio/blackhole), picked under "
                   "Settings > Listen to",
        }
        self.row_lbls["sysaudio"].config(text=sysaudio.get(c["sysaudio"], ""))

        if c["ffmpeg"] is True:
            self.row_lbls["ffmpeg"].config(text="[OK] ffmpeg (bundled): working")
        elif c["ffmpeg"] is False:
            self.row_lbls["ffmpeg"].config(
                text="[PROBLEM] ffmpeg (bundled) failed to run - try reinstalling "
                     "the imageio-ffmpeg package")
        else:
            self.row_lbls["ffmpeg"].config(
                text="[  ] ffmpeg (bundled): checked after packages install")

        if self._busy:
            self.pip_btn.state(["disabled"])
            self.vlc_btn.state(["disabled"])
            self.recheck_btn.state(["disabled"])
            self.cont_btn.state(["disabled"])
            return

        state_pip = "!disabled" if (c["packages"] and not frozen()) else "disabled"
        self.pip_btn.state([state_pip])
        if c["vlc"]:
            self.vlc_btn.state(["disabled"])
        else:
            self.vlc_btn.state(["!disabled"])
            self.vlc_btn.config(text="Install VLC automatically"
                                if c["pkgmgr"] else "Download VLC...")
        self.recheck_btn.state(["disabled" if self._checking else "!disabled"])
        self.cont_btn.state(["!disabled"] if all_ok(c) else ["disabled"])
        if all_ok(c):
            self.status.config(
                text="Everything is in place - you're good to go.")

    def _recheck(self, auto=False):
        if self._closed or self._busy or self._checking:
            if auto and not self._closed and not self._busy:
                self._schedule_auto_recheck()
            return
        self._checking = True
        self.recheck_btn.state(["disabled"])

        def work():
            try:
                res = collect()
            except Exception:
                res = None
            self.q.put(("checks", res, auto))

        threading.Thread(target=work, daemon=True).start()

    # ----------------------------------------------------------------- fixes

    def _fix_pip(self):
        pkgs = self.checks["packages"]
        self._run(_pip_install_cmd(pkgs), "Python packages installed.")

    def _fix_vlc(self):
        mgr = self.checks["pkgmgr"]
        if not mgr:
            self._open_vlc_site()
            return
        if IS_MAC:
            self._log("Installing VLC through Homebrew (the cask downloads "
                      "VideoLAN's own signed app).\n")
            self._run([mgr, "install", "--cask", "vlc"],
                      "VLC installed successfully.")
        else:
            self._log("Installing VLC through winget (Microsoft's package "
                      "manager - the download is verified and the installer "
                      "is VideoLAN's own signed one). A Windows admin prompt "
                      "will appear; please approve it.\n")
            self._run([mgr, "install", "-e", "--id", "VideoLAN.VLC",
                       "--architecture", "x64",
                       "--accept-source-agreements",
                       "--accept-package-agreements"],
                      "VLC installed successfully.")

    def _open_vlc_site(self):
        import webbrowser
        webbrowser.open(VLC_SITE)
        self.status.config(
            text="Drag VLC into /Applications, then this dialog will re-check "
                 "automatically." if IS_MAC else
                 "Get the 64-bit Windows installer, run it, then this dialog "
                 "will re-check automatically.")
        self._schedule_auto_recheck()

    def _cancel_auto_recheck(self):
        if self._auto_after is not None:
            try:
                self.root.after_cancel(self._auto_after)
            except Exception:
                pass
            self._auto_after = None

    def _schedule_auto_recheck(self):
        if self._closed:
            return
        self._cancel_auto_recheck()
        self._auto_after = self.root.after(4000, self._auto_recheck)

    def _auto_recheck(self):
        self._auto_after = None
        if self._closed:
            return
        if self._busy:
            self._schedule_auto_recheck()
            return
        self._recheck(auto=True)

    def _run(self, cmd, done_msg):
        if self.demo:
            self._log("(demo mode - not running: " + " ".join(cmd) + ")\n")
            return
        if self._busy:
            return
        self._busy = True
        self._cancel_auto_recheck()
        self.pip_btn.state(["disabled"])
        self.vlc_btn.state(["disabled"])
        self.recheck_btn.state(["disabled"])
        self.cont_btn.state(["disabled"])
        self.status.config(text="Working...")

        def work():
            try:
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, errors="replace", creationflags=_noconsole())
                try:
                    for line in proc.stdout:
                        line = line.strip("\r\n")
                        if line.strip():
                            self.q.put(("line", line))
                finally:
                    if proc.stdout is not None:
                        proc.stdout.close()
                proc.wait()
                rc, msg = proc.returncode, done_msg
            except Exception as e:
                rc, msg = -1, f"Failed to run: {e}"
            try:
                new_checks = collect()
            except Exception:
                new_checks = None
            self.q.put(("done", rc, msg, new_checks))

        threading.Thread(target=work, daemon=True).start()

    # -------------------------------------------------------------- plumbing

    def _poll(self):
        self._poll_after = None
        if self._closed:
            return
        try:
            while True:
                kind, *payload = self.q.get_nowait()
                if kind == "line":
                    self._log(payload[0] + "\n")
                elif kind == "checks":
                    new_checks, auto = payload
                    self._checking = False
                    if new_checks is not None:
                        self.checks = new_checks
                    self._refresh()
                    if all_ok(self.checks):
                        self._cancel_auto_recheck()
                    elif auto:
                        self._schedule_auto_recheck()
                elif kind == "done":
                    rc, msg = payload[0], payload[1]
                    new_checks = payload[2] if len(payload) > 2 else None
                    self._busy = False
                    if new_checks is not None:
                        self.checks = new_checks
                    self._refresh()
                    if all_ok(self.checks):
                        self._cancel_auto_recheck()
                    if rc == 0:
                        self.status.config(text=msg + (
                            "  All checks pass - hit Start."
                            if all_ok(self.checks) else ""))
                    else:
                        self.status.config(
                            text=f"That didn't finish cleanly (exit {rc}) - "
                                 "see the log above, or use the manual "
                                 "download button.")
        except queue.Empty:
            pass
        if not self._closed:
            try:
                self._poll_after = self.root.after(120, self._poll)
            except Exception:
                pass

    def _log(self, text):
        self.out.config(state="normal")
        self.out.insert("end", text)
        self.out.see("end")
        self.out.config(state="disabled")

    def _close(self):
        if self._closed:
            return
        self._closed = True
        self._cancel_auto_recheck()
        if self._poll_after is not None:
            try:
                self.root.after_cancel(self._poll_after)
            except Exception:
                pass
            self._poll_after = None
        self.root.destroy()

    def _continue(self):
        self.proceed = True
        self._close()

    def run(self):
        present_window(self.root)
        self.root.mainloop()
        return self.proceed


if __name__ == "__main__":
    # UI smoke test: pretend VLC is missing, auto-close, report
    if "--demo" in sys.argv:
        _DEMO_NO_VLC = True
        dlg = _Dialog(collect(), demo=True)
        dlg.root.after(2500, dlg._close)
        dlg.run()
        print("DEPCHECK UI OK")
    else:
        c = collect()
        print("packages missing:", c["packages"] or "none")
        print("vlc:", c["vlc"] or "NOT FOUND")
        print("ffmpeg ok:", c["ffmpeg"])
        print("package manager:", c["pkgmgr"] or "NOT FOUND")
        print("ALL OK" if all_ok(c) else "PROBLEMS FOUND")
