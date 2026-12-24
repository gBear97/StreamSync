"""StreamSync entry point: run the dependency gate, then the app.

The gate uses only the standard library, so this starts cleanly even on a
machine with no packages installed yet. Then the window (ui.shell), the
same one on Windows and macOS, with each platform's own parts in
ui.platform_win and ui.platform_mac.

    python streamsync.py              the app
    python streamsync.py --selftest   open, tour the dialogs and close, with
                                      a throwaway config; exit 0 when it
                                      worked, 1 when a window or dialog
                                      raised, 2 with no VLC, 3 when the
                                      gate would have stopped to ask
    python streamsync.py --diagnose   the diagnostics report, printed
    python streamsync.py --netcheck   can this build make a verified HTTPS
                                      request?
    python streamsync.py --starts     does this build load on this computer?
                                      An update asks its new version before
                                      the old one is replaced

Only one copy of the app runs at a time: a second launch brings the one
running forward and exits (singleinstance). The four checks above run
whether or not it is.
"""

import os
import sys
import threading
import traceback

import depcheck
import diagnostics

ERROR_LOG = os.path.expanduser("~/.streamsync-error.log")
STARTS_WITHIN = 60.0         # seconds; see _starts


def _report(details):
    """Surface a startup crash: a --windowed build has no console to print to."""
    diagnostics.log_block("STARTUP FAILURE:", details)
    try:
        with open(ERROR_LOG, "w", encoding="utf-8", errors="replace") as f:
            f.write(details)
        where = ERROR_LOG
    except OSError:
        where = None
    if sys.stderr is not None:
        try:
            sys.stderr.write(details)
        except OSError:
            pass
    if "--selftest" in sys.argv:
        return
    try:
        import tkinter
        from tkinter import messagebox
        lines = details.strip().splitlines()
        summary = lines[-1] if lines else "An unexpected error occurred."
        root = tkinter.Tk()
        root.withdraw()
        messagebox.showerror(
            "StreamSync failed to start",
            summary + (f"\n\nFull details: {where}" if where else ""))
        root.destroy()
    except Exception:
        pass  # no Tk, or Tk is itself the casualty - the log still has it


def _answer(code):
    """End now with `code` - and say it first in the file named after
    --starts, if one is, for an installer that cannot count on this
    process ending (installer/StreamSync.iss)."""
    named = sys.argv[sys.argv.index("--starts") + 1:]
    if named:
        try:
            with open(named[0] + ".part", "w") as f:
                f.write(str(code))
            os.replace(named[0] + ".part", named[0])
        except OSError:
            pass
    os._exit(code)


def _starts():
    """The answer to --starts: 0 once everything the app is made of has
    loaded, 1 when some of it would not, with the reason in the log.

    No window, no VLC and no sound device: a computer without those is no
    reason to refuse an update. Loading that is only slow is not one
    either - a virus scanner reading every new file - so after
    STARTS_WITHIN it answers yes."""
    slow = threading.Timer(STARTS_WITHIN, _answer, (0,))
    slow.daemon = True
    slow.start()
    try:
        import tkinter
        tkinter.Tcl()                # its scripts are files of their own
        from ui import shell
        shell.default_platform()
        if depcheck.ffmpeg_ok() is False:
            raise RuntimeError("the bundled ffmpeg does not run")
    except Exception:
        diagnostics.log_block("THIS VERSION DOES NOT START HERE:", traceback.format_exc())
        return 1
    return 0


def main():
    # Asked of a new version before it replaces the installed one.
    if "--starts" in sys.argv:
        _answer(_starts())

    # A frozen build has no console and no test harness reaching inside it,
    # so this is how CI asks the shipped bundle - the real one, not a
    # source checkout with the system's CA store behind it - whether it can
    # actually complete a verified HTTPS request.
    if "--netcheck" in sys.argv:
        import netcerts
        raise SystemExit(netcerts.selfcheck())

    # The same question the app answers badly from inside a dialog, asked
    # from a Terminal where the whole answer fits.
    if "--diagnose" in sys.argv:
        print(diagnostics.report())
        raise SystemExit(0)

    # Before anything else can fail: a windowed build has no console, so
    # without this an uncaught exception leaves nothing behind at all.
    diagnostics.install_excepthook()

    # One StreamSync at a time: a second one had its own film window,
    # player and settings saves. --selftest runs beside the user's (CI and
    # the release workflow run it, with a throwaway config), and must
    # never hand off to theirs.
    if "--selftest" not in sys.argv:
        import singleinstance
        if not singleinstance.claim():
            raise SystemExit(0)
    diagnostics.log_session_start()

    # Clear away the downloads earlier updates left in the temp folder:
    # when an update has just started this version, its own installer
    # too, once that has finished. On a thread of its own, which keeps
    # trying for a minute and holds up nothing. Only by the one
    # StreamSync: --selftest runs beside the user's, whose update may be
    # downloading.
    if "--selftest" not in sys.argv:
        try:
            import updater
            updater.start_sweep(diagnostics.log)
        except Exception as e:
            diagnostics.log(f"could not clear old update downloads: {e!r}")

    # An unattended run must never sit on the gate's dialog, waiting for a
    # click nobody will make: what it would have asked about is printed
    # instead, and the run fails.
    if "--selftest" in sys.argv:
        checks = depcheck.collect()
        if not depcheck.all_ok(checks):
            print(f"SELFTEST: not ready - {_unmet(checks)}", file=sys.stderr)
            raise SystemExit(3)

    try:
        ready = depcheck.ensure_ready()
        if not ready:
            return
        from ui import shell
        shell.main()
    except Exception:
        _report(traceback.format_exc())
        raise


def _unmet(checks):
    """What depcheck.all_ok found missing, in a line."""
    out = []
    if checks["packages"]:
        out.append("packages missing: " + ", ".join(checks["packages"]))
    if checks["vlc"] is None:
        out.append("VLC not found")
    if checks["ffmpeg"] is False:          # None: not tried, for want of packages
        out.append("ffmpeg does not run")
    return "; ".join(out)


if __name__ == "__main__":
    main()
