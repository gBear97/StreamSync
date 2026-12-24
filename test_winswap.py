"""The Windows adapter's stream swap, driven with fakes: the film window
comes back exactly where it was.

No Windows, no window, no Win32: windowctl is replaced by a fake before
ui/platform_win.py imports it, so the real shared shell is built here with
the Windows adapter on every OS, over test_macswap's fake Tk. The film
window is a fake that keeps a rectangle the way Windows does - where it is,
and where it restores to - and comes back from Tk's withdraw and
deiconify the way the PC showed: a window snapped to half a monitor comes
back at its size from before the snap. What is tested:

- a snapped film comes back from a pause at its snapped rectangle, round
  after round (on the PC it came back smaller, at the lower right, and
  stayed there);
- a maximized film comes back maximized, at the same place;
- a fullscreen film leaves fullscreen before its placement is read, so the
  placement is the window's own, and comes back fullscreen over a window
  put back first: leaving fullscreen later returns it to the snap;
- a snapped film that is up keeps its snap when it goes fullscreen (F,
  a double-click) and when it is shown again (Open film...): Tk's
  deiconify would un-snap it, so a window that is up is only raised;
- a film that is not fullscreen is not touched by the fullscreen step on
  the way out: not shown, not moved;
- a film window the user closed or minimized stays that way through the
  pause and after it, fullscreen or not;
- a film brought back by hand during the pause is left where it is;
- the browser is raised on the pause and put back as it was on the
  resume: minimized if it was, else left up, behind the windows that were
  in front of it (it was minimized all the same, and a stream on a second
  monitor was gone after the first pause);
- the main window's minimum is no more than the taskbar leaves room for,
  and a window Windows opened partly under it is moved clear;
- every pause and resume leaves a few "swap: ..." lines in the log - what
  asked for it, the browser window restored or minimized and its title,
  the film window hidden, left alone or shown again and where, fullscreen
  left and given back, the VLC app's window, a failure - and the resume
  every sync sends with nothing up leaves none.
"""

import sys
import types

import test_macswap as mac
from test_macswap import Ctl, Dialogs, FakeTk, Log, Player, Quiet, Var, Widget, Widgets

DELL = (0, 0, 2560, 1440)              # the film's monitor
SNAPPED = (1273, 0, 1294, 1400)        # Win+Right on it
BEFORE_SNAP = (1797, 541, 974, 578)    # where the PC's film came back to
MAXIMIZED = (-8, -8, 2576, 1400)
BROWSER = 0xB0
VLC = 0xC0                             # the VLC app's window
TITLES = {BROWSER: "xQc - Twitch - Brave", VLC: "film.mkv - VLC media player"}


class Win(mac.Window):
    """A Toplevel as Tk on Windows has it: a state, an OS frame, and the
    two rectangles Windows keeps for a window - where it is, and where it
    restores to. Snapped, the two differ; maximized, it is at MAXIMIZED.

    deiconify() shows the window the way Tk's SW_SHOWNOACTIVATE does, as
    test_windowctl measured it on CI's Windows: a snapped one, hidden or
    up, goes back to its rectangle from before the snap. A hidden
    maximized one may come back maximized (Tk remembers) or not;
    `tk_keeps_zoom` picks which."""
    count = 0

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        Win.count += 1
        self.hwnd = 0x1000 + Win.count
        self.tkstate = "normal"
        self.rect = self.normal = (80, 80, 974, 578)
        self.snapped = False
        self.tk_keeps_zoom = False
        self.shows = 0
        self.idle_runs = 0

    def frame(self):
        return hex(self.hwnd)

    def state(self):
        return self.tkstate

    def withdraw(self):
        super().withdraw()
        self.tkstate = "withdrawn"

    def iconify(self):
        self.shown = False
        self.tkstate = "iconic"

    def deiconify(self):
        if self.shown:
            if self.snapped:
                self.rect, self.snapped = self.normal, False
            return
        super().deiconify()
        self.shows += 1
        if self.tkstate == "zoomed" or (self.tkstate == "withdrawn"
                                        and self.rect == MAXIMIZED):
            if self.tk_keeps_zoom:
                self.tkstate = "zoomed"
                return
        if self.snapped or self.rect == MAXIMIZED:
            self.rect, self.snapped = self.normal, False
        self.tkstate = "normal"

    def update_idletasks(self):
        self.idle_runs += 1

    # what the user does
    def snap(self):
        self.rect, self.snapped = SNAPPED, True

    def maximize(self):
        self.rect, self.tkstate = MAXIMIZED, "zoomed"

    def move(self, rect):
        self.rect = self.normal = rect
        self.snapped = False


class Windowctl(types.ModuleType):
    """windowctl over the Win windows above, recording what it was asked."""

    def __init__(self):
        super().__init__("windowctl")
        self.windows = {}
        self.calls = []
        self.fs_rect = None
        self.vlc = None              # the VLC app's window, once it has one
        self.fail = None             # an exception restore() raises
        self.fail_minimize = None    # an exception minimize() raises
        self.found_stream = BROWSER
        self.find_calls = []
        self.minimized = set()
        self.above = []              # the windows in front of the browser
        self.room = None             # the most the main window's inside can be
        self.move_to = None          # where into_work_area() says it belongs
        self.visible = True
        self.child_rects = {}
        self.client_rects = {}

    def win(self, hwnd):
        return self.windows[hwnd]

    # the film window
    def placement(self, hwnd):
        # windowctl's shape: (the WINDOWPLACEMENT, the rectangle it is at)
        w = self.win(hwnd)
        self.calls.append(("placement", w.rect))
        return {"zoomed": w.tkstate == "zoomed", "normal": w.normal}, w.rect

    def put_placement(self, hwnd, saved):
        (wp, rect), w = saved, self.win(hwnd)
        self.calls.append(("put_placement", rect))
        w.normal, w.rect, w.snapped = wp["normal"], rect, False
        w.tkstate = "zoomed" if wp["zoomed"] else "normal"

    def borderless_fullscreen(self, hwnd):
        w = self.win(hwnd)
        self.calls.append(("fullscreen", w.rect))
        saved, w.rect = w.rect, DELL
        return saved

    def unfullscreen(self, hwnd, saved):
        self.calls.append(("unfullscreen", saved))
        self.win(hwnd).rect = saved

    def monitor_rect(self, hwnd):
        return DELL

    # the browser
    def find_stream_window(self, preferred=None, title=""):
        self.find_calls.append((preferred, title))
        return preferred or self.found_stream

    def restore(self, hwnd):
        if self.fail is not None:
            raise self.fail
        self.calls.append(("restore", hwnd))
        self.minimized.discard(hwnd)

    def minimize(self, hwnd):
        if self.fail_minimize is not None:
            raise self.fail_minimize
        self.calls.append(("minimize", hwnd))
        self.minimized.add(hwnd)

    def bring_forward(self, hwnd):
        self.calls.append(("bring_forward", hwnd))
        self.minimized.discard(hwnd)

    def windows_above(self, hwnd):
        return list(self.above)

    def put_behind(self, hwnd, above):
        self.calls.append(("put_behind", hwnd, tuple(above)))

    def room_inside(self, hwnd):
        return self.room

    def into_work_area(self, hwnd):
        return self.move_to

    def is_valid(self, hwnd):
        return True

    def is_visible(self, hwnd):
        return self.visible

    def is_minimized(self, hwnd):
        return hwnd in self.minimized

    def child_rect(self, hwnd, cls):
        return self.child_rects.get((hwnd, cls))

    def client_rect(self, hwnd):
        return self.client_rects.get(hwnd)

    def list_windows(self):
        return []

    def find_by_pid(self, pid):
        return self.vlc

    def window_title(self, hwnd):
        return TITLES.get(hwnd, "")

    def foreground(self):
        return 0

    def no_activate_on_click(self, hwnd):
        return object()

    def names(self):
        return [c[0] for c in self.calls]


wc = Windowctl()
sys.modules["windowctl"] = wc         # before ui.platform_win imports it

import ui.dialogs  # noqa: E402
import ui.mainwin  # noqa: E402
import ui.platform_win as platform_win  # noqa: E402
import ui.shell as shell  # noqa: E402
import ui.update  # noqa: E402
import ui.video  # noqa: E402

MODULES = (shell, platform_win, ui.video, ui.mainwin, ui.dialogs, ui.update)


def patch(name, value):
    for module in MODULES:
        if hasattr(module, name):
            setattr(module, name, value)


def make():
    """The shared shell with the Windows adapter over the fakes, with a
    film loaded the way Open film... does, playing in its window, and the
    stream's browser minimized."""
    def toplevel(*a, **kw):
        w = Win(*a, **kw)
        wc.windows[w.hwnd] = w
        return w
    patch("tk", FakeTk(Toplevel=toplevel, Frame=mac.Window, Menu=Widget,
                       Label=Widget, Canvas=Widget, Button=Widget, Entry=Widget,
                       Text=Widget, StringVar=mac.StringVar, BooleanVar=Var,
                       IntVar=Var, DoubleVar=Var, TclError=Exception))
    patch("ttk", Widgets())
    patch("widgets", Widgets())
    patch("filedialog", Dialogs())
    patch("messagebox", Dialogs())
    patch("EmbeddedPlayer", Player)
    patch("controller", Quiet(SyncController=Ctl))
    patch("depcheck", Quiet(present_window=lambda w: None))
    patch("audio_capture", Quiet(list_speakers=lambda: [], list_microphones=lambda: [],
                                 default_speaker_name=lambda: ""))
    patch("matcher", Quiet(probe=lambda p: (6750.0, 0.0)))
    log = Log(log_report=lambda *a, **kw: "the log")
    patch("diagnostics", log)
    app = shell.create_app(mac.Root(), platform=platform_win)
    app.log = log
    app._choose_file()
    app.embedded.playing = True
    wc.calls.clear()
    wc.vlc = wc.fail = wc.fail_minimize = None
    wc.found_stream = BROWSER
    wc.find_calls.clear()
    wc.minimized.clear()
    wc.minimized.add(BROWSER)
    wc.above = []
    wc.visible = True
    wc.child_rects.clear()
    wc.client_rects.clear()
    log.lines.clear()
    return app, app.video_win


def pause(app):
    app._toggle_pause()
    assert app._swapped


def play(app):
    app._toggle_pause()
    assert not app._swapped


def test_snapped_film_comes_back_snapped():
    app, film = make()
    film.move(BEFORE_SNAP)
    film.snap()
    # the fake shows the bug: deiconify alone loses the snap
    film.withdraw()
    film.deiconify()
    assert film.rect == BEFORE_SNAP, film.rect
    film.snap()
    for _round in range(3):
        pause(app)
        assert film.tkstate == "withdrawn"
        assert wc.names() == ["placement", "restore"], wc.calls
        assert wc.calls[-1] == ("restore", BROWSER)
        wc.calls.clear()
        play(app)
        assert wc.calls[0] == ("minimize", BROWSER), wc.calls
        assert ("put_placement", SNAPPED) in wc.calls, wc.calls
        assert film.tkstate == "normal" and film.rect == SNAPPED, \
            (film.tkstate, film.rect)
        wc.calls.clear()
    print("a snapped film comes back at its snapped rectangle, three rounds running")


def test_maximized_film_comes_back_maximized():
    for keeps in (False, True):
        app, film = make()
        film.tk_keeps_zoom = keeps
        film.move((300, 200, 974, 578))
        film.maximize()
        pause(app)
        play(app)
        assert film.tkstate == "zoomed" and film.rect == MAXIMIZED, \
            (keeps, film.tkstate, film.rect)
        assert film.normal == (300, 200, 974, 578), film.normal
    print("a maximized film comes back maximized, restoring to where it did")


def test_fullscreen_film_round_trip():
    app, film = make()
    film.move(BEFORE_SNAP)
    film.snap()
    app._set_fullscreen(True)
    assert film.rect == DELL and app.fullscreen
    wc.calls.clear()
    pause(app)
    # fullscreen left first, then the window's own placement read
    assert wc.names()[:2] == ["unfullscreen", "placement"], wc.calls
    assert wc.calls[1] == ("placement", SNAPPED), wc.calls
    assert not app.fullscreen and film.tkstate == "withdrawn"
    wc.calls.clear()
    play(app)
    # put back first, then fullscreen over it: leaving restores the snap
    assert wc.names() == ["minimize", "put_placement", "fullscreen"], wc.calls
    assert wc.calls[2] == ("fullscreen", SNAPPED), wc.calls
    assert app.fullscreen and film.rect == DELL
    app._set_fullscreen(False)
    assert film.rect == SNAPPED, film.rect
    print("a fullscreen film leaves fullscreen before its placement is read, "
          "and goes fullscreen again over its own window")


def test_snapped_film_up_keeps_its_snap():
    app, film = make()
    film.move(BEFORE_SNAP)
    film.snap()
    app._toggle_fullscreen()            # F, or a double-click
    assert app.fullscreen and wc.calls == [("fullscreen", SNAPPED)], wc.calls
    app._leave_fullscreen_key()         # Esc
    assert film.rect == SNAPPED and film.snapped, film.rect
    focused = film.focused
    app._show_video_window()            # Open film... with it up
    assert film.rect == SNAPPED and film.snapped, film.rect
    assert film.focused == focused + 1, "the film was not given the keyboard"
    print("a snapped film that is up keeps its snap through fullscreen and "
          "being shown again")


def test_windowed_film_is_not_touched_on_the_way_out():
    app, film = make()
    film.move((400, 300, 974, 578))
    shows = film.shows
    pause(app)
    assert film.shows == shows, "the fullscreen step showed the film"
    assert "unfullscreen" not in wc.names(), wc.calls
    assert wc.calls[0] == ("placement", (400, 300, 974, 578)), wc.calls
    play(app)
    assert film.rect == (400, 300, 974, 578), film.rect
    print("a film that is not fullscreen: the fullscreen step neither shows "
          "nor moves it")


def test_closed_or_minimized_film_stays_so():
    for fullscreen in (False, True):
        app, film = make()
        if fullscreen:
            app._set_fullscreen(True)
        film.withdraw()                 # the close button, or Alt+F4
        wc.calls.clear()
        pause(app)
        play(app)
        assert film.tkstate == "withdrawn", (fullscreen, film.tkstate)
        assert "placement" not in wc.names() and "put_placement" not in wc.names()
        assert not app.fullscreen, "a closed film was given fullscreen back"
        assert ("restore", BROWSER) in wc.calls and ("minimize", BROWSER) in wc.calls

    app, film = make()
    film.iconify()
    pause(app)
    assert film.tkstate == "iconic"
    play(app)
    assert film.tkstate == "iconic" and film.shows == 1, (film.tkstate, film.shows)
    print("a closed or minimized film stays closed or minimized through the "
          "pause and after it")


def test_film_brought_back_by_hand_is_left_there():
    app, film = make()
    film.move(BEFORE_SNAP)
    film.snap()
    pause(app)
    app._show_video_window()           # the main window's "Show film window"
    film.move((10, 10, 974, 578))      # ...and moved by hand
    wc.calls.clear()
    play(app)
    assert "put_placement" not in wc.names(), wc.calls
    assert film.rect == (10, 10, 974, 578), film.rect
    print("a film shown again during the pause is left where it was put")


def test_swap_leaves_a_trace_in_the_log():
    # On the PC, the browser was minimized during a pause and the log said
    # nothing of the swap. Each step is a line now, and a few of them a pause
    app, film = make()
    film.move(BEFORE_SNAP)
    film.snap()
    app._set_fullscreen(True)
    pause(app)                          # Space
    assert app.log.swaps() == [
        "swap: pause (Space or a play button)",
        "swap: fullscreen left",
        f"swap: film window hidden, was up at {SNAPPED}",
        "swap: stream window 0xb0 'xQc - Twitch - Brave' restored"]
    app.q.put(("swap", False, "auto mode: the stream resumed"))
    app._poll_queue()
    assert not app._swapped
    app.embedded.playing = True         # auto mode's seek played it
    assert app.log.swaps() == [
        "swap: resume (auto mode: the stream resumed)",
        "swap: stream window 0xb0 'xQc - Twitch - Brave' minimized",
        f"swap: film window shown again at {SNAPPED}",
        "swap: fullscreen given back"]
    # the resume every applied sync sends, with nothing up: nothing to say
    app.q.put(("swap", False, "a sync moved the film"))
    app._poll_queue()
    assert app.log.swaps() == []

    # maximized, then closed, then shown again by hand during the pause
    app._set_fullscreen(False)
    film.maximize()
    pause(app)
    assert f"swap: film window hidden, was maximized at {MAXIMIZED}" \
        in app.log.swaps()
    play(app)
    app.log.swaps()
    film.withdraw()                     # the close button
    pause(app)
    play(app)
    assert app.log.swaps() == [
        "swap: pause (Space or a play button)",
        "swap: film window left as it is (closed)",
        "swap: stream window 0xb0 'xQc - Twitch - Brave' restored",
        "swap: resume (Space or a play button)",
        "swap: stream window 0xb0 'xQc - Twitch - Brave' minimized",
        "swap: film window left as it is (closed)"]
    film.deiconify()
    pause(app)
    app._show_video_window()
    play(app)
    assert "swap: film window left as it is (up)" in app.log.swaps()

    # the VLC app: its window is minimized and restored, not the film's
    app, film = make()
    app.ctl.external = types.SimpleNamespace(proc=types.SimpleNamespace(pid=4242))
    app.ctl.player = app.ctl.external
    wc.vlc = VLC
    app._stream_swap(True)
    app._stream_swap(False)
    assert app.log.swaps() == [
        "swap: pause",
        "swap: VLC window 0xc0 'film.mkv - VLC media player' minimized",
        "swap: stream window 0xb0 'xQc - Twitch - Brave' restored",
        "swap: resume",
        "swap: stream window 0xb0 'xQc - Twitch - Brave' minimized",
        "swap: VLC window 0xc0 'film.mkv - VLC media player' restored"]

    # a failure is logged too, with where it came from
    app, film = make()
    wc.fail = OSError("access denied")
    app._toggle_pause()
    lines = app.log.swaps()
    assert lines[0] == "swap: pause (Space or a play button)", lines
    assert lines[-1].startswith("swap failed:\n") and "access denied" in lines[-1], lines
    assert "Window swap failed: access denied" in app.status_lbl.opts.get("text", "")
    print("swap: each pause and resume leaves a few lines in the log, and only they do")


def test_browser_goes_back_as_it_was():
    CHAT = 0xD0
    # up before the pause: on the other monitor, or behind the film
    app, film = make()
    film.move((400, 300, 974, 578))
    wc.minimized.clear()
    wc.above = [film.hwnd, CHAT]
    for _round in range(3):
        pause(app)
        assert wc.calls[-1] == ("restore", BROWSER), wc.calls
        wc.calls.clear()
        app.log.swaps()
        play(app)
        # the film first, then the browser behind what it was behind
        assert wc.names() == ["put_placement", "put_behind"], wc.calls
        assert wc.calls[-1] == ("put_behind", BROWSER, (film.hwnd, CHAT)), wc.calls
        assert app.log.swaps()[-1] == (
            "swap: stream window 0xb0 'xQc - Twitch - Brave' left up, as before the pause; "
            "the keyboard is with no window")
        wc.calls.clear()

    wc.foreground = lambda: BROWSER         # refused it: the log is how one would know
    try:
        pause(app)
        play(app)
        assert app.log.swaps()[-1].endswith(
            "; the keyboard is with 0xb0 'xQc - Twitch - Brave'")
    finally:
        del wc.foreground
    wc.calls.clear()

    # minimized by hand since: the next pause finds it so, and puts it back so
    wc.minimized.add(BROWSER)
    pause(app)
    wc.calls.clear()
    play(app)
    assert wc.names() == ["minimize", "put_placement"], wc.calls

    # a pause while picture timing has it up: it was minimized before that
    app, film = make()
    app._stream_for_measure()
    assert BROWSER not in wc.minimized and app._measure_hwnd == BROWSER
    pause(app)
    app._measure_done()                 # ends during the pause: the swap has the window
    assert BROWSER not in wc.minimized
    play(app)
    assert BROWSER in wc.minimized, wc.calls

    # the VLC app: its window back first here too
    app, film = make()
    app.ctl.external = types.SimpleNamespace(proc=types.SimpleNamespace(pid=4242))
    app.ctl.player = app.ctl.external
    wc.vlc = VLC
    wc.minimized.clear()
    wc.above = [VLC]
    app._stream_swap(True)
    wc.calls.clear()
    app._stream_swap(False)
    assert wc.calls == [("restore", VLC), ("put_behind", BROWSER, (VLC,))], wc.calls
    print("swap: a browser that was up stays up, behind what it was behind; one that was "
          "minimized is minimized again")


def test_main_window_keeps_clear_of_the_taskbar():
    class Root(mac.Root):
        """A root that remembers its minimum size and where it was put."""
        small = at = None

        def wm_maxsize(self):
            return 4804, 1133           # Tk's: every monitor's width, taskbar and all

        def minsize(self, w, h):
            self.small = w, h

        def frame(self):
            return "0x77"

        def geometry(self, at):
            self.at = at

    from ui import theme
    real, mac.Root = mac.Root, Root
    scale = theme.SCALE, theme.FAMILY
    ui_scale = platform_win.Adapter._ui_scale
    platform_win.Adapter._ui_scale = lambda self: 1.5
    try:
        for room, want in ((None, (840, 996)), ((1900, 952), (840, 952)),
                           ((1900, 1300), (840, 996))):
            wc.room = room
            app, _film = make()
            assert app.root.small == want, (room, app.root.small)
        app._present_root()
        assert app.root.at is None, "a window clear of the taskbar was moved"
        wc.move_to = (52, 0)
        app._present_root()
        assert app.root.at == "+52+0", app.root.at
    finally:
        wc.room = wc.move_to = None
        mac.Root = real
        platform_win.Adapter._ui_scale = ui_scale
        theme.init(*scale)
    print("main window: its minimum fits the work area, and it is moved clear of the taskbar")


def test_swap_disabled_while_paused_still_unwinds():
    app, film = make()
    app._set_fullscreen(True)
    pause(app)
    assert film.tkstate == "withdrawn" and not app.fullscreen
    # User disables swap in Settings while paused
    app.swap_var.set(False)
    play(app)
    assert not app._swapped
    assert film.tkstate == "normal" and app.fullscreen
    assert ("minimize", BROWSER) in wc.calls
    # Next pause with swap off does nothing
    wc.calls.clear()
    app._toggle_pause()
    assert not app._swapped and wc.calls == []
    # Re-enabling works cleanly on next pause
    app.embedded.playing = True
    app.swap_var.set(True)
    pause(app)
    assert app._swapped
    print("swap: disabling swap while paused still unwinds cleanly on resume")


def test_stream_hwnd_separation():
    OTHER = 0xB1
    TITLES[OTHER] = "Stream 2 - Twitch - Firefox"
    try:
        # Automatic mode never pins self.stream_hwnd across swaps...
        app, film = make()
        assert app.stream_window == "" and app.stream_hwnd is None
        pause(app)
        assert app.stream_hwnd is None, "Automatic swap pinned stream_hwnd"
        assert app._swapped_hwnd == BROWSER
        play(app)
        assert app._swapped_hwnd is None
        # ...but the window it found is the next pause's too, while it is open: minimized
        # after a pause it is last in the windows' order, and a second window that looks
        # like the stream (a chat pop-out) would be what the search finds next
        wc.found_stream = OTHER
        wc.minimized.add(OTHER)
        wc.find_calls.clear()
        pause(app)
        assert wc.find_calls[-1] == (BROWSER, ""), wc.find_calls
        assert app._swapped_hwnd == BROWSER and app.stream_hwnd is None
        play(app)
        # a pick in Settings - Automatic too - lets go of it
        app.stream_var.set("")
        app._on_stream_pick()
        wc.find_calls.clear()
        pause(app)
        assert wc.find_calls[-1] == (None, ""), wc.find_calls
        assert app._swapped_hwnd == OTHER and app.stream_hwnd is None
        # Changing Settings pick mid-pause still minimizes OTHER on resume
        app._win_map = {"Picked": BROWSER}
        app.stream_var.set("Picked")
        app._on_stream_pick()
        assert app.stream_hwnd == BROWSER
        wc.calls.clear()
        play(app)
        assert ("minimize", OTHER) in wc.calls, wc.calls
        assert ("minimize", BROWSER) not in wc.calls, wc.calls

        # Measure mode keeps _measure_hwnd separate from stream_hwnd
        app, film = make()
        wc.found_stream = OTHER
        wc.minimized.add(OTHER)
        rect_fn, _key, err = app._stream_for_measure()
        assert err == "" and rect_fn is not None
        assert app.stream_hwnd is None and app._measure_hwnd == OTHER
        assert app._found_hwnd == OTHER, "the window timed was not kept for the next pause"
        app._win_map = {"Picked": BROWSER}
        app.stream_var.set("Picked")
        app._on_stream_pick()
        wc.calls.clear()
        app._measure_done()
        assert ("minimize", OTHER) in wc.calls and ("minimize", BROWSER) not in wc.calls
    finally:
        TITLES.pop(OTHER, None)
    print("swap & measure: stream_hwnd stays strictly for user-pinned picks; the window "
          "found is kept between pauses until a pick")


def test_swap_failure_rollback_and_resume_resilience():
    # restore() raises on pause -> film window rolled back (not stranded withdrawn)
    app, film = make()
    app._set_fullscreen(True)
    wc.fail = OSError("access denied")
    app._toggle_pause()
    assert not app._swapped
    assert film.tkstate == "normal" and app.fullscreen, (film.tkstate, app.fullscreen)

    # minimize() raises on resume -> film window still restored and _swapped cleared
    app, film = make()
    pause(app)
    assert film.tkstate == "withdrawn"
    wc.fail_minimize = OSError("cannot minimize")
    app._toggle_pause()
    assert not app._swapped and film.tkstate == "normal", (app._swapped, film.tkstate)
    print("swap: restore failure rolls back film hide; minimize failure still restores film")


def test_picture_rect_guards():
    app, film = make()
    _grab, film_rect = app._picture_tools()
    frame_id = app.video_frame.winfo_id()
    wc.client_rects[frame_id] = (10, 20, 640, 360)
    assert film_rect() == (10, 20, 640, 360)
    # Minimized root top-level window -> None (even when is_visible is True)
    wc.minimized.add(film.hwnd)
    assert film_rect() is None
    wc.minimized.discard(film.hwnd)
    # Zero-area client rect -> None (prevents ZeroDivisionError in picture_timing)
    wc.client_rects[frame_id] = (10, 20, 0, 0)
    assert film_rect() is None
    # stream_rect zero-area guard
    wc.client_rects[BROWSER] = (0, 0, 0, 100)
    stream_rect, _key, err = app._stream_for_measure()
    assert err == "" and stream_rect() is None
    wc.client_rects[BROWSER] = (0, 0, 800, 600)
    assert stream_rect() == (0, 0, 800, 600)
    print("picture timing: minimized root and zero-area rects return None")


def test_hide_video_window_leaves_fullscreen():
    app, film = make()
    app._set_fullscreen(True)
    wc.calls.clear()
    app._hide_video_window()
    assert not app.fullscreen
    assert "unfullscreen" in wc.names(), wc.calls
    assert film.tkstate == "withdrawn"
    print("video window: hiding while fullscreen leaves fullscreen before withdrawing")


def main():
    test_snapped_film_comes_back_snapped()
    test_maximized_film_comes_back_maximized()
    test_fullscreen_film_round_trip()
    test_snapped_film_up_keeps_its_snap()
    test_windowed_film_is_not_touched_on_the_way_out()
    test_closed_or_minimized_film_stays_so()
    test_film_brought_back_by_hand_is_left_there()
    test_swap_leaves_a_trace_in_the_log()
    test_browser_goes_back_as_it_was()
    test_main_window_keeps_clear_of_the_taskbar()
    test_swap_disabled_while_paused_still_unwinds()
    test_stream_hwnd_separation()
    test_swap_failure_rollback_and_resume_resilience()
    test_picture_rect_guards()
    test_hide_video_window_leaves_fullscreen()
    print("WINDOWS SWAP TEST PASSED")


if __name__ == "__main__":
    main()
