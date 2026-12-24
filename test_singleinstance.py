"""One StreamSync at a time (singleinstance.py), with locks of the test's
own: every process here gets a home folder of its own and a
STREAMSYNC_INSTANCE name the user's StreamSync does not use, so this runs
beside it and writes nothing of theirs. On every OS:

- the first claim is StreamSync, and claiming again in the same process
  still is;
- while another process holds it, a claim is not, and asks that process
  (the one the lock file names) to come forward;
- once that process has gone, killed rather than quit, a claim is
  StreamSync again, and the lock file names it;
- POSIX: a relaunch while a previous instance is shutting down or
  mid-PID-write retries flock / PID read briefly and never activates a
  dead PID;
- Windows: _running_window falls back to any matching TkTopLevel when
  the lock file's PID is stale after a _note_pid() failure, and
  _note_pid() logs write errors;
- `python streamsync.py` with one running exits at once, with 0, without
  starting the app; --diagnose and --selftest still run with one
  running - CI and the release workflow call them;
- only the StreamSync that holds the lock clears away old update
  downloads: not a launch that hands off, nor --selftest, either of which
  could take the running one's download from under it. Each launch here
  gets a temp folder of the test's own, so the user's are never touched.
"""

import atexit
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = tempfile.mkdtemp(prefix="streamsync-instance-")
atexit.register(shutil.rmtree, HOME, True)
NAME = f"StreamSyncTest{os.getpid()}"
os.environ["STREAMSYNC_INSTANCE"] = NAME
# expanduser reads HOME on the Mac and Linux, USERPROFILE on Windows
os.environ["HOME"] = os.environ["USERPROFILE"] = HOME

import singleinstance  # noqa: E402  (after the environment above)

WINDOWS = sys.platform == "win32"
HANDOFF = "StreamSync is already running"

HOLDER = """
import sys, time
import singleinstance
ok = singleinstance.claim()
win = None
if ok and "--window" in sys.argv:
    import tkinter as tk
    win = tk.Tk()
    win.title("StreamSync")
    win.geometry("240x90+60+60")
    win.update()
print("held" if ok else "refused", flush=True)
end = time.time() + 90
while time.time() < end:
    if win is not None:
        win.update()
    time.sleep(0.05)
"""

asked = []          # what the claims in this process asked for: ("pid"|"hwnd"|"tell", x)


def stub_hand_off():
    singleinstance._bring_forward_posix = lambda pid: asked.append(("pid", pid))
    singleinstance._bring_forward_windows = lambda hwnd: asked.append(("hwnd", hwnd))
    singleinstance._tell = lambda text: asked.append(("tell", text))


def hold(window=False):
    """Another process holding the lock: (Popen, its pid)."""
    proc = subprocess.Popen([sys.executable, "-c", HOLDER] + (["--window"] if window else []),
                            cwd=HERE, stdout=subprocess.PIPE, text=True)
    line = proc.stdout.readline().strip()
    assert line == "held", f"the holder said {line!r} (exit {proc.poll()})"
    return proc


def stop(proc):
    proc.kill()
    proc.wait(10)


def release():
    """Let go of this process's claim, as its exit would."""
    held, singleinstance._held = singleinstance._held, None
    if held is None:
        return
    if WINDOWS:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32")
        k32.ReleaseMutex(wintypes.HANDLE(held))
        k32.CloseHandle(wintypes.HANDLE(held))
    else:
        os.close(held)


def lock_pid():
    return singleinstance._read_pid()


def test_first_claim_is_streamsync():
    assert singleinstance.claim() is True
    assert singleinstance.claim() is True, "a second claim in one process failed"
    assert lock_pid() == os.getpid(), lock_pid()
    release()
    print("the first claim is StreamSync, and so is claiming again; the lock "
          "file names it")


def test_second_claim_hands_off():
    saved_wait = singleinstance.POSIX_WAIT
    singleinstance.POSIX_WAIT = 0.25
    proc = hold(window=WINDOWS)
    try:
        asked.clear()
        assert singleinstance.claim() is False, "two claims held at once"
        assert singleinstance._held is None
        if WINDOWS:
            import windowctl
            assert [k for k, _ in asked] == ["hwnd"], asked
            hwnd = asked[0][1]
            assert windowctl.window_pid(hwnd) == proc.pid, "brought another window forward"
            assert windowctl.window_class(hwnd) == "TkTopLevel"
        else:
            assert asked == [("pid", proc.pid)], asked
    finally:
        singleinstance.POSIX_WAIT = saved_wait
        stop(proc)
    asked.clear()
    assert singleinstance.claim() is True, "the lock outlived its holder"
    assert lock_pid() == os.getpid(), lock_pid()
    assert asked == [], asked
    release()
    print("while another holds it, a claim brings that one forward and is "
          "refused; once it is killed, a claim is StreamSync again")


def test_posix_retry_grace_and_pid_checks():
    if WINDOWS:
        return
    saved_wait = singleinstance.POSIX_WAIT
    try:
        # 1. Previous instance shuts down within the grace window -> claim succeeds
        singleinstance.POSIX_WAIT = 2.5
        proc = hold(window=False)
        killer = threading.Timer(0.35, proc.kill)
        try:
            asked.clear()
            killer.start()
            t0 = time.monotonic()
            assert singleinstance.claim() is True, \
                "relaunch during shutdown grace should have acquired the lock"
            assert time.monotonic() - t0 < 2.5
            assert asked == [], asked
            assert lock_pid() == os.getpid(), lock_pid()
        finally:
            killer.cancel()
            stop(proc)
            release()

        # 2. Holder holds flock with empty lock file initially and writes PID
        #    partway through grace -> claim reads the real live PID
        delayed_writer = """
import fcntl, os, time
import singleinstance
fd = os.open(singleinstance.LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
os.ftruncate(fd, 0)
print("locked", flush=True)
time.sleep(0.25)
singleinstance._write_pid(fd)
time.sleep(10)
"""
        singleinstance.POSIX_WAIT = 0.6
        proc2 = subprocess.Popen([sys.executable, "-c", delayed_writer],
                                 cwd=HERE, stdout=subprocess.PIPE, text=True)
        try:
            assert proc2.stdout.readline().strip() == "locked"
            asked.clear()
            assert singleinstance.claim() is False
            assert asked == [("pid", proc2.pid)], asked
        finally:
            stop(proc2)

        # 3. Holder keeps a dead PID in the lock file -> _pid_alive rejects it
        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_proc.wait(5)
        dead_pid = dead_proc.pid

        stale_holder = f"""
import fcntl, os, time
import singleinstance
fd = os.open(singleinstance.LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
os.ftruncate(fd, 0)
os.lseek(fd, 0, os.SEEK_SET)
os.write(fd, b"{dead_pid}\\n")
print("locked", flush=True)
time.sleep(10)
"""
        singleinstance.POSIX_WAIT = 0.2
        proc3 = subprocess.Popen([sys.executable, "-c", stale_holder],
                                 cwd=HERE, stdout=subprocess.PIPE, text=True)
        try:
            assert proc3.stdout.readline().strip() == "locked"
            asked.clear()
            assert singleinstance.claim() is False
            assert asked == [], f"activated dead pid: {asked}"
        finally:
            stop(proc3)
    finally:
        singleinstance.POSIX_WAIT = saved_wait
    print("POSIX: shutdown grace retry, delayed PID write, and dead-PID guard OK")


def test_windows_stale_pid_fallback_and_note_pid_logging():
    """Cross-platform unit test for _running_window() fallback and _note_pid() logging."""
    mine = os.getpid()
    other_a = mine + 1001
    other_b = mine + 1002
    stale = mine + 9999

    fake_wctl = types.ModuleType("windowctl")
    windows = [
        (0x101, "StreamSync", "TkTopLevel", mine),       # our own process -> ignore
        (0x102, "StreamSync", "Notepad", other_a),       # wrong class -> ignore
        (0x103, "Other App", "TkTopLevel", other_a),     # wrong title -> ignore
        (0x104, "StreamSync", "TkTopLevel", other_a),    # valid running instance A
        (0x105, "StreamSync - first-run check", "TkTopLevel", other_b),  # instance B
    ]
    # all_windows, not list_windows: the running copy may be on another virtual
    # desktop, where DWM hides it and list_windows leaves it out
    fake_wctl.all_windows = lambda: [(h, t) for h, t, _c, _p in windows]
    fake_wctl.list_windows = lambda: []
    fake_wctl.window_class = lambda h: {w[0]: w[2] for w in windows}[h]
    fake_wctl.window_pid = lambda h: {w[0]: w[3] for w in windows}[h]

    had_wctl = "windowctl" in sys.modules
    saved_wctl = sys.modules.get("windowctl")
    saved_lock = singleinstance.LOCK_PATH
    saved_log = singleinstance._log
    logged = []
    try:
        sys.modules["windowctl"] = fake_wctl
        # Exact PID match wins even when another TkTopLevel comes earlier
        assert singleinstance._running_window(other_b) == 0x105
        assert singleinstance._running_window(other_a) == 0x104
        # Stale PID (e.g. after _note_pid() failed) falls back to matching TkTopLevel
        assert singleinstance._running_window(stale) == 0x104
        # None PID matches first non-mine TkTopLevel
        assert singleinstance._running_window(None) == 0x104

        # If only our own window / non-matching windows exist, returns None
        windows[:] = windows[:3]
        assert singleinstance._running_window(stale) is None

        # _note_pid() logs OSError instead of swallowing silently
        singleinstance._log = logged.append
        singleinstance.LOCK_PATH = os.path.join(HOME, "no-such-dir", "lock")
        singleinstance._note_pid()
        assert any("could not write single-instance lock file" in m for m in logged), logged
    finally:
        if had_wctl:
            sys.modules["windowctl"] = saved_wctl
        else:
            sys.modules.pop("windowctl", None)
        singleinstance.LOCK_PATH = saved_lock
        singleinstance._log = saved_log
    print("Windows: stale-PID TkTopLevel fallback and _note_pid() error logging OK")


def test_windows_waits_for_the_running_one():
    if not WINDOWS:
        return
    singleinstance.WAIT = 1.5
    proc = hold(window=False)
    try:
        asked.clear()
        t0 = time.monotonic()
        assert singleinstance.claim() is False
        took = time.monotonic() - t0
        assert [k for k, _ in asked] == ["tell"], asked
        assert 1.4 <= took < 6, took
    finally:
        stop(proc)
    singleinstance.WAIT = 10.0
    proc = hold(window=False)
    killer = threading.Timer(0.8, proc.kill)
    try:
        asked.clear()
        killer.start()
        t0 = time.monotonic()
        assert singleinstance.claim() is True, "a launch waiting on one that quit gave up"
        assert time.monotonic() - t0 < 6
        assert asked == [], asked
        assert lock_pid() == os.getpid(), lock_pid()
    finally:
        killer.cancel()
        stop(proc)
        release()
        singleinstance.WAIT = 5.0
    print("Windows: a running one with no window is told about after a wait; "
          "one that quits during it hands the lock over")


def launch(*args, temp=None, code=None):
    """streamsync.py (or `code` in its place) with these args, and `temp`
    as its temp folder: tempfile reads TMPDIR before TEMP and TMP, on
    every OS."""
    env = dict(os.environ, TMPDIR=temp) if temp else None
    script = ["-c", code] if code else ["streamsync.py"]
    t0 = time.monotonic()
    r = subprocess.run([sys.executable, *script, *args], cwd=HERE, env=env,
                       capture_output=True, text=True, timeout=180)
    return r, time.monotonic() - t0


def old_download():
    """A temp folder of the test's own, holding a download such as an
    update leaves behind: (the temp folder, the download)."""
    temp = tempfile.mkdtemp(prefix="streamsync-instance-temp-")
    download = os.path.join(temp, "streamsync-dl-left")
    os.makedirs(download)
    with open(os.path.join(download, "setup.exe"), "wb") as f:
        f.write(b"x" * 1000)
    return temp, download


# The app as far as the window, which never opens: the gate says no once
# the sweep, if this launch started one, has finished.
FIRST = """
import threading
import depcheck, streamsync

def not_ready():
    for t in threading.enumerate():
        if t.name == "update-sweep":
            t.join(30)
    return False

depcheck.ensure_ready = not_ready
streamsync.main()
"""


def test_streamsync_py_clears_old_downloads():
    temp, download = old_download()
    try:
        r, _ = launch(temp=temp, code=FIRST)
        assert r.returncode == 0, (r.returncode, r.stderr[-2000:])
        assert not os.path.exists(download), \
            "the StreamSync that holds the lock left an old download"
        assert "removed 1 old update download" in r.stderr, r.stderr[-2000:]
    finally:
        shutil.rmtree(temp, ignore_errors=True)
    print("the StreamSync that holds the lock clears away old update downloads")


def test_streamsync_py_with_one_running():
    temp, download = old_download()
    proc = hold(window=WINDOWS)
    try:
        r, took = launch(temp=temp)
        assert r.returncode == 0, (r.returncode, r.stderr[-2000:])
        assert HANDOFF in r.stderr, r.stderr[-2000:]
        assert " starting (" not in r.stderr, "the second launch went on to start"
        assert took < 30, took
        assert os.path.isdir(download), \
            "a launch that handed off cleared away the running one's download"
        print(f"a second `streamsync.py` hands off and exits 0 ({took:.1f} s), "
              "and leaves the downloads alone")

        r, _ = launch("--diagnose")
        assert r.returncode == 0 and "StreamSync diagnostics" in r.stdout, \
            (r.returncode, r.stdout[-500:], r.stderr[-1000:])
        assert HANDOFF not in r.stderr
        print("--diagnose runs with one running")

        r, took = launch("--selftest", temp=temp)
        assert HANDOFF not in r.stderr, "--selftest handed off"
        # 0 is a whole tour (where VLC is installed); 2 or 3 is the gate
        # or the player saying VLC is missing - past the guard either way
        ran = (r.returncode == 0 and "SELFTEST OK" in r.stdout) or r.returncode in (2, 3)
        assert ran, (r.returncode, r.stdout[-500:], r.stderr[-2000:])
        assert os.path.isdir(download), "--selftest cleared away the user's download"
        print(f"--selftest runs with one running (exit {r.returncode}, {took:.1f} s), "
              "and leaves the downloads alone")
    finally:
        stop(proc)
        shutil.rmtree(temp, ignore_errors=True)


def main():
    try:
        stub_hand_off()
        test_first_claim_is_streamsync()
        test_second_claim_hands_off()
        test_posix_retry_grace_and_pid_checks()
        test_windows_stale_pid_fallback_and_note_pid_logging()
        test_windows_waits_for_the_running_one()
        test_streamsync_py_clears_old_downloads()
        test_streamsync_py_with_one_running()
        print("SINGLE INSTANCE TEST PASSED")
    finally:
        release()
        shutil.rmtree(HOME, ignore_errors=True)


if __name__ == "__main__":
    main()
