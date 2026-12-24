"""Tests for macwindowctl.py.

Default run executes cross-platform unit tests (stubbing subprocess.run so
they run on macOS, Linux, and Windows with no Automation prompt). Pass
--live on macOS to run the live System Events helper-app verification:

    python test_macwindowctl.py          # cross-platform unit tests
    python test_macwindowctl.py --live   # live macOS System Events test
"""

import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import types

APP = "MacWinCtlTest-4407"
HERE = os.path.dirname(os.path.abspath(__file__))

HELPER = """
import sys, threading
import tkinter as tk
import macwindowctl

def listen():
    for line in sys.stdin:
        if line.strip() == "activate":
            macwindowctl.activate_self()

threading.Thread(target=listen, daemon=True).start()
r = tk.Tk()
r.title("MacWinCtlTest helper")
r.geometry("200x100+50+50")
r.mainloop()
"""


def run_unit_tests():
    import macwindowctl

    # _q() escapes backslashes and double quotes
    assert macwindowctl._q("Google Chrome") == "Google Chrome"
    assert macwindowctl._q('Foo "Bar" \\ Baz') == 'Foo \\"Bar\\" \\\\ Baz'

    saved_run = subprocess.run
    saved_ok = macwindowctl._automation_ok
    calls = []
    responses = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        if responses:
            rc, out, err = responses.pop(0)
        else:
            rc, out, err = 0, "", ""
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)

    try:
        subprocess.run = fake_run

        # First call gets FIRST_TIMEOUT (30 s); a failure keeps it at 30 s
        macwindowctl._automation_ok = False
        responses.append((1, "", "Not authorized to send Apple events"))
        try:
            macwindowctl.list_gui_apps()
            raise AssertionError("expected RuntimeError on non-zero returncode")
        except RuntimeError as e:
            assert "Not authorized" in str(e), str(e)
        assert calls[-1][0][0] == "/usr/bin/osascript", calls[-1][0]
        assert calls[-1][1]["timeout"] == 30.0, calls[-1][1]
        assert macwindowctl._automation_ok is False

        # First successful call uses 30 s and switches subsequent calls to 6 s;
        # list_gui_apps joins with linefeed and preserves commas in app names
        responses.append((0, "Acme, Inc.\nGoogle Chrome\n\nSafari\n", ""))
        apps = macwindowctl.list_gui_apps()
        assert apps == ["Acme, Inc.", "Google Chrome", "Safari"], apps
        assert calls[-1][0][0] == "/usr/bin/osascript"
        assert calls[-1][1]["timeout"] == 30.0
        assert "linefeed" in calls[-1][0][2]
        assert "every application process" in calls[-1][0][2]
        assert macwindowctl._automation_ok is True

        # Subsequent calls default to 6 s
        responses.append((0, "Google Chrome\n", ""))
        assert macwindowctl.frontmost_app() == "Google Chrome"
        assert calls[-1][0][0] == "/usr/bin/osascript"
        assert calls[-1][1]["timeout"] == 6.0
        assert "frontmost is true" in calls[-1][0][2]

        # Explicit timeout override is honored
        responses.append((0, "ok\n", ""))
        assert macwindowctl._osascript("return 1", timeout=15.0) == "ok"
        assert calls[-1][1]["timeout"] == 15.0

        # hide_app escapes quotes and uses /usr/bin/osascript
        macwindowctl.hide_app('App "One"')
        assert calls[-1][0][0] == "/usr/bin/osascript"
        assert 'application process "App \\"One\\""' in calls[-1][0][2]
        assert "to false" in calls[-1][0][2]

        # activate_app sets visible and frontmost to true
        macwindowctl.activate_app("Acme, Inc.")
        assert calls[-1][0][0] == "/usr/bin/osascript"
        assert 'application process "Acme, Inc."' in calls[-1][0][2]
        assert "set visible to true" in calls[-1][0][2]
        assert "set frontmost to true" in calls[-1][0][2]

        # activate_pid targets unix id
        macwindowctl.activate_pid(4321)
        assert calls[-1][0][0] == "/usr/bin/osascript"
        assert "unix id is 4321" in calls[-1][0][2]

        # activate_self delegates to activate_pid(os.getpid())
        macwindowctl.activate_self()
        assert f"unix id is {os.getpid()}" in calls[-1][0][2]

        # Empty stderr fallback message on failure
        responses.append((1, "", ""))
        try:
            macwindowctl.frontmost_app()
            raise AssertionError("expected RuntimeError")
        except RuntimeError as e:
            assert str(e) == "osascript failed"
    finally:
        subprocess.run = saved_run
        macwindowctl._automation_ok = saved_ok

    print("macwindowctl unit tests: /usr/bin/osascript, 30 s -> 6 s timeout, "
          "linefeed list_gui_apps with commas, frontmost/hide/activate OK")


def check_permission(macwindowctl):
    try:
        # 30 s leaves time to answer the one-time Automation prompt.
        macwindowctl._osascript(
            'tell application "System Events" to get name of '
            "first application process", timeout=30.0)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        sys.exit(
            "FAILED: cannot query System Events — Automation permission "
            "denied or the macOS prompt went unanswered. Grant access in "
            "System Settings > Privacy & Security > Automation (allow your "
            f"terminal to control System Events), then re-run.\n({e})")


def make_helper_app(tmp):
    # ps, not sys.executable: framework builds re-exec the framework's
    # Python.app binary, and a copy of the outer stub would still
    # register with System Events under that bundle's name ("Python").
    exe = subprocess.run(["ps", "-p", str(os.getpid()), "-o", "comm="],
                         capture_output=True, text=True).stdout.strip()
    if not os.path.isabs(exe):
        exe = os.path.realpath(sys.executable)
    bundle = os.path.join(tmp, APP + ".app")
    macos_dir = os.path.join(bundle, "Contents", "MacOS")
    os.makedirs(macos_dir)
    helper = os.path.join(macos_dir, APP)
    shutil.copy2(exe, helper)
    plist = os.path.join(bundle, "Contents", "Info.plist")
    with open(plist, "wb") as f:
        plistlib.dump({"CFBundleName": APP, "CFBundleExecutable": APP,
                       "CFBundleIdentifier": "com.streamsync.test.macwinctl",
                       "CFBundlePackageType": "APPL"}, f)
    # python.org's interpreter is signed, and that signature is sealed to
    # the Info.plist and resources of the bundle it shipped in. Away from
    # them the copy no longer validates and macOS kills it as it launches
    # (exit -9, nothing on stderr). An ad-hoc signature over the throwaway
    # bundle replaces it. Not checked: an interpreter that was never
    # signed that way runs as it is, and one that still cannot run is
    # reported by name in run_live_test().
    subprocess.run(["codesign", "--force", "--sign", "-", bundle],
                   capture_output=True)
    return helper


def wait_for(what, cond, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return
        time.sleep(0.2)
    raise AssertionError(what)


def run_live_test():
    if sys.platform != "darwin":
        print(f"SKIPPED live test: macwindowctl is macOS-only, this is {sys.platform} "
              "(use test_windowctl.py on Windows)")
        return
    import macwindowctl

    def prop(pid, name):
        return macwindowctl._osascript(
            f'tell application "System Events" to get {name} of '
            f"(first application process whose unix id is {pid})")

    def registered(pid):
        # A helper that died is not one that is slow to appear: say so,
        # with the exit code, instead of waiting out the timeout for it.
        code = proc.poll()
        if code is not None:
            raise AssertionError(
                f"helper exited with code {code} before it registered "
                "(-9 is macOS refusing to run the copied interpreter)")
        try:
            return prop(pid, "name") == APP
        except RuntimeError:
            return False

    check_permission(macwindowctl)
    tmp = tempfile.mkdtemp(prefix="macwinctl-test-")
    proc = None
    try:
        helper = make_helper_app(tmp)
        # The copied binary lives outside the framework, so getpath needs
        # the venv launcher landmark to locate the stdlib.
        env = dict(os.environ, __PYVENV_LAUNCHER__=sys.executable)
        proc = subprocess.Popen([helper, "-c", HELPER], env=env, cwd=HERE,
                                stdin=subprocess.PIPE)
        wait_for("helper never registered with System Events",
                 lambda: registered(proc.pid), timeout=15)
        assert APP in macwindowctl.list_gui_apps(), \
            "helper missing from list_gui_apps()"
        try:
            wait_for("helper window did not take focus by itself",
                     lambda: prop(proc.pid, "frontmost") == "true", timeout=4)
        except AssertionError:
            macwindowctl.activate_app(APP)
            wait_for("helper window never took focus after launch",
                     lambda: prop(proc.pid, "frontmost") == "true",
                     timeout=15)

        macwindowctl.hide_app(APP)
        wait_for("helper did not hide",
                 lambda: prop(proc.pid, "visible") == "false")
        macwindowctl.activate_app(APP)
        wait_for("helper did not reappear",
                 lambda: prop(proc.pid, "visible") == "true")
        wait_for("helper did not come to front",
                 lambda: prop(proc.pid, "frontmost") == "true")

        macwindowctl.hide_app(APP)
        wait_for("helper did not hide (second time)",
                 lambda: prop(proc.pid, "visible") == "false")
        proc.stdin.write(b"activate\n")
        proc.stdin.flush()
        wait_for("activate_self did not unhide the helper",
                 lambda: prop(proc.pid, "visible") == "true")
        wait_for("activate_self did not bring the helper to front",
                 lambda: prop(proc.pid, "frontmost") == "true")

        print("helper found in list_gui_apps; hide_app, activate_app "
              "and activate_self all verified")
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    run_unit_tests()
    if "--live" in sys.argv:
        run_live_test()
    print("MACWINDOWCTL TEST PASSED")


if __name__ == "__main__":
    main()
