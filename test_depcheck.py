"""Unit tests for depcheck.py (first-run dependency gate).

Runs cross-platform without requiring VLC, Homebrew, winget, or a real Tk
display: Mach-O headers, Windows registry lookups, subprocesses, and the
Tk dialog widgets are exercised with synthetic fixtures and fakes.
"""

import importlib.util
import os
import platform
import queue
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types

import depcheck


def _write_macho_thin(path, cputype):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(struct.pack("<II", 0xFEEDFACF, cputype))
        f.write(b"\x00" * 24)


def _write_macho_universal(path, cputypes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(struct.pack(">II", 0xCAFEBABE, len(cputypes)))
        for ct in cputypes:
            f.write(struct.pack(">IIIII", ct, 0, 0, 0, 0))


def test_missing_packages():
    saved_frozen = getattr(sys, "frozen", None)
    had_frozen = hasattr(sys, "frozen")
    saved_find = importlib.util.find_spec
    try:
        # Check pinned soundcard and certifi are listed
        specs = dict(depcheck.REQUIRED_PKGS)
        assert specs["soundcard"] == "soundcard==0.4.6", specs
        assert specs["certifi"] == "certifi", specs

        # Non-frozen: only missing specs are reported
        if had_frozen:
            delattr(sys, "frozen")
        importlib.util.find_spec = lambda name: None if name in ("soundcard", "certifi") else object()
        missing = depcheck.missing_packages()
        assert missing == ["soundcard==0.4.6", "certifi"], missing

        importlib.util.find_spec = lambda name: object()
        assert depcheck.missing_packages() == []

        # Frozen: never reports missing pip packages
        sys.frozen = True
        importlib.util.find_spec = lambda name: None
        assert depcheck.missing_packages() == []
    finally:
        importlib.util.find_spec = saved_find
        if had_frozen:
            sys.frozen = saved_frozen
        elif hasattr(sys, "frozen"):
            delattr(sys, "frozen")
    print("missing_packages: frozen, partial, pinned soundcard==0.4.6 + certifi OK")


def test_vlc_dll_path_mac():
    tmp = tempfile.mkdtemp(prefix="depcheck-mac-")
    saved = (depcheck.IS_MAC, depcheck.VLC_MAC_DYLIBS, depcheck._DEMO_NO_VLC,
             depcheck._mac_vlc_from_spotlight, platform.machine)
    try:
        depcheck.IS_MAC = True
        depcheck._DEMO_NO_VLC = False
        platform.machine = lambda: "arm64"

        # Candidate 1: wrong arch (x86_64 only), plugins present -> rejected
        wrong = os.path.join(tmp, "Wrong.app/Contents/MacOS/lib/libvlc.dylib")
        _write_macho_thin(wrong, 0x01000007)
        os.makedirs(os.path.join(tmp, "Wrong.app/Contents/MacOS/plugins"))

        # Candidate 2: right arch (arm64), plugins missing -> rejected
        noplug = os.path.join(tmp, "NoPlug.app/Contents/MacOS/lib/libvlc.dylib")
        _write_macho_thin(noplug, 0x0100000C)

        # Candidate 3 (from Spotlight): universal (x86_64 + arm64) with plugins -> accepted
        good = os.path.join(tmp, "Good.app/Contents/MacOS/lib/libvlc.dylib")
        _write_macho_universal(good, [0x01000007, 0x0100000C])
        os.makedirs(os.path.join(tmp, "Good.app/Contents/MacOS/plugins"))

        depcheck.VLC_MAC_DYLIBS = [wrong, noplug]
        depcheck._mac_vlc_from_spotlight = lambda: [good]
        assert depcheck.vlc_dll_path() == good

        # If only wrong-arch exists, vlc_dll_path returns None and collect flags vlc_wrong_arch
        depcheck._mac_vlc_from_spotlight = lambda: []
        assert depcheck.vlc_dll_path() is None
        saved_ff, saved_mp = depcheck.ffmpeg_ok, depcheck.missing_packages
        try:
            depcheck.ffmpeg_ok = lambda: True
            depcheck.missing_packages = lambda: []
            c = depcheck.collect()
            assert c["vlc"] is None and c["vlc_wrong_arch"] is True, c
        finally:
            depcheck.ffmpeg_ok, depcheck.missing_packages = saved_ff, saved_mp

        # _DEMO_NO_VLC forces None even when good candidate exists
        depcheck.VLC_MAC_DYLIBS = [good]
        depcheck._DEMO_NO_VLC = True
        assert depcheck.vlc_dll_path() is None
    finally:
        (depcheck.IS_MAC, depcheck.VLC_MAC_DYLIBS, depcheck._DEMO_NO_VLC,
         depcheck._mac_vlc_from_spotlight, platform.machine) = saved
        shutil.rmtree(tmp, ignore_errors=True)
    print("vlc_dll_path (macOS): Mach-O arch + plugins + Spotlight fallback OK")


def test_vlc_dll_path_windows():
    tmp = tempfile.mkdtemp(prefix="depcheck-win-")
    saved = (depcheck.IS_MAC, depcheck.VLC64_DLL, depcheck.VLC32_DLL,
             depcheck._DEMO_NO_VLC, sys.maxsize)
    had_winreg = "winreg" in sys.modules
    saved_winreg = sys.modules.get("winreg")
    try:
        depcheck.IS_MAC = False
        depcheck._DEMO_NO_VLC = False

        dll64 = os.path.join(tmp, "pf64", "libvlc.dll")
        dll32 = os.path.join(tmp, "pf32", "libvlc.dll")
        reg_dir = os.path.join(tmp, "custom_vlc")
        reg_dll = os.path.join(reg_dir, "libvlc.dll")
        os.makedirs(os.path.dirname(dll64))
        os.makedirs(os.path.dirname(dll32))
        os.makedirs(reg_dir)
        open(dll64, "wb").close()
        open(dll32, "wb").close()
        open(reg_dll, "wb").close()

        # 64-bit Python prefers VLC64_DLL
        sys.maxsize = 2**63 - 1
        depcheck.VLC64_DLL = dll64
        depcheck.VLC32_DLL = dll32
        assert depcheck.vlc_dll_path() == dll64

        # When VLC64_DLL is missing, queries HKLM with KEY_READ | KEY_WOW64_64KEY
        depcheck.VLC64_DLL = os.path.join(tmp, "missing", "libvlc.dll")
        opened = []

        class FakeKey:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        fake_winreg = types.ModuleType("winreg")
        fake_winreg.HKEY_LOCAL_MACHINE = 0x80000002
        fake_winreg.KEY_READ = 0x20019
        fake_winreg.KEY_WOW64_64KEY = 0x0100
        fake_winreg.KEY_WOW64_32KEY = 0x0200

        def open_key(root, subkey, reserved=0, access=0):
            opened.append((root, subkey, reserved, access))
            return FakeKey()

        fake_winreg.OpenKey = open_key
        fake_winreg.QueryValueEx = lambda k, name: (reg_dir, 1)
        sys.modules["winreg"] = fake_winreg

        assert depcheck.vlc_dll_path() == reg_dll
        assert opened == [(
            fake_winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\VideoLAN\VLC",
            0,
            fake_winreg.KEY_READ | fake_winreg.KEY_WOW64_64KEY,
        )], opened

        # 32-bit Python checks VLC32_DLL, not VLC64_DLL
        sys.maxsize = 2**31 - 1
        depcheck.VLC64_DLL = dll64
        depcheck.VLC32_DLL = dll32
        assert depcheck.vlc_dll_path() == dll32

        # 32-bit Python does not accept 64-bit DLL when 32-bit DLL and reg miss
        depcheck.VLC32_DLL = os.path.join(tmp, "missing32", "libvlc.dll")
        fake_winreg.OpenKey = lambda *a, **k: (_ for _ in ()).throw(OSError("no key"))
        assert depcheck.vlc_dll_path() is None
    finally:
        (depcheck.IS_MAC, depcheck.VLC64_DLL, depcheck.VLC32_DLL,
         depcheck._DEMO_NO_VLC, sys.maxsize) = saved
        if had_winreg:
            sys.modules["winreg"] = saved_winreg
        else:
            sys.modules.pop("winreg", None)
        shutil.rmtree(tmp, ignore_errors=True)
    print("vlc_dll_path (Windows): 64-bit check + KEY_WOW64_64KEY + 32-bit check OK")


def test_configure_vlc_env():
    tmp = tempfile.mkdtemp(prefix="depcheck-env-")
    saved_is_mac, saved_loads = depcheck.IS_MAC, depcheck._vlc_loads
    saved_env = {
        k: os.environ.get(k)
        for k in ("PYTHON_VLC_LIB_PATH", "PYTHON_VLC_MODULE_PATH")
    }
    try:
        for k in saved_env:
            os.environ.pop(k, None)

        # the stand-in libraries below are empty files: the real check says so
        assert depcheck._vlc_loads(os.path.join(tmp, "no-such-libvlc")) is False
        loads = [True]
        depcheck._vlc_loads = lambda dll: loads[0]

        depcheck.IS_MAC = True
        # Standard /Applications path -> does not export env vars
        std = depcheck.VLC_MAC_DYLIBS[0]
        assert depcheck.configure_vlc_env(std) is False
        assert "PYTHON_VLC_LIB_PATH" not in os.environ
        assert "PYTHON_VLC_MODULE_PATH" not in os.environ

        # Non-standard macOS path -> exports both lib and plugins path
        # (joined part by part: the plugins folder is worked out from the
        # library's, and on Windows that comes back with its own separator)
        mac_os = os.path.join(tmp, "VLC.app", "Contents", "MacOS")
        custom_lib = os.path.join(mac_os, "lib", "libvlc.dylib")
        custom_plugins = os.path.join(mac_os, "plugins")
        os.makedirs(os.path.dirname(custom_lib))
        os.makedirs(custom_plugins)
        open(custom_lib, "wb").close()

        # ...but only a library that loads: python-vlc ends the process when the
        # one it is pointed at does not, and the app would not open, with no message
        loads[0] = False
        assert depcheck.configure_vlc_env(custom_lib) is False
        assert "PYTHON_VLC_LIB_PATH" not in os.environ
        assert "PYTHON_VLC_MODULE_PATH" not in os.environ
        loads[0] = True

        assert depcheck.configure_vlc_env(custom_lib) is True
        assert os.environ["PYTHON_VLC_LIB_PATH"] == custom_lib
        assert os.environ["PYTHON_VLC_MODULE_PATH"] == custom_plugins

        # Existing env vars are never overwritten
        os.environ["PYTHON_VLC_LIB_PATH"] = "/user/override/libvlc.dylib"
        os.environ["PYTHON_VLC_MODULE_PATH"] = "/user/override/plugins"
        assert depcheck.configure_vlc_env(custom_lib) is False
        assert os.environ["PYTHON_VLC_LIB_PATH"] == "/user/override/libvlc.dylib"
        assert os.environ["PYTHON_VLC_MODULE_PATH"] == "/user/override/plugins"

        # Non-standard Windows path -> exports lib and plugins dir
        for k in saved_env:
            os.environ.pop(k, None)
        depcheck.IS_MAC = False
        win_lib = os.path.join(tmp, "WinVLC", "libvlc.dll")
        win_plugins = os.path.join(tmp, "WinVLC", "plugins")
        os.makedirs(win_plugins)
        open(win_lib, "wb").close()
        loads[0] = False
        assert depcheck.configure_vlc_env(win_lib) is False
        assert "PYTHON_VLC_LIB_PATH" not in os.environ
        loads[0] = True
        assert depcheck.configure_vlc_env(win_lib) is True
        assert os.environ["PYTHON_VLC_LIB_PATH"] == win_lib
        assert os.environ["PYTHON_VLC_MODULE_PATH"] == win_plugins
    finally:
        depcheck.IS_MAC, depcheck._vlc_loads = saved_is_mac, saved_loads
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)
    print("configure_vlc_env: standard skip, non-standard export, no overwrite, "
          "a library that does not load is not named OK")


def test_system_audio():
    tmp = tempfile.mkdtemp(prefix="depcheck-sysaudio-")
    saved = (depcheck.IS_MAC, platform.mac_ver, depcheck.frozen,
             sys.executable, depcheck.__file__)
    try:
        # Off macOS -> None
        depcheck.IS_MAC = False
        assert depcheck.system_audio() is None

        # macOS < 14.2 -> "old"
        depcheck.IS_MAC = True
        platform.mac_ver = lambda: ("14.1.0", ("", "", ""), "arm64")
        assert depcheck.system_audio() == "old"

        # macOS >= 14.2, source checkout: missing vs executable mac/build/sstap
        platform.mac_ver = lambda: ("14.2.1", ("", "", ""), "arm64")
        depcheck.frozen = lambda: False
        depcheck.__file__ = os.path.join(tmp, "depcheck.py")
        assert depcheck.system_audio() == "build"

        sstap_src = os.path.join(tmp, "mac", "build", "sstap")
        os.makedirs(os.path.dirname(sstap_src))
        open(sstap_src, "wb").close()
        os.chmod(sstap_src, 0o755)
        assert depcheck.system_audio() == "ok"

        # Frozen macOS: verifies bundled sstap beside sys.executable
        depcheck.frozen = lambda: True
        fake_exe = os.path.join(tmp, "bundle", "StreamSync")
        os.makedirs(os.path.dirname(fake_exe))
        open(fake_exe, "wb").close()
        sys.executable = fake_exe
        assert depcheck.system_audio() == "missing"

        bundled = os.path.join(os.path.dirname(fake_exe), "sstap")
        open(bundled, "wb").close()
        os.chmod(bundled, 0o644)
        if os.name == "posix":
            assert depcheck.system_audio() == "missing"
        os.chmod(bundled, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        assert depcheck.system_audio() == "ok"
    finally:
        (depcheck.IS_MAC, platform.mac_ver, depcheck.frozen,
         sys.executable, depcheck.__file__) = saved
        shutil.rmtree(tmp, ignore_errors=True)
    print("system_audio: non-Mac, old macOS, source build, frozen sstap check OK")


def test_ffmpeg_ok():
    saved_frozen = depcheck.frozen
    saved_find = importlib.util.find_spec
    saved_run = subprocess.run
    had_mod = "imageio_ffmpeg" in sys.modules
    saved_mod = sys.modules.get("imageio_ffmpeg")
    try:
        depcheck.frozen = lambda: False
        importlib.util.find_spec = lambda name: None
        assert depcheck.ffmpeg_ok() is None

        importlib.util.find_spec = lambda name: object()
        fake = types.ModuleType("imageio_ffmpeg")
        fake.get_ffmpeg_exe = lambda: "/fake/ffmpeg"
        sys.modules["imageio_ffmpeg"] = fake

        subprocess.run = lambda *a, **k: types.SimpleNamespace(returncode=0)
        assert depcheck.ffmpeg_ok() is True

        subprocess.run = lambda *a, **k: types.SimpleNamespace(returncode=1)
        assert depcheck.ffmpeg_ok() is False

        def boom(*a, **k):
            raise OSError("missing binary")

        subprocess.run = boom
        assert depcheck.ffmpeg_ok() is False
    finally:
        depcheck.frozen = saved_frozen
        importlib.util.find_spec = saved_find
        subprocess.run = saved_run
        if had_mod:
            sys.modules["imageio_ffmpeg"] = saved_mod
        else:
            sys.modules.pop("imageio_ffmpeg", None)
    print("ffmpeg_ok: missing spec, rc==0, rc!=0, OSError OK")


def test_pkgmgr_path():
    tmp = tempfile.mkdtemp(prefix="depcheck-pkgmgr-")
    saved = (depcheck.IS_MAC, depcheck.BREW_PATHS, shutil.which)
    try:
        depcheck.IS_MAC = True
        fake_brew = os.path.join(tmp, "brew")
        open(fake_brew, "wb").close()

        shutil.which = lambda name: "/opt/homebrew/bin/brew" if name == "brew" else None
        assert depcheck.pkgmgr_path() == "/opt/homebrew/bin/brew"

        # Finder minimal PATH fallback to BREW_PATHS
        shutil.which = lambda name: None
        depcheck.BREW_PATHS = [os.path.join(tmp, "nope"), fake_brew]
        assert depcheck.pkgmgr_path() == fake_brew

        depcheck.BREW_PATHS = [os.path.join(tmp, "nope")]
        assert depcheck.pkgmgr_path() is None

        # Windows winget
        depcheck.IS_MAC = False
        shutil.which = lambda name: r"C:\Windows\winget.exe" if name == "winget" else None
        assert depcheck.pkgmgr_path() == r"C:\Windows\winget.exe"
    finally:
        depcheck.IS_MAC, depcheck.BREW_PATHS, shutil.which = saved
        shutil.rmtree(tmp, ignore_errors=True)
    print("pkgmgr_path: brew PATH + BREW_PATHS fallback + winget OK")


def test_all_ok_and_pip_cmd():
    assert depcheck.all_ok({"packages": [], "vlc": "/x", "ffmpeg": True}) is True
    assert depcheck.all_ok({"packages": ["numpy"], "vlc": "/x", "ffmpeg": True}) is False
    assert depcheck.all_ok({"packages": [], "vlc": None, "ffmpeg": True}) is False
    assert depcheck.all_ok({"packages": [], "vlc": "/x", "ffmpeg": False}) is False
    assert depcheck.all_ok({"packages": [], "vlc": "/x", "ffmpeg": None}) is False

    # Beside repo root (requirements.txt + constraints.txt exist): uses -r and -c
    cmd = depcheck._pip_install_cmd(["soundcard==0.4.6", "certifi"])
    assert "-r" in cmd and "-c" in cmd, cmd

    # Without requirements.txt: installs the pinned package list directly
    tmp = tempfile.mkdtemp(prefix="depcheck-pip-")
    saved_file = depcheck.__file__
    try:
        depcheck.__file__ = os.path.join(tmp, "depcheck.py")
        cmd2 = depcheck._pip_install_cmd(["soundcard==0.4.6", "certifi"])
        assert "-r" not in cmd2 and "soundcard==0.4.6" in cmd2 and "certifi" in cmd2, cmd2
    finally:
        depcheck.__file__ = saved_file
        shutil.rmtree(tmp, ignore_errors=True)
    print("all_ok and _pip_install_cmd OK")


def test_dialog_busy_timers_and_background_collect():
    """Exercise _Dialog with a fake Tk/ttk (no display required):
    - frozen macOS says StreamSync.app (not StreamSync.exe)
    - winget command passes --architecture x64
    - _busy keeps install and Re-check buttons disabled across _refresh()
    - _open_vlc_site deduplicates _auto_after timer and _close cancels timers
    - _recheck() runs collect() on a worker thread and delivers via self.q
    """
    class FakeWidget:
        def __init__(self, *a, **kw):
            self.opts = dict(kw)
            self.states = set()
            self.text_buf = ""

        def grid(self, *a, **kw):
            return self

        def pack(self, *a, **kw):
            return self

        def config(self, **kw):
            self.opts.update(kw)

        def state(self, flags=None):
            if flags is None:
                return tuple(self.states)
            for f in flags:
                if f.startswith("!"):
                    self.states.discard(f[1:])
                else:
                    self.states.add(f)

        def insert(self, _where, text):
            self.text_buf += text

        def see(self, _where):
            pass

    class FakeRoot(FakeWidget):
        def __init__(self):
            super().__init__()
            self._next_id = 1
            self.timers = {}
            self.cancelled = []
            self.destroyed = False
            self.protocols = {}

        def title(self, t):
            self.opts["title"] = t

        def resizable(self, x, y):
            self.opts["resizable"] = (x, y)

        def protocol(self, name, fn):
            self.protocols[name] = fn

        def after(self, ms, fn):
            tid = f"after#{self._next_id}"
            self._next_id += 1
            self.timers[tid] = (ms, fn)
            return tid

        def after_cancel(self, tid):
            self.cancelled.append(tid)
            self.timers.pop(tid, None)

        def destroy(self):
            self.destroyed = True

        def mainloop(self):
            pass

    fake_tk = types.ModuleType("tkinter")
    fake_tk.Tk = FakeRoot
    fake_tk.Text = FakeWidget
    fake_ttk = types.ModuleType("tkinter.ttk")
    fake_ttk.Frame = FakeWidget
    fake_ttk.Label = FakeWidget
    fake_ttk.Button = FakeWidget
    fake_tk.ttk = fake_ttk

    saved_tk = sys.modules.get("tkinter")
    saved_ttk = sys.modules.get("tkinter.ttk")
    saved_is_mac = depcheck.IS_MAC
    saved_frozen = depcheck.frozen
    saved_collect = depcheck.collect
    saved_webbrowser = sys.modules.get("webbrowser")
    try:
        sys.modules["tkinter"] = fake_tk
        sys.modules["tkinter.ttk"] = fake_ttk
        fake_wb = types.ModuleType("webbrowser")
        opened_urls = []
        fake_wb.open = opened_urls.append
        sys.modules["webbrowser"] = fake_wb

        # Frozen macOS label says StreamSync.app, not StreamSync.exe
        depcheck.IS_MAC = True
        depcheck.frozen = lambda: True
        checks = {
            "packages": [],
            "vlc": None,
            "vlc32_only": False,
            "vlc_wrong_arch": False,
            "ffmpeg": True,
            "pkgmgr": "/opt/homebrew/bin/brew",
            "sysaudio": "missing",
        }
        dlg = depcheck._Dialog(checks)
        pkg_text = dlg.row_lbls["packages"].opts["text"]
        assert "StreamSync.app" in pkg_text and "StreamSync.exe" not in pkg_text, pkg_text
        assert "sstap" in dlg.row_lbls["sysaudio"].opts["text"]

        # Clicking Open videolan.org twice cancels the first timer (no stacked timers)
        dlg._open_vlc_site()
        first_tid = dlg._auto_after
        assert first_tid is not None and first_tid in dlg.root.timers
        dlg._open_vlc_site()
        second_tid = dlg._auto_after
        assert second_tid != first_tid
        assert first_tid in dlg.root.cancelled
        assert second_tid in dlg.root.timers

        # _busy keeps pip/vlc/recheck/cont disabled even if _refresh() runs
        dlg._busy = True
        dlg._refresh()
        for btn in (dlg.pip_btn, dlg.vlc_btn, dlg.recheck_btn, dlg.cont_btn):
            assert "disabled" in btn.states, btn.opts
        dlg._busy = False
        dlg._refresh()
        assert "disabled" not in dlg.recheck_btn.states

        # _recheck runs collect() on a background thread and posts to self.q
        main_tid = threading.get_ident()
        seen_tids = []
        done_ev = threading.Event()

        def bg_collect():
            seen_tids.append(threading.get_ident())
            done_ev.set()
            return {
                "packages": [],
                "vlc": "/Applications/VLC.app/Contents/MacOS/lib/libvlc.dylib",
                "vlc32_only": False,
                "vlc_wrong_arch": False,
                "ffmpeg": True,
                "pkgmgr": "/opt/homebrew/bin/brew",
                "sysaudio": "ok",
            }

        depcheck.collect = bg_collect
        dlg._recheck(auto=True)
        assert dlg._checking is True
        assert "disabled" in dlg.recheck_btn.states
        assert done_ev.wait(5.0), "background collect() never ran"
        assert seen_tids and seen_tids[0] != main_tid, "collect() ran on Tk thread!"
        # Wait briefly for q.put after done_ev.set()
        deadline = time.monotonic() + 2.0
        while dlg.q.empty() and time.monotonic() < deadline:
            time.sleep(0.01)
        dlg._poll()
        assert dlg._checking is False
        assert depcheck.all_ok(dlg.checks) is True
        assert dlg._auto_after is None
        assert "disabled" not in dlg.cont_btn.states

        # _close cancels active poll timer and destroys root
        poll_tid = dlg._poll_after
        dlg._close()
        assert dlg._closed is True and dlg.root.destroyed is True
        assert poll_tid in dlg.root.cancelled

        # Windows winget install passes --architecture x64
        depcheck.IS_MAC = False
        depcheck.frozen = lambda: False
        win_checks = {
            "packages": [],
            "vlc": None,
            "vlc32_only": False,
            "vlc_wrong_arch": False,
            "ffmpeg": True,
            "pkgmgr": r"C:\Windows\winget.exe",
            "sysaudio": None,
        }
        dlg_win = depcheck._Dialog(win_checks)
        ran_cmds = []
        dlg_win._run = lambda cmd, msg: ran_cmds.append((cmd, msg))
        dlg_win._fix_vlc()
        assert len(ran_cmds) == 1
        wcmd = ran_cmds[0][0]
        assert "--architecture" in wcmd and "x64" in wcmd, wcmd
        dlg_win._close()
    finally:
        if saved_tk is None:
            sys.modules.pop("tkinter", None)
        else:
            sys.modules["tkinter"] = saved_tk
        if saved_ttk is None:
            sys.modules.pop("tkinter.ttk", None)
        else:
            sys.modules["tkinter.ttk"] = saved_ttk
        if saved_webbrowser is None:
            sys.modules.pop("webbrowser", None)
        else:
            sys.modules["webbrowser"] = saved_webbrowser
        depcheck.IS_MAC = saved_is_mac
        depcheck.frozen = saved_frozen
        depcheck.collect = saved_collect
    print("_Dialog: busy state, timer dedup/cancel, bg collect(), StreamSync.app, winget x64 OK")


def main():
    test_missing_packages()
    test_vlc_dll_path_mac()
    test_vlc_dll_path_windows()
    test_configure_vlc_env()
    test_system_audio()
    test_ffmpeg_ok()
    test_pkgmgr_path()
    test_all_ok_and_pip_cmd()
    test_dialog_busy_timers_and_background_collect()
    print("DEPCHECK TEST PASSED")


if __name__ == "__main__":
    main()
