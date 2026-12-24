"""Find, minimize and restore other applications' windows (Win32), and
put our own video window fullscreen on the right monitor.

Used to bring the stream's browser window into view while the streamer
has the film paused, then tuck it away again when the film resumes - and
to put the film's window back exactly where it was when it comes back.
"""

import ctypes
import os
from ctypes import wintypes

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

SW_SHOWMAXIMIZED = 3
SW_SHOWNOACTIVATE = 4
SW_MINIMIZE = 6
SW_RESTORE = 9

GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
GWLP_WNDPROC = -4
WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_MAXIMIZE = 0x01000000
WS_VISIBLE = 0x10000000
WS_MINIMIZE = 0x20000000
WS_POPUP = 0x80000000
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
# the frame of a window that cannot be resized, as the main window's: a title
# bar with a close and a minimize button
FIXED_FRAME = 0x00CA0000     # WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX
MONITOR_DEFAULTTONEAREST = 2
WM_MOUSEACTIVATE = 0x0021
MA_NOACTIVATE = 3
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DWMWA_CLOAKED = 14

# The programs a stream is watched in, known by their process's file name:
# their window titles end in a dozen ways (Edge's "Microsoft Edge" holds a
# zero-width space, Firefox's dash is an em dash).
BROWSER_EXES = frozenset((
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe",
    "vivaldi.exe", "chromium.exe", "arc.exe", "librewolf.exe", "waterfox.exe",
    "floorp.exe", "zen.exe"))


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


class WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT),
                ("showCmd", wintypes.UINT),
                ("ptMinPosition", wintypes.POINT),
                ("ptMaxPosition", wintypes.POINT),
                ("rcNormalPosition", wintypes.RECT)]


LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT,
                             wintypes.WPARAM, wintypes.LPARAM)
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def _proto(name, restype, *argtypes, dll=user32):
    # Typed privately: windll.user32 is one object for the whole process,
    # so setting argtypes on it would change these calls for everyone.
    return ctypes.WINFUNCTYPE(restype, *argtypes)((name, dll))


def _optional(name, restype, *argtypes):
    """_proto for a call Windows 8 and older do not have: None there."""
    try:
        return _proto(name, restype, *argtypes)
    except AttributeError:
        return None


_MonitorFromWindow = _proto("MonitorFromWindow", wintypes.HMONITOR,
                            wintypes.HWND, wintypes.DWORD)
_GetMonitorInfoW = _proto("GetMonitorInfoW", wintypes.BOOL,
                          wintypes.HMONITOR, ctypes.POINTER(MONITORINFO))
# styles are bit patterns: read and written unsigned, so WS_POPUP fits
_GetWindowLongW = _proto("GetWindowLongW", wintypes.DWORD,
                         wintypes.HWND, ctypes.c_int)
_SetWindowLongW = _proto("SetWindowLongW", wintypes.DWORD,
                         wintypes.HWND, ctypes.c_int, wintypes.DWORD)
_SetWindowLongPtrW = _proto("SetWindowLongPtrW", ctypes.c_void_p,
                            wintypes.HWND, ctypes.c_int, ctypes.c_void_p)
_GetWindowPlacement = _proto("GetWindowPlacement", wintypes.BOOL,
                             wintypes.HWND, ctypes.POINTER(WINDOWPLACEMENT))
_SetWindowPlacement = _proto("SetWindowPlacement", wintypes.BOOL,
                             wintypes.HWND, ctypes.POINTER(WINDOWPLACEMENT))
_GetForegroundWindow = _proto("GetForegroundWindow", wintypes.HWND)
_CallWindowProcW = _proto("CallWindowProcW", LRESULT, ctypes.c_void_p,
                          wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                          wintypes.LPARAM)
_OpenProcess = _proto("OpenProcess", wintypes.HANDLE, wintypes.DWORD,
                      wintypes.BOOL, wintypes.DWORD, dll=kernel32)
_QueryFullProcessImageNameW = _proto(
    "QueryFullProcessImageNameW", wintypes.BOOL, wintypes.HANDLE,
    wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    dll=kernel32)
_CloseHandle = _proto("CloseHandle", wintypes.BOOL, wintypes.HANDLE,
                      dll=kernel32)
_GetClientRect = _proto("GetClientRect", wintypes.BOOL, wintypes.HWND,
                        ctypes.POINTER(wintypes.RECT))
_ClientToScreen = _proto("ClientToScreen", wintypes.BOOL, wintypes.HWND,
                         ctypes.POINTER(wintypes.POINT))
_GetWindowRect = _proto("GetWindowRect", wintypes.BOOL, wintypes.HWND,
                        ctypes.POINTER(wintypes.RECT))
_GetDpiForWindow = _optional("GetDpiForWindow", wintypes.UINT, wintypes.HWND)
_AdjustWindowRectExForDpi = _optional(
    "AdjustWindowRectExForDpi", wintypes.BOOL, ctypes.POINTER(wintypes.RECT),
    wintypes.DWORD, wintypes.BOOL, wintypes.DWORD, wintypes.UINT)
_AdjustWindowRectEx = _proto(
    "AdjustWindowRectEx", wintypes.BOOL, ctypes.POINTER(wintypes.RECT),
    wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_SetWindowPos = _proto("SetWindowPos", wintypes.BOOL, wintypes.HWND,
                       wintypes.HWND, ctypes.c_int, ctypes.c_int,
                       ctypes.c_int, ctypes.c_int, wintypes.UINT)
_IsIconic = _proto("IsIconic", wintypes.BOOL, wintypes.HWND)
_IsZoomed = _proto("IsZoomed", wintypes.BOOL, wintypes.HWND)
_ShowWindow = _proto("ShowWindow", wintypes.BOOL, wintypes.HWND, ctypes.c_int)
_IsWindowVisible = _proto("IsWindowVisible", wintypes.BOOL, wintypes.HWND)
_EnumWindows = _proto("EnumWindows", wintypes.BOOL, WNDENUMPROC, wintypes.LPARAM)
_EnumChildWindows = _proto("EnumChildWindows", wintypes.BOOL, wintypes.HWND,
                           WNDENUMPROC, wintypes.LPARAM)
_GetWindowTextLengthW = _proto("GetWindowTextLengthW", ctypes.c_int,
                               wintypes.HWND)
_GetWindowTextW = _proto("GetWindowTextW", ctypes.c_int, wintypes.HWND,
                         wintypes.LPWSTR, ctypes.c_int)
_IsWindow = _proto("IsWindow", wintypes.BOOL, wintypes.HWND)
_BringWindowToTop = _proto("BringWindowToTop", wintypes.BOOL, wintypes.HWND)
_SetForegroundWindow = _proto("SetForegroundWindow", wintypes.BOOL,
                              wintypes.HWND)
_GetWindowThreadProcessId = _proto("GetWindowThreadProcessId", wintypes.DWORD,
                                   wintypes.HWND,
                                   ctypes.POINTER(wintypes.DWORD))
_GetClassNameW = _proto("GetClassNameW", ctypes.c_int, wintypes.HWND,
                        wintypes.LPWSTR, ctypes.c_int)

try:
    _dwmapi = ctypes.windll.dwmapi
    _DwmGetWindowAttribute = _proto(
        "DwmGetWindowAttribute", ctypes.c_long,
        wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        dll=_dwmapi)
except (AttributeError, OSError):
    _DwmGetWindowAttribute = None


def _monitor_info(hwnd):
    hmon = _MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    if not hmon:
        return None
    mi = MONITORINFO(cbSize=ctypes.sizeof(MONITORINFO))
    if not _GetMonitorInfoW(hmon, ctypes.byref(mi)):
        return None
    return mi


def monitor_rect(hwnd):
    """(x, y, w, h) of the monitor this window is on (the nearest one if
    it is off-screen), or None if Win32 cannot report it."""
    mi = _monitor_info(hwnd)
    if mi is None:
        return None
    r = mi.rcMonitor
    return (r.left, r.top, r.right - r.left, r.bottom - r.top)


def work_area(hwnd):
    """monitor_rect() without the taskbar: where a window can be seen whole."""
    mi = _monitor_info(hwnd)
    if mi is None:
        return None
    r = mi.rcWork
    return (r.left, r.top, r.right - r.left, r.bottom - r.top)


def room_inside(hwnd):
    """(w, h): the largest the inside of a fixed-size window can be for all
    of it, frame and title bar too, to fit the work area of the monitor
    `hwnd` is on. None if Win32 cannot say."""
    area = work_area(hwnd)
    if area is None or area[2] <= 0 or area[3] <= 0:
        return None
    frame = wintypes.RECT(0, 0, 0, 0)
    dpi = _GetDpiForWindow(hwnd) if _GetDpiForWindow else 0
    if dpi and _AdjustWindowRectExForDpi:
        ok = _AdjustWindowRectExForDpi(ctypes.byref(frame), FIXED_FRAME, False, 0, dpi)
    else:
        ok = _AdjustWindowRectEx(ctypes.byref(frame), FIXED_FRAME, False, 0)
    if not ok:
        return None
    return (area[2] - (frame.right - frame.left), area[3] - (frame.bottom - frame.top))


def into_work_area(hwnd):
    """(x, y) to move a window to so that all of it is clear of the
    taskbar and on the screen, or None if it is already, or cannot be
    read. One too tall or too wide keeps its top left corner in view."""
    area, rect = work_area(hwnd), window_rect(hwnd)
    if area is None or rect is None:
        return None
    x = max(area[0], min(rect[0], area[0] + area[2] - rect[2]))
    y = max(area[1], min(rect[1], area[1] + area[3] - rect[3]))
    return (x, y) if (x, y) != rect[:2] else None


def window_rect(hwnd):
    """(x, y, w, h) of a window's outer frame, or None on failure."""
    rc = wintypes.RECT()
    if not _GetWindowRect(hwnd, ctypes.byref(rc)):
        return None
    return (rc.left, rc.top, rc.right - rc.left, rc.bottom - rc.top)


def borderless_fullscreen(hwnd):
    """Cover the monitor this window is on, borderless. Returns what
    unfullscreen() needs to put it back (or None if monitor/window
    geometry could not be read).

    Tk's own -fullscreen always lands on the primary monitor, and toggling
    wm overrideredirect makes Tk recreate the OS window - which would pull
    the drawable out from under libvlc. Swapping the frame style in place
    keeps every hwnd alive, and libvlc resizes its picture to match.
    """
    mon = monitor_rect(hwnd)
    rect = window_rect(hwnd)
    if mon is None or rect is None or mon[2] <= 0 or mon[3] <= 0:
        return None
    style = _GetWindowLongW(hwnd, GWL_STYLE)
    was_zoomed = bool(_IsZoomed(hwnd))
    saved_placement = placement(hwnd) if was_zoomed else None
    x, y, w, h = mon
    # Clear WS_MAXIMIZE as well as WS_OVERLAPPEDWINDOW: leaving WS_MAXIMIZE on
    # a WS_POPUP window constrains it to the work area (taskbar stays over it)
    # and desyncs WINDOWPLACEMENT when unfullscreen() restores the style.
    _SetWindowLongW(
        hwnd, GWL_STYLE,
        (style & ~(WS_OVERLAPPEDWINDOW | WS_MAXIMIZE)) | WS_POPUP)
    _SetWindowPos(hwnd, None, x, y, w, h, SWP_FRAMECHANGED | SWP_NOZORDER)
    return (style, rect, was_zoomed, saved_placement)


def unfullscreen(hwnd, saved):
    """Undo borderless_fullscreen() with the state it handed back."""
    if saved is None:
        return
    if len(saved) == 2:
        style, rect = saved
        was_zoomed, saved_placement = bool(style & WS_MAXIMIZE), None
    else:
        style, rect, was_zoomed, saved_placement = saved
    cur = _GetWindowLongW(hwnd, GWL_STYLE)
    vis_min = cur & (WS_VISIBLE | WS_MINIMIZE)
    restored_style = (style & ~(WS_MAXIMIZE | WS_VISIBLE | WS_MINIMIZE)) | vis_min
    _SetWindowLongW(hwnd, GWL_STYLE, restored_style)
    shown = bool(cur & WS_VISIBLE) and not (cur & WS_MINIMIZE) and not _IsIconic(hwnd)
    if was_zoomed and shown:
        _SetWindowPos(hwnd, None, 0, 0, 0, 0,
                      SWP_FRAMECHANGED | SWP_NOZORDER | SWP_NOMOVE | SWP_NOSIZE)
        if (saved_placement is not None
                and saved_placement[0].showCmd == SW_SHOWMAXIMIZED):
            put_placement(hwnd, saved_placement)
        else:
            if rect is not None:
                x, y, w, h = rect
                _SetWindowPos(hwnd, None, x, y, w, h,
                              SWP_FRAMECHANGED | SWP_NOZORDER)
            _ShowWindow(hwnd, SW_SHOWMAXIMIZED)
    elif rect is not None:
        x, y, w, h = rect
        flags = SWP_FRAMECHANGED | SWP_NOZORDER | (0 if shown else SWP_NOACTIVATE)
        _SetWindowPos(hwnd, None, x, y, w, h, flags)
    else:
        _SetWindowPos(hwnd, None, 0, 0, 0, 0,
                      SWP_FRAMECHANGED | SWP_NOZORDER | SWP_NOMOVE | SWP_NOSIZE
                      | (0 if shown else SWP_NOACTIVATE))


def placement(hwnd):
    """Where a window is, for put_placement() to put it back: its
    WINDOWPLACEMENT (normal, maximized or minimized, and the rectangle it
    restores to) and the rectangle it is at.

    The two rectangles differ for a window snapped to a side or a corner
    of a monitor (Win+Left/Right, or dragged to the edge): the placement's
    is where it was before the snap, and that is where Windows puts it
    when it is shown again normally, as Tk's deiconify shows it. On the
    PC, a film snapped to the right half of a monitor came back from the
    stream swap at the smaller size it had before, and stayed there.
    """
    wp = WINDOWPLACEMENT(length=ctypes.sizeof(WINDOWPLACEMENT))
    _GetWindowPlacement(hwnd, ctypes.byref(wp))
    return wp, window_rect(hwnd)


def put_placement(hwnd, saved):
    """Put a window back where placement() found it, without activating it.

    A snapped window comes back at its snapped rectangle, but as a window
    that is merely there - no call snaps one - so a drag no longer gives
    it its size from before the snap. A maximized one is maximized again
    on the monitor it was on.
    """
    wp, rect = saved
    zoomed = wp.showCmd == SW_SHOWMAXIMIZED
    if _IsIconic(hwnd) or (_IsZoomed(hwnd)
                           and (not zoomed or window_rect(hwnd) != rect)):
        # Normal first: a placement set on a window still maximized does
        # not move it, measured in #26 (a browser maximized on one monitor
        # stayed on the other).
        _ShowWindow(hwnd, SW_SHOWNOACTIVATE)
    back = WINDOWPLACEMENT.from_buffer_copy(wp)
    back.showCmd = SW_SHOWMAXIMIZED if zoomed else SW_SHOWNOACTIVATE
    _SetWindowPlacement(hwnd, ctypes.byref(back))
    if not zoomed and rect is not None:
        x, y, w, h = rect
        _SetWindowPos(hwnd, None, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE)


def no_activate_on_click(hwnd):
    """Let clicks on this top-level window work without activating it.

    For controls floated over a fullscreen film: a click that made them
    the active window would take the keyboard (Space, Esc) away from the
    film and let the taskbar back over it. Tk answers Windows' "activate
    on click?" (WM_MOUSEACTIVATE) with yes for every window, and that
    answer beats the WS_EX_NOACTIVATE style - measured - so this window
    answers it itself. Returns the hook, which must be kept alive for as
    long as the window is.
    """
    prev = None

    def proc(h, msg, wp, lp):
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        return _CallWindowProcW(prev, h, msg, wp, lp)

    hook = WNDPROC(proc)
    prev = _SetWindowLongPtrW(hwnd, GWLP_WNDPROC,
                              ctypes.cast(hook, ctypes.c_void_p))
    return hook


def foreground():
    """The top-level window that has the keyboard now (0 if none)."""
    return _GetForegroundWindow() or 0


def is_cloaked(hwnd):
    """True if DWM is hiding this window (suspended UWP apps, windows on
    other Virtual Desktops)."""
    if not hwnd or _DwmGetWindowAttribute is None:
        return False
    cloaked = wintypes.DWORD(0)
    hr = _DwmGetWindowAttribute(
        hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return hr == 0 and bool(cloaked.value)


def all_windows():
    """[(hwnd, title)] for visible, titled top-level windows, front to
    back - the ones DWM is hiding too. A window on another virtual desktop
    is one of those, and still a window: the running copy's, VLC's, the
    stream's."""
    out = []

    @WNDENUMPROC
    def cb(hwnd, _lparam):
        if hwnd and _IsWindowVisible(hwnd):
            title = window_title(hwnd)
            if title:
                out.append((int(hwnd), title))
        return True

    _EnumWindows(cb, 0)
    return out


def list_windows():
    """all_windows() without the ones DWM is hiding: what is to be seen
    on this desktop, without the store apps Windows keeps suspended - a
    list to pick from."""
    return [(hwnd, title) for hwnd, title in all_windows() if not is_cloaked(hwnd)]


def window_title(hwnd):
    """A window's title; "" for one with none, or one that has gone. Never
    waits on the window's program: another process's title is read from
    what Windows keeps for it."""
    if not hwnd:
        return ""
    n = _GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    _GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def is_valid(hwnd):
    return bool(hwnd) and bool(_IsWindow(hwnd))


def is_minimized(hwnd):
    return bool(hwnd) and bool(_IsIconic(hwnd))


def restore(hwnd):
    """Un-minimize if minimized (leaving already-maximized windows
    maximized) and bring to front (foreground is best-effort)."""
    if _IsIconic(hwnd):
        _ShowWindow(hwnd, SW_RESTORE)
    _BringWindowToTop(hwnd)
    _SetForegroundWindow(hwnd)


def minimize(hwnd):
    _ShowWindow(hwnd, SW_MINIMIZE)


def windows_above(hwnd):
    """The windows in front of this one, front to back, for put_behind().
    Not the always-on-top ones: behind one of those is a place among them,
    and it would make this window one too."""
    above = []
    for other, _title in all_windows():
        if other == hwnd:
            return above
        if not _GetWindowLongW(other, GWL_EXSTYLE) & WS_EX_TOPMOST:
            above.append(other)
    return []                        # not among them: nothing is known to be


def put_behind(hwnd, above):
    """Put a window restore() raised back behind the windows that were in
    front of it: behind whichever of `above` is the lowest now, not the one
    that was then. The film is raised as it comes back, so it can be over
    the main window it was under, and behind the film alone the browser
    covered StreamSync's controls. With none of them up it stays where it
    is. Nothing is activated or moved."""
    now = [other for other, _title in all_windows()
           if other in above and other != hwnd and not is_minimized(other)]
    if now:
        _SetWindowPos(hwnd, now[-1], 0, 0, 0, 0,
                      SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)


def bring_forward(hwnd):
    """Un-minimize a window if it is minimized (left as it is otherwise:
    SW_RESTORE would also un-maximize it) and give it the keyboard. A
    process just started by the one in front - a second launch - may."""
    if _IsIconic(hwnd):
        _ShowWindow(hwnd, SW_RESTORE)
    _BringWindowToTop(hwnd)
    _SetForegroundWindow(hwnd)


def window_pid(hwnd):
    """The process id a window belongs to (0 if it is gone)."""
    if not hwnd:
        return 0
    pid = wintypes.DWORD()
    _GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def window_class(hwnd):
    """A window's class name: "TkTopLevel" for a Tk toplevel's frame."""
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    n = _GetClassNameW(hwnd, buf, len(buf))
    return buf.value[:n] if n > 0 else ""


def is_visible(hwnd):
    """Shown, with every window above it in its family shown too: False for
    a withdrawn Tk toplevel and anything inside it."""
    return bool(hwnd) and bool(_IsWindowVisible(hwnd))


def client_rect(hwnd):
    """(x, y, w, h) of a window's inside - no frame or title bar - in
    screen pixels, or None if Win32 cannot report it."""
    if not hwnd:
        return None
    rc = wintypes.RECT()
    if not _GetClientRect(hwnd, ctypes.byref(rc)):
        return None
    pt = wintypes.POINT(0, 0)
    if not _ClientToScreen(hwnd, ctypes.byref(pt)):
        return None
    return (pt.x, pt.y, rc.right - rc.left, rc.bottom - rc.top)


def child_rect(hwnd, class_prefix):
    """(x, y, w, h) on screen of the first visible window inside `hwnd`
    whose class name starts with class_prefix, or None. libvlc draws the
    film in such a child ("VLC video output ..."), sized to the picture
    itself, without the black bars around it."""
    if not hwnd:
        return None
    found = []

    @WNDENUMPROC
    def cb(child, _lparam):
        if (child and _IsWindowVisible(child)
                and window_class(child).startswith(class_prefix)):
            found.append(int(child))
            return False
        return True

    _EnumChildWindows(hwnd, cb, 0)
    if not found:
        return None
    rect = window_rect(found[0])
    if rect is None:
        return None
    x, y, w, h = rect
    return (x, y, w, h) if w > 0 and h > 0 else None


def find_by_pid(pid):
    """Best top-level window belonging to a process id."""
    best = None
    for hwnd, title in all_windows():        # on whichever desktop it is
        if window_pid(hwnd) == pid:
            if "vlc" in title.lower():
                return hwnd
            if best is None:
                best = hwnd
    return best


def window_exe(hwnd):
    """The file name of the program a window belongs to, lower case
    ("chrome.exe"); "" if Windows won't say (an elevated process, a
    window gone)."""
    pid = window_pid(hwnd)
    if not pid:
        return ""
    proc = _OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not proc:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if not _QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(size)):
            return ""
        return os.path.basename(buf.value).lower()
    finally:
        _CloseHandle(proc)


def find_stream_window(preferred_hwnd=None, title_hint=""):
    """The stream's browser window: the pinned pick if still alive and
    visible, else the saved title, else anything that looks like
    Twitch/Kick, else the one browser window open - looked for among the
    windows of this desktop first, and among those DWM is hiding (another
    virtual desktop's) only when none of them is it."""
    if preferred_hwnd and is_valid(preferred_hwnd) and is_visible(preferred_hwnd):
        return preferred_hwnd
    everything = all_windows()
    here = [(hwnd, title) for hwnd, title in everything if not is_cloaked(hwnd)]
    hwnd = _stream_among(here, title_hint)
    if hwnd is None and len(here) != len(everything):
        hwnd = _stream_among(everything, title_hint)
    return hwnd


def _stream_among(wins, title_hint):
    hint = (title_hint or "").strip().lower()
    if hint:
        for hwnd, title in wins:
            if hint in title.lower():
                return hwnd
    for hwnd, title in wins:
        t = title.lower()
        if "twitch" in t or "kick.com" in t:
            return hwnd
    # A live stream's tab is titled "... - Twitch", but a VOD's is named
    # after the VOD. A lone browser window is the stream; of several, any
    # pick is a guess, and a wrong one is raised over the film every pause.
    browsers = [hwnd for hwnd, _title in wins if window_exe(hwnd) in BROWSER_EXES]
    return browsers[0] if len(browsers) == 1 else None
