"""Bring apps forward / hide them on macOS (AppleScript via osascript).

Used for the facecam swap: when the streamer pauses the film, the
browser app comes forward so the facecam is visible; when the film
resumes, the browser hides again. macOS prompts once for Automation
permission (System Events) the first time this runs - in a signed build
only because entitlements.plist carries
com.apple.security.automation.apple-events: without it the hardened
runtime refuses every call here and never asks.
"""

import os
import subprocess

OSASCRIPT = "/usr/bin/osascript"
# First call may block waiting for the user to approve macOS's one-time
# Automation permission prompt; once Automation has succeeded once, drop
# back to the normal short timeout.
FIRST_TIMEOUT = 30.0
DEFAULT_TIMEOUT = 6.0
_automation_ok = False


def _osascript(script, timeout=None):
    global _automation_ok
    if timeout is None:
        timeout = DEFAULT_TIMEOUT if _automation_ok else FIRST_TIMEOUT
    r = subprocess.run([OSASCRIPT, "-e", script],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or "osascript failed")
    _automation_ok = True
    return r.stdout.strip()


def _q(name):
    return name.replace("\\", "\\\\").replace('"', '\\"')


def list_gui_apps():
    """Names of running apps with a UI (candidates for the stream browser)."""
    out = _osascript(
        'tell application "System Events" to set appNames to name of every '
        "application process whose background only is false\n"
        "set AppleScript's text item delimiters to linefeed\n"
        "return appNames as text")
    return [n.strip() for n in out.split("\n") if n.strip()]


def frontmost_app():
    """Name of the frontmost application process."""
    return _osascript(
        'tell application "System Events" to get name of '
        "first application process whose frontmost is true")


def activate_app(name):
    """Unhide an app and bring it to the front."""
    _osascript(
        f'tell application "System Events" to tell application process '
        f'"{_q(name)}"\n'
        "set visible to true\n"
        "set frontmost to true\n"
        "end tell")


def hide_app(name):
    _osascript(
        f'tell application "System Events" to set visible of application '
        f'process "{_q(name)}" to false')


def activate_self():
    """Bring our own process (and its libvlc video window) to the front."""
    activate_pid(os.getpid())


def activate_pid(pid):
    """Bring a process to the front by its id: a second launch hands off
    to the StreamSync already running this way."""
    _osascript(
        'tell application "System Events" to set frontmost of '
        f"(first application process whose unix id is {int(pid)}) to true")
