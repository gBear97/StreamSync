"""Tests for windowctl.py: cross-platform unit & AST checks (binding all
Win32/DWM APIs via _proto, restore() preserving maximized state,
borderless_fullscreen()/unfullscreen() handling WS_MAXIMIZE and failed
Win32 return codes, DWM-cloaked filtering, and visible preferred_hwnd),
plus live Win32 window checks on Windows."""

import ast
import ctypes
import importlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
from ctypes import wintypes

HERE = os.path.dirname(os.path.abspath(__file__))
TITLE = "WinCtlTest-9271"


def check_all_user32_calls_typed():
    """Verify windowctl.py binds every Win32/DWM API through _proto() with
    zero direct untyped user32.<Func>(...) calls remaining."""
    path = os.path.join(HERE, "windowctl.py")
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), "windowctl.py")
    direct = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in ("user32", "kernel32", "_dwmapi")):
            direct.append(f"{node.func.value.id}.{node.func.attr}")
    assert not direct, f"untyped Win32 calls remain in windowctl.py: {direct}"
    print("windowctl AST: all Win32/DWM calls go through typed _proto() wrappers")


def _load_windowctl_with_fake_win32():
    """Load windowctl against a fake Win32 layer so its logic can be unit
    tested on any OS (and without touching real desktop windows)."""
    state = {
        "styles": {},
        "zoomed": {},
        "iconic": {},
        "exstyles": {},
        "visible": {},
        "cloaked": {},
        "titles": {},
        "rects": {},
        "mon_rect": (0, 0, 1920, 1080),
        "mon_ok": True,
        "rect_ok": True,
        "client_ok": True,
        "screen_ok": True,
        "show_calls": [],
        "pos_calls": [],
        "behind": [],
        "dpi": 144,
        "placement_set": [],
        "enum_hwnds": [],
    }

    def _ptr_obj(p):
        # Extract underlying ctypes Structure/value from byref() or pointer
        return getattr(p, "_obj", p)

    class FakeDll:
        def __init__(self, funcs):
            self._funcs = funcs

    def fake_winfunctype(restype, *argtypes):
        def factory(spec):
            if callable(spec):
                return spec
            name, dll = spec
            fn = dll._funcs[name]

            def wrapper(*args):
                return fn(*args)

            wrapper._proto_name = name
            wrapper._restype = restype
            wrapper._argtypes = argtypes
            return wrapper
        return factory

    def _get_monitor_info(_hmon, mi_ptr):
        if not state["mon_ok"]:
            return 0
        mi = _ptr_obj(mi_ptr)
        x, y, w, h = state["mon_rect"]
        mi.rcMonitor = wintypes.RECT(x, y, x + w, y + h)
        mi.rcWork = wintypes.RECT(x, y, x + w, y + h - 40)
        return 1

    def _get_window_rect(hwnd, rc_ptr):
        if not state["rect_ok"]:
            return 0
        x, y, w, h = state["rects"].get(hwnd, (100, 100, 800, 600))
        rc = _ptr_obj(rc_ptr)
        rc.left, rc.top, rc.right, rc.bottom = x, y, x + w, y + h
        return 1

    def _set_window_pos(hwnd, after, x, y, w, h, flags):
        state["pos_calls"].append((hwnd, x, y, w, h, flags))
        if after and not flags & 0x0004:  # SWP_NOZORDER
            state["behind"].append((hwnd, after, flags))
            order = state["enum_hwnds"]      # front to back, as EnumWindows has it
            order.remove(hwnd)
            order.insert(order.index(after) + 1, hwnd)
        if not (flags & 0x0003):  # neither NOSIZE nor NOMOVE
            state["rects"][hwnd] = (x, y, w, h)
        return 1

    def _to_top(hwnd):
        order = state["enum_hwnds"]
        if hwnd in order:
            order.remove(hwnd)
            order.insert(0, hwnd)
        return 1

    def _get_style(hwnd, idx):
        if idx == -20:  # GWL_EXSTYLE
            return state["exstyles"].get(hwnd, 0)
        return state["styles"].get(hwnd, 0x14CF0000)

    def _grow_by_frame(rc_ptr, _style, _menu, _ex, dpi=96):
        # Windows' own numbers at 100% and 150%, for a fixed-size window
        side, top, bottom = {96: (8, 31, 8), 144: (11, 45, 11)}[dpi]
        rc = _ptr_obj(rc_ptr)
        rc.left, rc.top = rc.left - side, rc.top - top
        rc.right, rc.bottom = rc.right + side, rc.bottom + bottom
        return 1

    def _set_style(hwnd, _idx, val):
        old = state["styles"].get(hwnd, 0)
        state["styles"][hwnd] = val
        return old

    def _show_window(hwnd, cmd):
        state["show_calls"].append((hwnd, cmd))
        if cmd == 9:  # SW_RESTORE
            state["iconic"][hwnd] = False
            state["zoomed"][hwnd] = False
        elif cmd == 3:  # SW_SHOWMAXIMIZED
            state["zoomed"][hwnd] = True
            state["iconic"][hwnd] = False
        elif cmd == 6:  # SW_MINIMIZE
            state["iconic"][hwnd] = True
        elif cmd == 4:  # SW_SHOWNOACTIVATE
            state["iconic"][hwnd] = False
            state["zoomed"][hwnd] = False
        return 1

    def _get_placement(hwnd, wp_ptr):
        wp = _ptr_obj(wp_ptr)
        wp.showCmd = 3 if state["zoomed"].get(hwnd) else 1
        wp.rcNormalPosition = wintypes.RECT(100, 100, 900, 700)
        return 1

    def _set_placement(hwnd, wp_ptr):
        wp = _ptr_obj(wp_ptr)
        state["placement_set"].append((hwnd, wp.showCmd))
        state["zoomed"][hwnd] = (wp.showCmd == 3)
        return 1

    def _get_text_len(hwnd):
        return len(state["titles"].get(hwnd, ""))

    def _get_text(hwnd, buf, n):
        t = state["titles"].get(hwnd, "")[: max(0, n - 1)]
        buf.value = t
        return len(t)

    def _enum_windows(cb, lp):
        for h in list(state["enum_hwnds"]):
            if not cb(h, lp):
                break
        return 1

    def _dwm_get_attr(hwnd, attr, out_ptr, _size):
        if attr == 14:
            _ptr_obj(out_ptr).value = 1 if state["cloaked"].get(hwnd) else 0
            return 0
        return -1

    def _get_client_rect(_hwnd, rc_ptr):
        if not state["client_ok"]:
            return 0
        rc = _ptr_obj(rc_ptr)
        rc.left, rc.top, rc.right, rc.bottom = 0, 0, 640, 360
        return 1

    def _client_to_screen(_hwnd, pt_ptr):
        if not state["screen_ok"]:
            return 0
        pt = _ptr_obj(pt_ptr)
        pt.x, pt.y = 50, 60
        return 1

    user32_funcs = {
        "MonitorFromWindow": lambda h, _f: 1 if h else 0,
        "GetMonitorInfoW": _get_monitor_info,
        "GetWindowLongW": _get_style,
        "SetWindowLongW": _set_style,
        "SetWindowLongPtrW": lambda h, i, p: 0,
        "GetWindowPlacement": _get_placement,
        "SetWindowPlacement": _set_placement,
        "GetForegroundWindow": lambda: 0,
        "CallWindowProcW": lambda prev, h, m, wp, lp: 0,
        "GetClientRect": _get_client_rect,
        "ClientToScreen": _client_to_screen,
        "GetWindowRect": _get_window_rect,
        "GetDpiForWindow": lambda h: state["dpi"],
        "AdjustWindowRectExForDpi": _grow_by_frame,
        "AdjustWindowRectEx": _grow_by_frame,
        "SetWindowPos": _set_window_pos,
        "IsIconic": lambda h: int(bool(state["iconic"].get(h))),
        "IsZoomed": lambda h: int(bool(state["zoomed"].get(h))),
        "ShowWindow": _show_window,
        "IsWindowVisible": lambda h: int(bool(state["visible"].get(h))),
        "EnumWindows": _enum_windows,
        "EnumChildWindows": lambda h, cb, lp: 1,
        "GetWindowTextLengthW": _get_text_len,
        "GetWindowTextW": _get_text,
        "IsWindow": lambda h: int(h in state["titles"] or h in state["rects"]),
        "BringWindowToTop": _to_top,
        "SetForegroundWindow": lambda h: 1,
        "GetWindowThreadProcessId": lambda h, pid_ptr: (
            setattr(_ptr_obj(pid_ptr), "value", state.get("pids", {}).get(h, 0)), 0)[1],
        "GetClassNameW": lambda h, buf, n: 0,
    }
    kernel32_funcs = {
        "OpenProcess": lambda *a: 0,
        "QueryFullProcessImageNameW": lambda *a: 0,
        "CloseHandle": lambda *a: 1,
    }
    dwmapi_funcs = {
        "DwmGetWindowAttribute": _dwm_get_attr,
    }

    fake_windll = types.SimpleNamespace(
        user32=FakeDll(user32_funcs),
        kernel32=FakeDll(kernel32_funcs),
        dwmapi=FakeDll(dwmapi_funcs),
    )

    had_windll = hasattr(ctypes, "windll")
    saved_windll = getattr(ctypes, "windll", None)
    had_winfunctype = hasattr(ctypes, "WINFUNCTYPE")
    saved_winfunctype = getattr(ctypes, "WINFUNCTYPE", None)
    saved_mod = sys.modules.pop("windowctl", None)
    try:
        ctypes.windll = fake_windll
        ctypes.WINFUNCTYPE = fake_winfunctype
        mod = importlib.import_module("windowctl")
        return mod, state, (had_windll, saved_windll, had_winfunctype, saved_winfunctype, saved_mod)
    except Exception:
        if had_windll:
            ctypes.windll = saved_windll
        elif hasattr(ctypes, "windll"):
            delattr(ctypes, "windll")
        if had_winfunctype:
            ctypes.WINFUNCTYPE = saved_winfunctype
        elif hasattr(ctypes, "WINFUNCTYPE"):
            delattr(ctypes, "WINFUNCTYPE")
        if saved_mod is not None:
            sys.modules["windowctl"] = saved_mod
        raise


def _restore_fake_win32(saved):
    had_windll, saved_windll, had_winfunctype, saved_winfunctype, saved_mod = saved
    sys.modules.pop("windowctl", None)
    if saved_mod is not None:
        sys.modules["windowctl"] = saved_mod
    if had_windll:
        ctypes.windll = saved_windll
    elif hasattr(ctypes, "windll"):
        delattr(ctypes, "windll")
    if had_winfunctype:
        ctypes.WINFUNCTYPE = saved_winfunctype
    elif hasattr(ctypes, "WINFUNCTYPE"):
        delattr(ctypes, "WINFUNCTYPE")


def run_mocked_unit_tests():
    check_all_user32_calls_typed()
    wctl, st, saved = _load_windowctl_with_fake_win32()
    try:
        # 1. restore() does NOT call SW_RESTORE on already-maximized window
        h_max = 0x90000001  # > 0x80000000 (64-bit unsigned HWND)
        st["zoomed"][h_max] = True
        st["iconic"][h_max] = False
        wctl.restore(h_max)
        assert st["show_calls"] == [], f"restore un-maximized window: {st['show_calls']}"
        assert st["zoomed"][h_max] is True

        # restore() DOES call SW_RESTORE when minimized
        st["iconic"][h_max] = True
        wctl.restore(h_max)
        assert st["show_calls"] == [(h_max, wctl.SW_RESTORE)], st["show_calls"]

        # 2. borderless_fullscreen() clears WS_MAXIMIZE and unfullscreen() restores zoomed state
        h_fs = 0x200
        st["styles"][h_fs] = wctl.WS_OVERLAPPEDWINDOW | wctl.WS_MAXIMIZE | 0x10000000
        st["zoomed"][h_fs] = True
        st["rects"][h_fs] = (-8, -8, 1936, 1056)
        fs_saved = wctl.borderless_fullscreen(h_fs)
        assert fs_saved is not None
        assert not (st["styles"][h_fs] & wctl.WS_MAXIMIZE), "WS_MAXIMIZE stayed set"
        assert (st["styles"][h_fs] & wctl.WS_POPUP) == wctl.WS_POPUP
        assert st["rects"][h_fs] == (0, 0, 1920, 1080)

        wctl.unfullscreen(h_fs, fs_saved)
        assert st["zoomed"][h_fs] is True, "unfullscreen did not restore maximized state"
        assert st["placement_set"][-1] == (h_fs, wctl.SW_SHOWMAXIMIZED)

        # 3. Failed GetMonitorInfoW / GetWindowRect / GetClientRect / ClientToScreen return None
        st["mon_ok"] = False
        assert wctl.monitor_rect(h_fs) is None
        assert wctl.borderless_fullscreen(h_fs) is None
        st["mon_ok"] = True
        st["rect_ok"] = False
        assert wctl.window_rect(h_fs) is None
        st["rect_ok"] = True
        st["client_ok"] = False
        assert wctl.client_rect(h_fs) is None
        st["client_ok"] = True
        st["screen_ok"] = False
        assert wctl.client_rect(h_fs) is None
        st["screen_ok"] = True
        assert wctl.client_rect(h_fs) == (50, 60, 640, 360)

        # 4. list_windows() skips DWM-cloaked windows and handles >32-bit HWNDs
        h_ok = 0x80001234
        h_cloaked = 0x80005678
        h_hidden = 0x80009999
        st["enum_hwnds"] = [h_ok, h_cloaked, h_hidden]
        st["visible"] = {h_ok: True, h_cloaked: True, h_hidden: False}
        st["cloaked"] = {h_ok: False, h_cloaked: True, h_hidden: False}
        st["titles"] = {
            h_ok: "Stream - Twitch",
            h_cloaked: "Settings",
            h_hidden: "Hidden Helper",
        }
        assert wctl.list_windows() == [(h_ok, "Stream - Twitch")], wctl.list_windows()
        # ...which all_windows() keeps: a window on another virtual desktop is cloaked too
        assert wctl.all_windows() == [(h_ok, "Stream - Twitch"), (h_cloaked, "Settings")], \
            wctl.all_windows()
        st["pids"] = {h_cloaked: 4242}
        assert wctl.find_by_pid(4242) == h_cloaked, "a window on another desktop was not found"

        # 5. find_stream_window() requires preferred_hwnd to be valid AND visible
        stream_window_fallback(wctl)

        # 6. the room a window has beside the taskbar (40 px here), and the
        # move that brings one clear of it
        h_main = 0x300
        assert wctl.work_area(h_main) == (0, 0, 1920, 1040), wctl.work_area(h_main)
        assert wctl.room_inside(h_main) == (1920 - 22, 1040 - 56), wctl.room_inside(h_main)
        st["dpi"] = 0                    # Windows would not say: the plain call
        assert wctl.room_inside(h_main) == (1920 - 16, 1040 - 39), wctl.room_inside(h_main)
        for rect, want in (((100, 100, 800, 600), None), ((100, 100, 800, 940), None),
                           ((100, 101, 800, 940), (100, 100)), ((78, 78, 862, 1052), (78, 0)),
                           ((1500, -20, 800, 600), (1120, 0))):
            st["rects"][h_main] = rect
            assert wctl.into_work_area(h_main) == want, (rect, wctl.into_work_area(h_main))
        st["mon_ok"] = False
        assert (wctl.work_area(h_main), wctl.room_inside(h_main),
                wctl.into_work_area(h_main)) == (None, None, None)
        st["mon_ok"] = True

        # 7. a window that was up goes back behind the ones in front of it
        film, chat, browser, under, tool = 0x401, 0x402, 0x403, 0x404, 0x405
        order = [tool, film, chat, browser, under]
        st["titles"] = {h: hex(h) for h in order}
        st["visible"] = {h: True for h in order}
        st["cloaked"], st["iconic"] = {}, {}
        st["exstyles"] = {tool: wctl.WS_EX_TOPMOST}
        st["enum_hwnds"] = order
        assert wctl.windows_above(browser) == [film, chat], \
            "an always-on-top window counts as in front: behind it is among them"
        assert wctl.windows_above(film) == [] and wctl.windows_above(0x999) == []

        def pause_and_resume(order, meanwhile=lambda: None):
            """The swap over a z-order: the film hidden, the browser raised,
            then the film shown again - on top, as Tk's deiconify puts it -
            and the browser put back. Returns the order it leaves."""
            st["enum_hwnds"] = list(order)
            st["visible"], st["iconic"] = {h: True for h in order}, {}
            above = wctl.windows_above(browser)
            st["visible"][film] = False
            wctl.restore(browser)
            assert st["enum_hwnds"][0] == browser
            meanwhile()
            st["visible"][film] = True
            _raise = wctl._BringWindowToTop
            _raise(film)
            st["behind"].clear()
            wctl.put_behind(browser, above)
            assert [f for _, _, f in st["behind"]] in ([], [
                wctl.SWP_NOMOVE | wctl.SWP_NOSIZE | wctl.SWP_NOACTIVATE]), st["behind"]
            return st["enum_hwnds"]

        # the main window in front, as just after a press of Sync: with the
        # film raised over it, the browser has to go behind the main window
        # (chat plays its part here), not behind the film
        for order, want in (([chat, film, browser, under], [film, chat, browser, under]),
                            ([film, chat, browser, under], [film, chat, browser, under]),
                            ([chat, browser, film, under], [film, chat, browser, under]),
                            ([browser, chat, film, under], [film, browser, chat, under])):
            got = pause_and_resume(order)
            assert got == want, ([hex(h) for h in order], [hex(h) for h in got])
        # minimized or closed meanwhile: behind what is left
        assert pause_and_resume([film, chat, browser, under],
                                lambda: st["iconic"].update({chat: True}))[:2] == [film, browser]
        assert pause_and_resume([chat, browser, film, under],
                                lambda: st["visible"].update({chat: False}))[:2] == [film, browser]
        assert st["behind"] == [], "with none of them left it was moved all the same"
    finally:
        _restore_fake_win32(saved)
    print("windowctl mocked unit tests: restore, borderless_fullscreen/WS_MAXIMIZE, "
          "return codes, DWM cloaking, visible preferred_hwnd, room beside the taskbar, "
          "a window put back behind others OK")


def stream_window_fallback(windowctl):
    """Automatic's pick: a Twitch or Kick title first, else the browser
    window if it is the only one - a VOD's tab is named after the VOD,
    not Twitch. Of several browser windows none is guessed at. A saved
    title and a pinned window that is still alive and visible come before all that."""
    saved = (windowctl.all_windows, windowctl.window_exe,
             windowctl.is_valid, windowctl.is_visible, windowctl.is_cloaked)

    def desktop(*wins):              # (hwnd, title, program)
        windowctl.all_windows = lambda: [(h, t) for h, t, _exe in wins]
        exes = {h: exe for h, _t, exe in wins}
        windowctl.window_exe = lambda h: exes.get(h, "")

    vod = (11, "Day 3 of the marathon - Google Chrome", "chrome.exe")
    others = [(12, "Downloads", "explorer.exe"), (13, "StreamSync", "python.exe"),
              (14, "notes.txt - Notepad", "notepad.exe")]
    windowctl.is_valid = lambda h: h in (99, 98, 97)
    windowctl.is_visible = lambda h: h in (99, 97)
    windowctl.is_cloaked = lambda h: h in (97, 31, 32)    # 31, 32: on another virtual desktop
    try:
        desktop(vod, *others)
        assert windowctl.find_stream_window() == 11, "the lone browser wasn't picked"
        desktop(*others, (21, "A film night - Personal - Microsoft\u200b Edge", "msedge.exe"))
        assert windowctl.find_stream_window() == 21, "a lone Edge wasn't picked"
        desktop(vod, *others, (22, "Inbox \u2014 Mozilla Firefox", "firefox.exe"))
        assert windowctl.find_stream_window() is None, "guessed between two browsers"
        desktop(vod, *others, (23, "Picture in picture", "chrome.exe"))
        assert windowctl.find_stream_window() is None, "guessed between two windows"
        desktop(vod, *others, (24, "streamer - Twitch \u2014 Mozilla Firefox",
                               "firefox.exe"))
        assert windowctl.find_stream_window() == 24, "Twitch lost to the browser rule"
        desktop(vod, *others)
        assert windowctl.find_stream_window(None, "Notes.txt") == 14, "saved title lost"
        assert windowctl.find_stream_window(99, "Notes.txt") == 99, "pinned pick lost"
        # Valid-but-hidden (98) must fall through; a pick on another virtual desktop
        # (97, cloaked) is still the pick
        assert windowctl.find_stream_window(98, "Notes.txt") == 14, \
            "hidden preferred_hwnd was returned"
        assert windowctl.find_stream_window(97, "Notes.txt") == 97, \
            "a pinned window on another desktop was let go of"
        desktop(*others)
        assert windowctl.find_stream_window() is None, "picked a window with no browser"
        # Another virtual desktop's windows: this desktop's come first...
        elsewhere = (31, "other - Twitch - Google Chrome", "chrome.exe")
        desktop(elsewhere, vod, *others)
        assert windowctl.find_stream_window() == 11, \
            "a browser on another desktop stopped the lone browser here being picked"
        desktop(elsewhere, (24, "streamer - Twitch \u2014 Mozilla Firefox", "firefox.exe"), *others)
        assert windowctl.find_stream_window() == 24, "another desktop's Twitch came first"
        # ...and theirs are found when this desktop has nothing: not "no stream window"
        desktop(elsewhere, *others)
        assert windowctl.find_stream_window() == 31, "the stream on another desktop was not found"
        desktop((32, "Day 3 of the marathon - Google Chrome", "chrome.exe"), *others)
        assert windowctl.find_stream_window(None, "day 3") == 32, "a saved title there was not found"
        print("Automatic: Twitch/Kick title, else the one browser window; "
              "two browsers or two of one browser's windows: no guess; "
              "hidden preferred_hwnd skipped; this desktop first, another desktop's after")
    finally:
        (windowctl.all_windows, windowctl.window_exe,
         windowctl.is_valid, windowctl.is_visible, windowctl.is_cloaked) = saved


def film_placement(windowctl):
    """The stream swap reads the film window's placement before Tk's
    withdraw and puts it back after its deiconify: the window must be
    where it was - moved and sized by Windows (a drag, not Tk), maximized,
    and snapped to the right half of its monitor, where this desktop lets
    a test press Win+Right (the snap is skipped otherwise)."""
    import tkinter as tk

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)   # as the app runs
    except Exception:
        pass
    u32 = ctypes.windll.user32
    root = tk.Tk()
    root.title("PlacementTest-9271")
    try:
        root.geometry("480x270+120+120")
        root.update()
        hwnd = int(root.frame(), 16)
        hw = wintypes.HWND(hwnd)

        def settle():
            for _ in range(5):
                root.update()
                time.sleep(0.05)

        def hide_and_show(put):
            saved = windowctl.placement(hwnd)
            root.withdraw()
            settle()
            root.deiconify()
            root.update_idletasks()
            if put:
                windowctl.put_placement(hwnd, saved)
            settle()

        u32.SetWindowPos(hw, None, 200, 150, 640, 360,
                         windowctl.SWP_NOZORDER | windowctl.SWP_NOACTIVATE)
        settle()
        want = windowctl.window_rect(hwnd)
        assert want[2:] == (640, 360), want
        hide_and_show(True)
        assert windowctl.window_rect(hwnd) == want, (windowctl.window_rect(hwnd), want)

        u32.ShowWindow(hw, 3)                  # SW_MAXIMIZE
        settle()
        assert u32.IsZoomed(hw)
        # restore() on an already-maximized window must keep it maximized
        windowctl.restore(hwnd)
        settle()
        assert u32.IsZoomed(hw), "restore() un-maximized a maximized window"
        # borderless_fullscreen + unfullscreen on a maximized window preserves maximized state
        fs_saved = windowctl.borderless_fullscreen(hwnd)
        settle()
        assert windowctl.window_rect(hwnd) == windowctl.monitor_rect(hwnd)
        windowctl.unfullscreen(hwnd, fs_saved)
        settle()
        assert u32.IsZoomed(hw), "unfullscreen() lost maximized state"

        want = windowctl.window_rect(hwnd)
        hide_and_show(True)
        assert u32.IsZoomed(hw), "came back not maximized"
        assert windowctl.window_rect(hwnd) == want, (windowctl.window_rect(hwnd), want)
        u32.ShowWindow(hw, windowctl.SW_RESTORE)
        settle()
        assert windowctl.window_rect(hwnd) == (200, 150, 640, 360), \
            windowctl.window_rect(hwnd)
        print("placement: a window moved by Windows, and one maximized, come "
              "back where they were from withdraw and deiconify")

        before = windowctl.window_rect(hwnd)
        snapped = snap_right(windowctl, root, hwnd)
        if snapped is None:
            print("SKIPPED snapped placement: this desktop would not let the "
                  "test snap a window (no keyboard focus, or no snap)")
            return
        root.lift()
        root.focus_force()
        settle()
        assert windowctl.window_rect(hwnd) == snapped, \
            ("lift and focus_force moved a snapped window",
             windowctl.window_rect(hwnd), snapped)
        root.deiconify()
        settle()
        shown_kept = windowctl.window_rect(hwnd) == snapped
        hide_and_show(False)
        tk_kept = windowctl.window_rect(hwnd) == snapped
        print(f"snapped {before} to {snapped}; Tk's deiconify of the window "
              f"shown: {'kept the snap' if shown_kept else 'lost it'}; "
              f"withdraw and deiconify alone: "
              f"{'kept it' if tk_kept else f'lost it, back at {windowctl.window_rect(hwnd)}'}")
        if not shown_kept or not tk_kept:
            snapped = snap_right(windowctl, root, hwnd)
            assert snapped is not None, "the window would not snap a second time"
        hide_and_show(True)
        assert windowctl.window_rect(hwnd) == snapped, \
            (windowctl.window_rect(hwnd), snapped)
        print("placement: a snapped window comes back at its snapped rectangle")
    finally:
        root.destroy()


def browser_behind(windowctl):
    """The stream swap's z-order on real windows, whichever of the three was
    in front before the pause: the browser comes back behind the main
    window and the film, though the film is over the main window by then."""
    import tkinter as tk

    root = tk.Tk()
    try:
        wins = {"main": root, "film": tk.Toplevel(root), "browser": tk.Toplevel(root)}
        for n, (name, w) in enumerate(wins.items()):
            w.title(f"SwapOrderTest-9271 {name}")
            w.geometry(f"320x200+{140 + 30 * n}+{140 + 30 * n}")

        def settle():
            for _ in range(4):
                root.update()
                time.sleep(0.03)
        settle()
        hwnds = {int(w.frame(), 16): name for name, w in wins.items()}
        browser = next(h for h, name in hwnds.items() if name == "browser")

        def order():
            return [hwnds[h] for h, _title in windowctl.all_windows() if h in hwnds]

        for before, want in ((["main", "film", "browser"], ["film", "main", "browser"]),
                             (["film", "main", "browser"], ["film", "main", "browser"]),
                             (["main", "browser", "film"], ["film", "main", "browser"])):
            for name in reversed(before):
                wins[name].lift()
                settle()
            assert order() == before, (before, order())
            above = windowctl.windows_above(browser)
            wins["film"].withdraw()
            windowctl.restore(browser)
            settle()
            assert order()[0] == "browser", order()
            wins["film"].deiconify()
            settle()
            windowctl.put_behind(browser, above)
            settle()
            assert order() == want, (before, order())
    finally:
        root.destroy()
    print("swap order: a browser that was up goes back behind the film and the main "
          "window, whichever of those was in front")


def snap_right(windowctl, root, hwnd):
    u32 = ctypes.windll.user32
    u32.SetForegroundWindow(hwnd)
    for _ in range(10):
        root.update()
        time.sleep(0.05)
    if windowctl.foreground() != hwnd:
        return None

    def apart():
        wp, rect = windowctl.placement(hwnd)
        r = wp.rcNormalPosition
        return (r.left, r.top, r.right - r.left, r.bottom - r.top) != rect

    VK_LWIN, VK_RIGHT, KEYEVENTF_KEYUP = 0x5B, 0x27, 0x0002
    try:
        u32.keybd_event(VK_LWIN, 0, 0, 0)
        u32.keybd_event(VK_RIGHT, 0, 0, 0)
        u32.keybd_event(VK_RIGHT, 0, KEYEVENTF_KEYUP, 0)
    finally:
        u32.keybd_event(VK_LWIN, 0, KEYEVENTF_KEYUP, 0)
    deadline = time.time() + 3
    while time.time() < deadline and not apart():
        root.update()
        time.sleep(0.05)
    last = None
    while time.time() < deadline and windowctl.window_rect(hwnd) != last:
        last = windowctl.window_rect(hwnd)
        root.update()
        time.sleep(0.15)
    return windowctl.window_rect(hwnd) if apart() else None


def main():
    run_mocked_unit_tests()
    if sys.platform != "win32":
        print(f"SKIPPED live Win32 checks: windowctl is Windows-only, this is {sys.platform} "
              "(use test_macwindowctl.py on macOS)")
        print("WINDOWCTL TEST PASSED")
        return
    import windowctl  # touches ctypes.windll, so only after the guard

    stream_window_fallback(windowctl)
    film_placement(windowctl)
    browser_behind(windowctl)

    tmp = tempfile.mkdtemp(prefix="winctl-test-")
    shown = os.path.join(tmp, "shown")
    proc = subprocess.Popen([
        sys.executable, "-c",
        f"import tkinter as tk; r = tk.Tk(); r.title('{TITLE}'); "
        f"r.geometry('200x100+50+50'); r.update(); open({shown!r}, 'w')"
        ".close(); r.mainloop()",
    ])
    try:
        deadline = time.time() + 60
        while not os.path.exists(shown):
            assert proc.poll() is None, \
                f"the test window's process exited ({proc.returncode})"
            assert time.time() < deadline, "the test window never opened"
            time.sleep(0.05)
        hwnd = None
        deadline = time.time() + 5
        while time.time() < deadline and hwnd is None:
            for h, t in windowctl.list_windows():
                if t == TITLE:
                    hwnd = h
                    break
            time.sleep(0.2)
        assert hwnd, "spawned window never appeared in list_windows()"
        assert windowctl.is_valid(hwnd)
        assert windowctl.find_by_pid(proc.pid) == hwnd
        exe = windowctl.window_exe(hwnd)
        assert exe == os.path.basename(sys.executable).lower(), exe
        assert windowctl.window_exe(0) == "", "a window that isn't there has a program"
        print(f"the spawned window's program read: {exe}")
        assert windowctl.window_title(hwnd) == TITLE, windowctl.window_title(hwnd)
        assert windowctl.window_title(0) == "", "a window that isn't there has a title"

        windowctl.minimize(hwnd)
        time.sleep(0.4)
        assert windowctl.is_minimized(hwnd), "window did not minimize"
        assert windowctl.window_title(hwnd) == TITLE, "a minimized window lost its title"
        windowctl.restore(hwnd)
        time.sleep(0.4)
        assert not windowctl.is_minimized(hwnd), "window did not restore"
        print("hwnd found by title and pid; minimize + restore both verified")
        fg = windowctl.foreground()
        assert isinstance(fg, int) and (fg == 0 or windowctl.is_valid(fg)), fg
        print(f"foreground window read: {hex(fg)}")
        print("WINDOWCTL TEST PASSED")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
