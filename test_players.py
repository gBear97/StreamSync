"""The closed-loop player, against a simulated libvlc.

The simulation reproduces what was measured on real libvlc 3 (1080p,
ground truth read off the displayed frames):
- get_time() changes only every 250-500 ms, exact at the change, then
  stale; the change event is occasionally delivered 50-150 ms late;
- set_time() echoes its target at once, then playback stalls for a while
  before it restarts - an amount that varies per seek - unless paused;
- set_rate() cuts the rate to a whole number of 1000ths of its inverse,
  and its own clock is on the new line at once - but the picture follows
  0.95 s later, all in one jump of the change times that;
- a drive that stops answering freezes playback, which then goes on from
  there, behind.

On real libvlc the same code measured: sync error 0.5 ms sd, 1.2 worst (62
syncs); nudges within 2 ms, none with a step in the picture over 15 ms.
This test holds the logic to that without needing VLC installed.

It also pins what loading a film sends each player - external VLC's HTTP
commands and command line, the embedded player's drawable and input
flags - with fakes that record the calls, and the embedded player's frame
rate and its exact step while paused (the fullscreen bar's +-1 frame).
And external VLC's time, length and play state come from its poller,
not from HTTP on the reading (Tk) thread, even while VLC hangs.

Last, a film that has never played, as a watch party meets it: paused at
a host's position (libvlc 3 ignores a seek until a film has played), and
at its start for a host - over a fake of libvlc 3's first play, and on
real libvlc where VLC is installed (Windows CI, a Mac with VLC.app).
"""

import ctypes
import http.server
import json
import os
import pathlib
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types

import diagnostics
import players

logged = []                # what the player wrote to the log: main() catches it

REAL_VLC = players.vlc     # the tests below put a fake in its place


PICTURE_LATE = 0.95        # the picture shows a rate change this much later


class FakeMP:
    """libvlc's media player as measured, on the real clock. rate_late:
    its clock takes a rate change so late too, for a build or a file that
    does (none measured does)."""

    def __init__(self, stall=0.3, seed=1, rate_late=0.0):
        self.rng = random.Random(seed)
        self.stall = stall
        self.rate_late = rate_late
        self.lock = threading.Lock()
        # piecewise-linear truth: list of (perf, pos, rate) from that time on
        self.segments = [(time.perf_counter(), 0.0, 0.0)]
        self.playing = False
        self.callbacks = []
        self.last_report = 0
        self.rates = []            # (apply_at, rate)
        self.asked, self.seeks = [], []        # set_rate's and set_time's (s)
        self.alive = True
        threading.Thread(target=self._ticker, daemon=True).start()

    # the truth ----------------------------------------------------------
    def _segment(self, at):
        """The one that holds at `at`, with the lock held."""
        self._apply_rates(time.perf_counter())
        return max((s for s in self.segments if s[0] <= at),
                   key=lambda s: s[0], default=self.segments[0])

    def truth(self, at=None):
        """Where playback is: the line its picture is on, or will be once
        the last rate change shows."""
        at = time.perf_counter() if at is None else at
        with self.lock:
            t0, p0, r = self._segment(at)
        return p0 + r * (at - t0)

    def shown(self, at):
        """The film time of the picture on screen, through rate changes: a
        frame is given its time PICTURE_LATE ahead, by the rate of then."""
        with self.lock:
            t0, p0, r = self._segment(at - PICTURE_LATE)
        return p0 + r * (at - t0)

    def _apply_rates(self, at):
        for when, r in sorted(self.rates):
            if when <= at:
                self.rates.remove((when, r))
                self.rate_now = r
                t0, p0, r0 = max((s for s in self.segments if s[0] <= when),
                                 key=lambda s: s[0], default=self.segments[0])
                # (a seek's or a stall's playing on, still to come, is at the new rate)
                later = [(t, p, r if q else 0.0) for t, p, q in self.segments if t > when]
                self.segments = [s for s in self.segments if s[0] <= when]
                self.segments.append((when, p0 + r0 * (when - t0), r if r0 else 0.0))
                self.segments += later

    def _set_segment(self, at, pos, rate):
        with self.lock:
            self.segments = [s for s in self.segments if s[0] < at]
            self.segments.append((at, pos, rate))

    # events -------------------------------------------------------------
    def _ticker(self):
        while self.alive:
            time.sleep(self.rng.choice((0.25, 0.25, 0.25, 0.5)))
            if not self.playing or self._frozen():
                continue            # libvlc reports nothing mid-seek
            # Delivered `late` after the change it reports. Simulated by
            # reporting the value from `late` ago rather than by sleeping,
            # so the lateness is exactly this and not also however far a
            # CI runner's sleep overshoots (5-12 ms on macOS runners).
            late = self.rng.uniform(0, 0.004)
            if self.rng.random() < 0.08:
                late = self.rng.uniform(0.05, 0.15)
            value = int(self.truth(time.perf_counter() - late) * 1000)
            if value <= 0:
                continue
            self.last_report = value
            self._emit(value)

    def _frozen(self, at=None):
        at = time.perf_counter() if at is None else at
        with self.lock:
            seg = max((x for x in self.segments if x[0] <= at),
                      key=lambda x: x[0], default=self.segments[0])
        return seg[2] == 0.0

    def _emit(self, ms):
        ev = types.SimpleNamespace(u=types.SimpleNamespace(new_time=ms))
        for cb in list(self.callbacks):
            cb(ev)

    def event_manager(self):
        mp = self

        class EM:
            def event_attach(self, _type, cb):
                mp.callbacks.append(cb)
        return EM()

    # the libvlc surface the player uses ----------------------------------
    def play(self):
        if self.playing:
            return                  # nothing at all, a seek's stall included
        now = time.perf_counter()
        self._set_segment(now, self.truth(now), self._rate())
        self.playing = True

    def _rate(self):
        return getattr(self, "rate_now", 1.0)

    def is_playing(self):
        return self.playing

    def get_time(self):
        return self.last_report if self.playing else int(self.truth() * 1000)

    def set_time(self, ms):
        now = time.perf_counter()
        stall = self.stall * self.rng.uniform(0.8, 1.2)
        self._emit(ms)                               # the echo
        self.last_report = ms
        with self.lock:
            self.segments = [s for s in self.segments if s[0] < now]
            self.segments.append((now, ms / 1000.0, 0.0))          # frozen...
            if self.playing:                 # ...and a paused film stays so
                self.segments.append((now + stall, ms / 1000.0, self._rate()))
            self.seeks.append(ms / 1000.0)

    def set_rate(self, r):
        self.asked.append(r)
        real = 1000.0 / int(1000.0 / ctypes.c_float(r).value)
        with self.lock:
            self.rates.append((time.perf_counter() + self.rate_late, real))

    def hang(self, seconds):
        """The drive does not answer for so long that playback runs dry:
        `seconds` frozen, then on from there."""
        now = time.perf_counter()
        pos = self.truth(now)
        with self.lock:
            self.segments = [s for s in self.segments if s[0] < now]
            self.segments += [(now, pos, 0.0), (now + seconds, pos, self._rate())]

    def set_pause(self, flag):
        now = time.perf_counter()
        self._set_segment(now, self.truth(now), 0.0 if flag else self._rate())
        self.playing = not flag

    def pause(self):
        self.set_pause(self.playing)            # libvlc's pause() toggles

    def get_state(self):
        return "playing" if self.playing else "paused"

    def stop(self):
        self.alive = False

    def set_media(self, m):
        pass

    def audio_set_mute(self, m):
        pass


FAKE_VLC = types.SimpleNamespace(
    EventType=types.SimpleNamespace(MediaPlayerTimeChanged=1),
    State=types.SimpleNamespace(Ended="ended", Stopped="stopped",
                                NothingSpecial="none", Error="error",
                                Opening="opening", Buffering="buffering",
                                Playing="playing", Paused="paused"))


def make(stall=0.3, seed=1, rate_late=0.0):
    players.vlc = FAKE_VLC
    mp = FakeMP(stall=stall, seed=seed, rate_late=rate_late)
    p = players.EmbeddedPlayer._around(None, mp)
    p.has_media = True
    mp.play()
    time.sleep(1.2)
    return p, mp


def wait_done(p, timeout=30):
    end = time.monotonic() + timeout
    time.sleep(0.2)
    while p._working and time.monotonic() < end:
        time.sleep(0.05)
    assert not p._working, "correction never finished"


class FakeHTTP:
    """External VLC's HTTP interface: up or not, recording each command
    with the duration the player held at the moment it was sent."""

    def __init__(self, player, up=True):
        self.player = player
        self.up = up
        self.sent = []
        self.refuse = set()        # commands that fail on the wire
        player._request = self.request

    def request(self, params=None, timeout=2.0):
        if not self.up:
            raise OSError("connection refused")
        if params:
            self.sent.append((dict(params), self.player.duration))
            if params["command"] in self.refuse:
                raise OSError("connection reset")
        return {"state": "playing", "position": 0.5, "length": 100}

    def commands(self, name):
        return [(params, dur) for params, dur in self.sent
                if params["command"] == name]


FILM_LENGTHS = {"First Film.mkv": 5400.0, "Second Film.mkv": 7200.0,
                "Third Film.mkv": 6000.0}


def external_load():
    """External VLC loads: the second film really reaches VLC, the
    spawn suits the platform, Tk's forward-slash paths arrive native,
    and the length the clock scales by changes only once VLC has
    accepted the film."""
    def probe(path):
        return FILM_LENGTHS[pathlib.Path(path).name], 0.0

    saved = sys.modules.get("matcher"), players.subprocess, players.sys
    sys.modules["matcher"] = types.SimpleNamespace(probe=probe)  # no ffmpeg
    made = []
    try:
        # a film is playing in a running VLC; the picker hands us another
        p = players.ExternalPlayer(exe="vlc")
        made.append(p)
        http = FakeHTTP(p)
        p.duration, p.has_media = FILM_LENGTHS["First Film.mkv"], True
        picked = "C:/Films/Second Film.mkv"      # as Tk's file dialog has it
        native = str(pathlib.Path(picked))
        p.load(picked)
        plays = http.commands("in_play")
        assert len(plays) == 1, http.sent
        params, dur_then = plays[0]
        # VLC's in_play reads `input`; `val` is ignored without an error
        assert params == {"command": "in_play", "input": native}, params
        if os.name == "nt":
            assert "/" not in params["input"], params
        # still the first film's length while VLC was still playing it
        assert dur_then == FILM_LENGTHS["First Film.mkv"], dur_then
        assert p.duration == FILM_LENGTHS["Second Film.mkv"], p.duration
        print(f"external VLC, running: in_play sent {params['input']!r} as "
              f"input=, length {dur_then:.0f} s -> {p.duration:.0f} s "
              f"only after it")

        # VLC never takes the third film: the second is still playing,
        # and so is its length
        http.refuse.add("in_play")
        try:
            p.load("C:/Films/Third Film.mkv")
        except OSError:
            pass
        else:
            raise AssertionError("a failed in_play was not reported")
        assert p.duration == FILM_LENGTHS["Second Film.mkv"], p.duration
        print("external VLC, in_play fails: the playing film keeps its length")

        # no VLC running: spawn one with the film on its command line
        for platform in ("win32", "darwin", "linux"):
            p = players.ExternalPlayer(exe="vlc")
            made.append(p)
            http = FakeHTTP(p, up=False)
            spawned = []

            def popen(argv, http=http, spawned=spawned):
                spawned.append((list(argv), http.player.duration))
                http.up = True
                return types.SimpleNamespace()

            players.subprocess = types.SimpleNamespace(Popen=popen)
            players.sys = types.SimpleNamespace(platform=platform)
            p.load(picked)
            assert len(spawned) == 1, spawned
            argv, dur_then = spawned[0]
            # Cocoa VLC exits on an option it does not know
            assert ("--no-one-instance" in argv) == (platform != "darwin"), \
                (platform, argv)
            assert argv[-1] == native, argv
            assert dur_then is None, dur_then
            assert p.duration == FILM_LENGTHS["Second Film.mkv"], p.duration
            print(f"external VLC, spawned on {platform}: "
                  f"--no-one-instance {'--no-one-instance' in argv}, "
                  f"film {argv[-1]!r}")
    finally:
        real_matcher, players.subprocess, players.sys = saved
        if real_matcher is None:
            sys.modules.pop("matcher", None)
        else:
            sys.modules["matcher"] = real_matcher
        for p in made:
            p.stop()


class HangingHTTP:
    """External VLC's HTTP interface, which can hang: while `hung` is set
    a request takes its whole timeout and fails, as one to a stuck VLC
    does. Playing moves the position at 1x over a 100 s film. Records the
    thread each request came from, and counts the ones answered to
    another thread (the poller)."""

    def __init__(self, player):
        self.hung = threading.Event()
        self.state = "paused"
        self.pos, self.since = 25.0, time.perf_counter()
        self.callers = []
        self.polled = 0
        player._request = self.request

    def play(self):
        self.pos, self.since, self.state = self.where(), time.perf_counter(), "playing"

    def where(self):
        run = time.perf_counter() - self.since if self.state == "playing" else 0.0
        return self.pos + run

    def request(self, params=None, timeout=2.0):
        self.callers.append(threading.current_thread())
        if self.hung.is_set():
            time.sleep(timeout)
            raise TimeoutError("timed out")
        t = self.where()
        if threading.current_thread() is not threading.main_thread():
            self.polled += 1
        return {"state": self.state, "position": t / 100.0, "length": 100,
                "time": int(t)}

    def asked_from_here(self, since):
        return sum(c is threading.current_thread() for c in self.callers[since:])


def external_cached_status():
    """The window reads time(), length() and is_playing() on the Tk
    thread every 700 ms. Once a film is loaded they answer from what the
    poller last heard, without a request of their own, so a hung VLC
    cannot freeze the window. And a VLC that stops answering is no longer
    reported as playing on: not after EXT_STATUS_STALE."""
    def no_probe(path):
        raise OSError("no ffprobe")      # length comes from VLC's status

    saved = sys.modules.get("matcher"), players.EXT_STATUS_STALE
    sys.modules["matcher"] = types.SimpleNamespace(probe=no_probe)
    players.EXT_STATUS_STALE = 0.4
    p = players.ExternalPlayer(exe="vlc")
    http = HangingHTTP(p)
    try:
        p.load("C:/Films/First Film.mkv")
        assert p.duration is None, p.duration
        deadline = time.perf_counter() + 5
        while http.polled < 2 and time.perf_counter() < deadline:
            time.sleep(0.02)

        def reads():
            mark, start = len(http.callers), time.perf_counter()
            got = p.time(), p.length(), p.is_playing()
            took = time.perf_counter() - start
            asked = http.asked_from_here(mark)
            assert asked == 0, f"{asked} HTTP request(s) from the reading thread"
            assert took < 0.25, f"reads took {took:.2f} s"
            return got

        t, n, playing = reads()
        assert (t, n, playing) == (25.0, 100.0, False), (t, n, playing)
        http.hung.set()
        t, n, playing = reads()
        assert (t, n, playing) == (25.0, 100.0, False), (t, n, playing)
        print("external VLC, paused: time, length and play state read with "
              "no request of their own, and still while VLC hangs")

        http.hung.clear()
        http.play()
        deadline = time.perf_counter() + 5
        while p.clock() is None and time.perf_counter() < deadline:
            time.sleep(0.02)
        t, n, playing = reads()
        assert playing and n == 100.0, (t, n, playing)
        assert abs(t - http.where()) < 0.2, (t, http.where())
        http.hung.set()
        hung_at = time.perf_counter()
        t, n, playing = reads()
        assert playing and n == 100.0, (t, n, playing)
        time.sleep(1.2)                  # past the stale limit, two polls failed
        t, n, playing = reads()
        assert (t, n, playing) == (None, None, False), (t, n, playing)
        assert p.clock() is None
        print(f"external VLC, playing then hung: still playing at once, "
              f"nothing claimed {time.perf_counter() - hung_at:.1f} s later "
              f"(stale after {players.EXT_STATUS_STALE} s)")
    finally:
        http.hung.clear()
        p.stop()
        real_matcher, players.EXT_STATUS_STALE = saved
        if real_matcher is None:
            sys.modules.pop("matcher", None)
        else:
            sys.modules["matcher"] = real_matcher


class AnchorMP:
    """The libvlc media player calls a load, a fullscreen and the input
    flags make, in order."""

    def __init__(self):
        self.calls = []

    def event_manager(self):
        return types.SimpleNamespace(event_attach=lambda _type, cb: None)

    def set_media(self, m):
        self.calls.append(("set_media", m))

    def set_hwnd(self, h):
        self.calls.append(("set_hwnd", h))

    def set_nsobject(self, v):
        self.calls.append(("set_nsobject", v))

    def set_fullscreen(self, flag):
        self.calls.append(("set_fullscreen", flag))

    def video_set_mouse_input(self, flag):
        self.calls.append(("mouse_input", flag))

    def video_set_key_input(self, flag):
        self.calls.append(("key_input", flag))


class AnchorInstance:
    def __init__(self, mp):
        self.mp = mp

    def media_player_new(self):
        return self.mp

    def media_new(self, path):
        return ("media", path)


def slow_start():
    """A first play whose file open is held up - macOS asking whether
    StreamSync may open the film's folder held one for 58 s, a drive can
    spin up, a share can be slow - is waited out and reported, where a
    fixed 6 s once failed the sync and the film then started anyway from
    0:00. A film that will not play still ends the wait at once, and an
    ended film is stopped before it plays again (libvlc 3 ignores play()
    on an ended player)."""
    S = FAKE_VLC.State

    class SlowMP:
        def __init__(self, opens_after=None, fails=False, state=S.NothingSpecial):
            self.opens_after, self.fails = opens_after, fails
            self.state, self.began, self.calls = state, None, []

        def play(self):
            self.calls.append("play")
            if self.state == S.Ended:
                return                   # what libvlc 3 does: nothing
            self.state, self.began = S.Opening, time.perf_counter()

        def stop(self):
            self.calls.append("stop")
            self.state, self.began = S.Stopped, None

        def _tick(self):
            if self.state == S.Opening:
                waited = time.perf_counter() - self.began
                if self.fails and waited > 0.05:
                    self.state = S.Ended      # a gone film: Ended, not Error
                elif self.opens_after is not None and waited >= self.opens_after:
                    self.state = S.Playing

        def get_state(self):
            self._tick()
            return self.state

        def is_playing(self):
            self._tick()
            return self.state == S.Playing

        def get_time(self):
            return 0 if self.is_playing() else -1

        def event_manager(self):
            return types.SimpleNamespace(event_attach=lambda *a: None)

    def player(mp):
        p = players.EmbeddedPlayer._around(None, mp)
        p.has_media = True
        return p

    saved = players.vlc, players.SLOW_START
    players.vlc, players.SLOW_START = FAKE_VLC, 0.3
    try:
        # held up 1.2 s: waited out, reported once, past SLOW_START
        told = []
        began = time.perf_counter()
        player(SlowMP(opens_after=1.2)).ensure_playing(
            timeout=5.0, waiting=lambda: told.append(time.perf_counter() - began))
        took = time.perf_counter() - began
        assert 1.2 <= took < 1.6, took
        assert len(told) == 1 and 0.3 <= told[0] < 0.6, told

        # never opens: gives up at the timeout, saying where to look
        began = time.perf_counter()
        try:
            player(SlowMP()).ensure_playing(timeout=0.8)
            raise AssertionError("a film that never opened was waited on forever")
        except players.VLCError as e:
            assert 0.8 <= time.perf_counter() - began < 1.2
            assert "still opening" in str(e) and "folder" in str(e), e

        # will not play (gone): fails at once, not after the timeout
        began = time.perf_counter()
        try:
            player(SlowMP(fails=True)).ensure_playing(timeout=30.0)
            raise AssertionError("a film that will not play was waited on")
        except players.VLCError as e:
            assert time.perf_counter() - began < 1.5, time.perf_counter() - began
            assert "could not play" in str(e), e

        # stopped while it waits (the Stop button): said so, not "gone"
        mp = SlowMP()
        p = player(mp)
        threading.Timer(0.3, mp.stop).start()
        try:
            p.ensure_playing(timeout=5.0)
            raise AssertionError("a start stopped midway kept waiting")
        except players.VLCError as e:
            assert "stopped before" in str(e), e

        # ended: stopped first, then played - and it plays
        mp = SlowMP(opens_after=0.0, state=S.Ended)
        player(mp).ensure_playing(timeout=2.0)
        assert mp.calls == ["stop", "play"], mp.calls
        mp = SlowMP(opens_after=0.0, state=S.Ended)
        player(mp).toggle_pause()
        assert mp.calls == ["stop", "play"], mp.calls

        # a sync hands its waiting() on to the start
        p = player(SlowMP(opens_after=0.0))
        seen = []
        p.ensure_playing = lambda waiting=None, epoch=None: seen.append(waiting)
        p.goto = lambda *a, **kw: None
        cb = lambda: None
        p.sync_seek(10.0, time.perf_counter(), 0.0, waiting=cb)
        assert seen == [cb], seen
    finally:
        players.vlc, players.SLOW_START = saved
    print("slow first start: waited out and reported; a dead film fails at "
          "once; an ended film restarts")


def embedded_anchor():
    """Every load hands libvlc our drawable again and turns its own
    fullscreen off - a guard only, as real libvlc keeps both across loads
    already. And once a drawable is set, set_fullscreen reports that it
    does nothing rather than pretend.

    The drawable also sets who gets the mouse and the keys. Windows: both
    off, so libvlc's vout is created disabled and clicks fall through to
    our frame. macOS: mouse on, keys off - the one setting both Mac probes
    agree on, where clicks, the wheel, Space and F all reach Tk."""
    saved = players.vlc, players._tk_nsview
    try:
        # Windows: the hwnd is given to the constructor
        mp = AnchorMP()
        players.vlc = types.SimpleNamespace(
            Instance=lambda *args: AnchorInstance(mp),
            EventType=FAKE_VLC.EventType, State=FAKE_VLC.State)
        p = players.EmbeddedPlayer(0x1234)
        assert mp.calls == [("set_hwnd", 0x1234), ("mouse_input", False),
                            ("key_input", False)], mp.calls
        for film in ("one.mkv", "two.mkv"):
            mp.calls.clear()
            p.load(film)
            assert mp.calls == [("set_media", ("media", film)),
                                ("set_hwnd", 0x1234),
                                ("set_fullscreen", False)], mp.calls
        mp.calls.clear()
        assert p.set_fullscreen(True) is False
        assert mp.calls == [], mp.calls
        print("embedded, Windows: mouse and key input off; every load "
              "re-anchors the hwnd, libvlc fullscreen off; set_fullscreen "
              "reports a no-op")

        # macOS: the NSView arrives later, through attach_tk
        mp = AnchorMP()
        p = players.EmbeddedPlayer._around(AnchorInstance(mp), mp)
        players._tk_nsview = lambda wid: 0xD0A
        assert p.attach_tk(42) is True
        assert mp.calls == [("set_nsobject", 0xD0A), ("mouse_input", True),
                            ("key_input", False)], mp.calls
        mp.calls.clear()
        assert p.attach_tk(42) is True and mp.calls == [], mp.calls   # once
        p.load("one.mkv")
        assert mp.calls == [("set_media", ("media", "one.mkv")),
                            ("set_nsobject", 0xD0A),
                            ("set_fullscreen", False)], mp.calls
        mp.calls.clear()
        assert p.set_fullscreen(True) is False
        assert mp.calls == [], mp.calls
        print("embedded, macOS: attach_tk turns mouse input on and key "
              "input off; every load re-anchors the NSView too")

        # no drawable: the window is libvlc's own, and so is fullscreen
        mp = AnchorMP()
        p = players.EmbeddedPlayer._around(AnchorInstance(mp), mp)
        p.load("one.mkv")
        assert mp.calls == [("set_media", ("media", "one.mkv"))], mp.calls
        assert p.set_fullscreen(True) is True
        assert mp.calls[-1] == ("set_fullscreen", True), mp.calls
        print("embedded, no drawable: load leaves it alone, fullscreen is "
              "libvlc's")
    finally:
        players.vlc, players._tk_nsview = saved


class VolumeMP(AnchorMP):
    """libvlc's volume, mute and subtitle-track calls, as recorded state."""

    def __init__(self):
        super().__init__()
        self.vol, self.muted, self.spu = -1, True, 3

    def audio_get_volume(self):
        return self.vol

    def audio_set_volume(self, v):
        self.vol = v

    def audio_set_mute(self, flag):
        self.muted = flag

    def video_get_spu(self):
        if self.spu is None:
            raise OSError("no vout yet")
        return self.spu


def embedded_volume():
    """The video window's wheel and menu read and step the volume; it is
    clamped to libvlc's 0-125 and never touches mute."""
    mp = VolumeMP()
    p = players.EmbeddedPlayer._around(None, mp)
    assert p.volume() is None            # no audio output yet: -1
    for asked, kept in ((130, 125), (-5, 0), (87.6, 87)):
        p.set_volume(asked)
        assert mp.vol == kept and p.volume() == kept, (asked, mp.vol)
    assert mp.muted is True
    assert p.current_subtitle() == 3
    mp.spu = None
    assert p.current_subtitle() == -1
    print("embedded: volume clamped to 0-125, mute untouched; current "
          "subtitle read, -1 when libvlc can't say")


class FpsMP(AnchorMP):
    def __init__(self, fps):
        super().__init__()
        self.fps = fps

    def get_fps(self):
        if isinstance(self.fps, Exception):
            raise self.fps
        return self.fps


def embedded_fps():
    """The fullscreen bar's +-1 frame steps by the film's frame rate:
    libvlc's, while it reports one (0 until a picture is out)."""
    for given, want in ((23.976, 23.976), (25, 25.0), (0, None), (None, None),
                        (-1.0, None), (OSError("no vout"), None)):
        p = players.EmbeddedPlayer._around(None, FpsMP(given))
        got = p.fps()
        assert got == want and (got is None or isinstance(got, float)), \
            (given, got)
    print("embedded: fps() is libvlc's frame rate, None while it reports 0 "
          "or fails")


def paused_nudge():
    """A paused film steps exactly. The loop's seek allows for a stall
    that a paused film does not have - a one-frame step back landed 0.06 s
    ahead - so paused, a nudge is a plain seek from where the last one put
    it, never from a get_time() that may not have caught up yet."""
    p, mp = make(stall=0.1, seed=3)
    p.pause()
    time.sleep(0.1)
    t = mp.get_time() / 1000            # paused: libvlc's own reading
    assert t > 0.5 and not mp.playing, (t, mp.playing)
    sent = []
    real_set_time = mp.set_time

    def set_time(ms):
        sent.append(ms)
        real_set_time(ms)

    mp.set_time = set_time
    frame = 1 / 25
    p.nudge(-frame)
    assert sent == [round((t - frame) * 1000)], (sent, t)
    assert not p._working
    # libvlc's get_time() is stale for a moment after a seek; two quick
    # presses must still land one frame and two frames on
    mp.get_time = lambda: sent[0]
    start = p._paused_at
    p.nudge(+frame)
    p.nudge(+frame)
    assert sent[1:] == [round((start + frame) * 1000),
                        round((start + 2 * frame) * 1000)], (sent, start)
    assert abs(p._paused_at - (t + frame)) < 0.002, (p._paused_at, t)
    time.sleep(0.5)
    assert not p._working and not mp.playing
    assert abs(mp.truth() - (t + frame)) < 0.002, (mp.truth(), t)
    print(f"paused nudge: -1 frame, +1, +1 from {t:.3f} s sent exact "
          f"seeks {[ms / 1000 for ms in sent]}, no correction thread, and "
          f"the film stayed paused at {mp.truth():.3f} s")

    # playing again, a nudge goes through the loop as before, and a later
    # pause steps from where playback is, not from the old paused step
    del mp.get_time
    p.toggle_pause()
    assert p._paused_at is None
    time.sleep(1.0)
    before = len(sent)
    p.nudge(0.1)
    assert p._working
    wait_done(p)
    p.pause()
    time.sleep(0.1)
    t = mp.get_time() / 1000
    p.nudge(-frame)
    assert sent[-1] == round((t - frame) * 1000), (sent[before:], t)
    print("playing, a nudge is the loop's again; paused later, the step "
          "starts from the film's own position")

    # nothing to step before a film has started, and never before 0
    p.seek(0.01)
    p.nudge(-frame)
    assert sent[-1] == 0 and p._paused_at == 0.0, sent[-2:]
    mp.stop()
    q = players.EmbeddedPlayer._around(None, AnchorMP())
    q.mp.is_playing = lambda: False
    q.mp.get_time = lambda: -1
    q.mp.set_time = lambda ms: sent.append(("never", ms))
    q.nudge(+frame)
    assert not any(isinstance(ms, tuple) for ms in sent), sent
    assert q._paused_at is None
    print("paused nudge: clamped at 0; nothing at all before playback")


class Libvlc3MP:
    """libvlc 3's media player around a film's first play, as measured on
    3.0.23 (2026-10-24): a film loaded and not played, or stopped, reads
    get_time() -1 and ignores set_time(); play() opens it and it plays a
    moment later; a gone film goes Opening -> Ended in a few hundredths of
    a second instead of Error, and play() on an ended player does
    nothing; set_pause(1) lands a moment later, and a paused player takes
    a seek at once. `log` keeps the calls and state changes in order,
    each with the mute at the time."""

    def __init__(self, opens_after=0.1, gone=False, state=None, pos=0.0):
        self.state = state or FAKE_VLC.State.NothingSpecial
        self.opens_after, self.gone = opens_after, gone
        self.began = self.pause_due = self.ran_from = None
        self.pos = pos                     # where the film is, while not running
        self.muted = False
        self.log = []

    def _note(self, what, value=None):
        self.log.append((what, value, self.muted))

    def _now_pos(self):
        if self.ran_from is None:
            return self.pos
        return self.pos + (time.perf_counter() - self.ran_from)

    def _tick(self):
        S, now = FAKE_VLC.State, time.perf_counter()
        if self.state == S.Opening:
            if self.gone and now - self.began > 0.03:
                self.state = S.Ended
                self._note("state", S.Ended)
            elif not self.gone and now - self.began >= self.opens_after:
                self.state, self.ran_from = S.Playing, now
                self._note("state", S.Playing)
        if self.pause_due is not None and now >= self.pause_due:
            self.pos, self.ran_from, self.pause_due = self._now_pos(), None, None
            self.state = S.Paused
            self._note("state", S.Paused)

    def event_manager(self):
        return types.SimpleNamespace(event_attach=lambda *a: None)

    def get_state(self):
        self._tick()
        return self.state

    def is_playing(self):
        return self.get_state() == FAKE_VLC.State.Playing

    def get_time(self):
        S = FAKE_VLC.State
        state = self.get_state()
        if state in (S.NothingSpecial, S.Stopped):
            return -1
        return 0 if state == S.Opening else int(round(self._now_pos() * 1000))

    def play(self):
        S = FAKE_VLC.State
        self._note("play", self.get_state())
        if self.state == S.Paused:
            self.state, self.ran_from = S.Playing, time.perf_counter()
        elif self.state in (S.NothingSpecial, S.Stopped):
            self.state, self.began, self.pos = S.Opening, time.perf_counter(), 0.0
        # Ended (or Error): nothing at all, as libvlc 3

    def set_pause(self, flag):
        self._note("set_pause", flag)
        if flag and self.get_state() == FAKE_VLC.State.Playing:
            self.pause_due = time.perf_counter() + 0.02

    def set_time(self, ms):
        self._note("set_time", ms)
        if self.pause_due is not None:
            # libvlc's input thread takes its controls in order: a seek
            # sent after a pause lands on the paused film
            self.pause_due = time.perf_counter()
        if self.get_state() in (FAKE_VLC.State.Playing, FAKE_VLC.State.Paused):
            self.pos = ms / 1000.0
            if self.ran_from is not None:
                self.ran_from = time.perf_counter()
        # not started, stopped or ended: ignored

    def stop(self):
        self._note("stop")
        self.state, self.pos = FAKE_VLC.State.Stopped, 0.0
        self.began = self.pause_due = self.ran_from = None

    def audio_set_mute(self, flag):
        self.muted = bool(flag)
        self._note("mute", self.muted)

    def audio_get_mute(self):
        return int(self.muted)

    def set_rate(self, rate):
        pass

    def heard(self):
        """Whether the film ever ran with its sound on: a Playing state
        reached, or left, while unmuted."""
        return any(what == "state" and value == FAKE_VLC.State.Playing and not muted
                   for what, value, muted in self.log)

    def calls(self, *names):
        return [(what, value) for what, value, _m in self.log if what in names]


def paused_start():
    """A viewer whose film has never played, joining a paused host, sat at
    0:00: libvlc 3 ignores a seek until the film has played, so the old
    pause() and seek() did nothing. pause_at starts the film muted, pauses
    it as soon as it plays, then seeks - and gives the user's mute back
    once it has paused. A film that is already going is paused and seeked
    as before; a gone film fails as a sync does; an ended one is stopped
    first. And a host's film that has not played is at its start."""
    S = FAKE_VLC.State
    saved = players.vlc
    players.vlc = FAKE_VLC

    def player(mp, muted=False):
        p = players.EmbeddedPlayer._around(None, mp)
        p.has_media = True
        p.set_mute(muted)
        return p

    try:
        # never played: started muted, paused, then the seek - which sticks
        mp = Libvlc3MP(opens_after=0.15)
        p = player(mp)
        assert p.clock_state()[:2] == (0.0, False), p.clock_state()
        began = time.perf_counter()
        p.pause_at(37.3)
        took = time.perf_counter() - began
        time.sleep(0.2)
        assert (mp.get_state(), mp.get_time()) == (S.Paused, 37300), \
            (mp.get_state(), mp.get_time())
        assert mp.calls("play", "set_pause", "set_time") == [
            ("play", S.NothingSpecial), ("set_pause", 1), ("set_time", 37300)], mp.log
        assert not mp.heard() and mp.muted is False, mp.log
        paused = [i for i, (w, v, _m) in enumerate(mp.log) if (w, v) == ("state", S.Paused)]
        unmuted = [i for i, (w, v, _m) in enumerate(mp.log) if (w, v) == ("mute", False)]
        assert paused and unmuted[-1] > paused[0], mp.log   # sound back once paused
        assert p.time() == 37.3 and p.clock_state()[:2] == (37.3, False)
        print(f"never played: pause_at(37.3) started it muted, paused it and "
              f"seeked in {took:.2f} s; it shows 37.3 s, sound back as it was")

        # a viewer who keeps the film muted stays muted
        mp = Libvlc3MP()
        player(mp, muted=True).pause_at(12.0)
        assert mp.get_time() == 12000 and mp.muted is True, mp.log

        # paused already, or playing: no start, just the pause and the seek
        mp = Libvlc3MP(state=S.Paused, pos=10.0)
        player(mp).pause_at(30.0)
        assert mp.calls("play", "mute") == [("mute", False)], mp.log
        assert mp.get_time() == 30000, mp.get_time()
        mp = Libvlc3MP(state=S.Playing, pos=10.0)
        mp.ran_from = time.perf_counter()
        p = player(mp)
        p.pause_at(30.0)
        time.sleep(0.05)
        assert mp.calls("play", "set_pause", "set_time") == [
            ("set_pause", 1), ("set_time", 30000)], mp.log
        assert (mp.get_state(), mp.get_time()) == (S.Paused, 30000)
        print("paused or playing already: paused and seeked, nothing started")

        # gone: fails as a sync does, in about a second, sound given back
        mp = Libvlc3MP(gone=True)
        p = player(mp)
        began = time.perf_counter()
        try:
            p.pause_at(30.0)
            raise AssertionError("a gone film was paused at 30 s")
        except players.VLCError as e:
            assert "could not play" in str(e), e
        assert time.perf_counter() - began < 1.6, time.perf_counter() - began
        assert mp.muted is False and not mp.calls("set_time"), mp.log

        # ended (played to its end): play() alone would do nothing
        mp = Libvlc3MP(opens_after=0.0, state=S.Ended, pos=5400.0)
        player(mp).pause_at(12.5)
        assert mp.calls("stop", "play")[:2] == [("stop", None), ("play", S.Stopped)], mp.log
        assert (mp.get_state(), mp.get_time()) == (S.Paused, 12500), mp.log
        print("a gone film fails in about a second; an ended one is stopped, "
              "then started")

        # a host's film: at its start until it plays, stopped likewise;
        # what libvlc cannot place stays None
        mp = Libvlc3MP(state=S.Stopped)
        assert player(mp).clock_state()[:2] == (0.0, False)
        q = players.EmbeddedPlayer._around(None, Libvlc3MP())
        assert q.clock_state()[:2] == (None, False), "no film, yet a position"
        try:
            q.pause_at(3.0)
            raise AssertionError("paused a player with no film")
        except players.VLCError as e:
            assert "No video file" in str(e), e
        print("host: a loaded film that has not played, or was stopped, is "
              "at 0:00, paused; with no film there is no position")
    finally:
        players.vlc = saved


def _film(path, seconds=60):
    """A small film with a moving picture and a tone, made with the ffmpeg
    the app already ships with (imageio-ffmpeg)."""
    import imageio_ffmpeg
    subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"testsrc=size=160x120:rate=25:duration={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-c:v", "mpeg4", "-g", "250", "-c:a", "aac", "-shortest", path],
        check=True, capture_output=True)


def real_paused_start():
    """paused_start on real libvlc: a film made here and never played is
    paused at 37.3 s - mid-GOP - shows 37.3 s and plays on from there; a
    gone film fails within a couple of seconds; a loaded film that has not
    played is at 0:00 for a host. Dummy audio and video outputs: nothing
    shows or sounds, and no sound card is needed."""
    if REAL_VLC is None:
        print("SKIPPED real libvlc: VLC is not installed here")
        return
    saved = players.vlc
    players.vlc = REAL_VLC
    try:
        try:
            inst = REAL_VLC.Instance("--aout=dummy", "--vout=dummy", "--quiet")
        except Exception as e:
            # python-vlc imports without libvlc (the Linux runner) and
            # fails only once it is asked for something
            print(f"SKIPPED real libvlc: no libvlc here ({e})")
            return
        if inst is None:
            print("SKIPPED real libvlc: no instance (VLC's plugins not found)")
            return
        folder = tempfile.mkdtemp(prefix="streamsync-players-")
        p = gone = None
        try:
            film = os.path.join(folder, "film.mp4")
            _film(film)
            p = players.EmbeddedPlayer._around(inst, inst.media_player_new())
            p.load(film)
            assert p.clock_state()[:2] == (0.0, False), p.clock_state()
            p.pause_at(37.3)
            time.sleep(0.3)
            state, at = p.mp.get_state(), p.time()
            assert state == REAL_VLC.State.Paused and abs(at - 37.3) < 0.05, (state, at)
            assert p.clock_state()[:2] == (at, False), p.clock_state()
            p.ensure_playing()
            time.sleep(0.6)
            later = p.time()
            assert 37.4 < later < 38.6, later
            p.stop()
            print(f"real libvlc {REAL_VLC.libvlc_get_version().decode()}: never played, "
                  f"paused at {at:.2f} s, played on to {later:.2f} s")

            gone = players.EmbeddedPlayer._around(inst, inst.media_player_new())
            gone.load(os.path.join(folder, "gone.mp4"))
            began = time.perf_counter()
            try:
                gone.pause_at(5.0)
                raise AssertionError("a gone film was paused at 5 s")
            except players.VLCError as e:
                assert "could not play" in str(e), e
            took = time.perf_counter() - began
            assert took < 3.0, took
            print(f"real libvlc: a gone film fails in {took:.1f} s")
        finally:
            for obj in (p, gone):
                if obj is not None:
                    try:
                        obj.stop()
                    except Exception:
                        pass
            try:
                inst.release()
            except Exception:
                pass
            shutil.rmtree(folder, ignore_errors=True)
    finally:
        players.vlc = saved



def rapid_small_nudges():
    """A1: consecutive exact nudges smaller than 50 ms (e.g. +1 frame) while
    a correction is already running must accumulate instead of being dropped."""
    p, mp = make(stall=0.1, seed=5)
    try:
        now = time.perf_counter()
        before = mp.truth(now)
        frame = 1.0 / 24.0   # ~41.7 ms (< 50 ms dedup threshold)
        p.nudge(frame)
        assert p._working, "first nudge should start correction worker"
        p.nudge(frame)       # arrives while _working is True
        wait_done(p)
        time.sleep(0.3)
        later = time.perf_counter()
        net = mp.truth(later) - (before + (later - now))
        print(f"rapid small nudges (2 x +{frame * 1000:.1f} ms): net {net * 1000:+.1f} ms")
        assert abs(net - 2 * frame) < 0.02, f"second small nudge dropped: net={net:+.4f} s"
    finally:
        p._cancel()
        mp.stop()


def moved_only_as_it_was():
    """epoch(): every move, pause, seek, toggle and load changes it, and a
    move decided on an older one does nothing. ease(): a trim or nothing -
    never a seek, never a start."""
    p, mp = make(stall=0.1, seed=7)
    seeks, real = [], mp.set_time

    def set_time(ms):
        seeks.append(ms)
        real(ms)
    mp.set_time = set_time
    try:
        # eased 40 ms on: by rate alone, within hundredths of its line all along
        now = time.perf_counter()
        before = mp.truth(now)
        assert not p.easing()
        assert p.ease(before + 0.04, now, p.epoch())
        assert p.easing() and p.settling()
        assert not p.ease(before + 0.08, now, p.epoch()), "a second move while one is running"
        wait_done(p)
        assert not p.easing()
        time.sleep(0.3)
        later = time.perf_counter()
        net = mp.truth(later) - (before + (later - now))
        assert abs(net - 0.04) < 0.012 and not seeks, (net, seeks)
        # every way the film is moved changes the epoch, and voids what was decided before
        pos = lambda: mp.truth()
        seen = {p.epoch()}
        for how in (lambda: p.goto(pos() + 1.0, time.perf_counter()), lambda: p.nudge(0.05),
                    lambda: p.seek(30.0), p.pause, p.toggle_pause):
            old = p.epoch()
            how()
            assert p.epoch() not in seen, "a move left the epoch as it was"
            seen.add(p.epoch())
            n = len(seeks)
            assert not p.ease(pos(), time.perf_counter(), old)
            assert not p.goto(pos() + 5.0, time.perf_counter(), epoch=old)
            assert not p.sync_seek(pos() + 5.0, time.perf_counter(), 0.0, epoch=old)
            assert len(seeks) == n, "a move decided on an old epoch was made"
        # paused by hand while a decision was made: it is not started again...
        old = p.epoch()
        p.pause()
        assert not p.sync_seek(60.0, time.perf_counter(), 0.0, epoch=old) and not mp.playing
        assert not p.ease(pos(), time.perf_counter(), p.epoch()), "ease moved a paused film"
        # ...not even paused between that check and the film's start
        old, playing = p.epoch(), mp.is_playing
        mp.play()

        def pressed():
            mp.is_playing = playing
            p.pause()
            return playing()
        mp.is_playing = pressed
        assert not p.sync_seek(60.0, time.perf_counter(), 0.0, epoch=old) and not mp.playing, \
            "Space, pressed as the film was being moved, was undone"
        # ...but a decision made since starts it, as a resume does
        assert p.sync_seek(60.0, time.perf_counter(), 0.0, epoch=p.epoch()) and mp.playing
        print(f"epoch: moves decided before a move, a pause or a toggle do nothing; eased 40 ms "
              f"by rate alone ({net * 1000:+.0f} ms)")
    finally:
        p._cancel()
        mp.stop()


def cancel_and_rate_cleanup():
    """A2: concurrent _cancel() stops ExternalPlayer._seek_line promptly without
    raising or sending stale seeks; exceptions in _correct() always restore
    rate 1.0 and clear _trimming/_working."""
    # 1. ExternalPlayer._seek_line cancelled mid-wait
    p = players.ExternalPlayer(exe="vlc")
    p.duration = 600.0
    p.has_media = True
    seeks_sent = []

    def fake_request(params=None, timeout=2.0):
        if params and params.get("command") == "seek":
            seeks_sent.append(params["val"])
        return {"state": "playing", "position": 0.1, "length": 600, "time": 60}

    p._request = fake_request
    try:
        p.sync_seek(120.0, time.perf_counter(), 0.0)
        time.sleep(0.08)
        assert p._working, "async external seek should be running"
        began = time.perf_counter()
        p._cancel()
        deadline = time.perf_counter() + 1.0
        while p._working and time.perf_counter() < deadline:
            time.sleep(0.01)
        took = time.perf_counter() - began
        assert not p._working and took < 0.6, (p._working, took)
        count_after = len(seeks_sent)
        time.sleep(0.15)
        assert len(seeks_sent) == count_after, f"stale seek sent after cancel: {seeks_sent}"
        print(f"cancel mid-external-seek: exited in {took * 1000:.0f} ms, no stale seek")
    finally:
        p.stop()

    # 2. Exception during _correct() while trimming must restore 1x rate and flags
    p, mp = make(stall=0.1, seed=6)
    saved_hook = threading.excepthook
    try:
        rates = []
        real_set_rate = mp.set_rate

        def track_rate(r):
            rates.append(r)
            real_set_rate(r)

        def fail_wait(job, seconds):
            raise RuntimeError("injected error mid-trim")

        mp.set_rate = track_rate
        p._wait = fail_wait
        threading.excepthook = lambda args: None
        p.nudge(0.1)
        wait_done(p, timeout=3)
        assert not p._trimming and not p._working, (p._trimming, p._working)
        assert len(rates) == 2 and rates[0] != 1.0 and rates[-1] == 1.0,             f"rate not restored to 1.0 on error: {rates}"
        print("rate cleanup: exception mid-trim restored 1.0x rate and cleared flags")
    finally:
        threading.excepthook = saved_hook
        p._cancel()
        mp.stop()


def external_handle_kept():
    """The port and password are made up once and then given back: VLC
    stays open when StreamSync closes, and a run that made up new ones
    could not reach it - it started a second VLC beside the first."""
    first = players.ExternalPlayer(exe="vlc")
    saved = players.ext_handle({"port": first.port, "password": first.password})
    assert saved == {"port": first.port, "password": first.password}, saved
    again = players.ExternalPlayer(exe="vlc", **saved)
    assert (again.port, again.password, again._auth) == (first.port, first.password, first._auth)
    # the password goes onto VLC's command line: never one it could read as an option
    made = [players.ExternalPlayer(exe="vlc").password for _ in range(300)]
    assert all(players._EXT_SECRET.fullmatch(pw) for pw in made) and len(set(made)) == 300
    # the settings file can be edited by hand: only a pair this module could have made
    good = "0123456789abcdef0123456789abcdef"
    for bad in (None, [], "x", {}, {"port": 9723}, {"password": good},
                {"port": "9723", "password": good}, {"port": True, "password": good},
                {"port": 80, "password": good}, {"port": 70000, "password": good},
                {"port": 9723, "password": "streamsync"}, {"port": 9723, "password": "-" + good},
                {"port": 9723, "password": good + " --intf rc"}, {"port": 9723, "password": 5},
                {"port": 9723.0, "password": good}):
        assert players.ext_handle(bad) is None, bad

    # the saved port now belongs to something else, which this password does
    # not open: VLC is started on a free one, not left to fail on that one
    saved_mods = sys.modules.get("matcher"), players.subprocess
    sys.modules["matcher"] = types.SimpleNamespace(probe=lambda path: (100.0, 0.0))
    taken = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    p = players.ExternalPlayer(exe="vlc", port=taken.getsockname()[1], password=good)
    try:
        http = FakeHTTP(p, up=False)
        spawned = []

        def popen(argv):
            spawned.append(list(argv))
            http.up = True
            return types.SimpleNamespace()

        players.subprocess = types.SimpleNamespace(Popen=popen)
        p.load("film.mkv")
        argv, = spawned
        port = int(argv[argv.index("--http-port") + 1])
        assert port == p.port != taken.getsockname()[1], (port, p.port)
        assert argv[argv.index("--http-password") + 1] == good, argv
        # ...and a free saved port is the one VLC is started on
        taken.close()
        q = players.ExternalPlayer(exe="vlc", port=port, password=good)
        http = FakeHTTP(q, up=False)
        spawned.clear()
        q.load("film.mkv")
        assert int(spawned[0][spawned[0].index("--http-port") + 1]) == port, spawned
        q.stop()
    finally:
        taken.close()
        p.stop()
        players.subprocess = saved_mods[1]
        if saved_mods[0] is None:
            sys.modules.pop("matcher", None)
        else:
            sys.modules["matcher"] = saved_mods[0]
    print("external VLC: a saved port and password are used again, a hand-edited pair is "
          "not believed, a port taken by something else is left for a free one")


def external_security_and_keepalive():
    """S6: random per-instance credentials and ephemeral ports, _latest() stays
    silent without a poller, _poll() reuses one keep-alive TCP socket, and
    _request() ignores HTTP_PROXY."""
    p1 = players.ExternalPlayer(exe="vlc")
    p2 = players.ExternalPlayer(exe="vlc")
    assert p1.password != "streamsync" and p2.password != "streamsync"
    assert p1.password != p2.password and len(p1.password) >= 16
    assert 1024 <= p1.port <= 65535 and 1024 <= p2.port <= 65535
    # Without a running poller, _latest() returns None without issuing HTTP calls
    called = []
    p1._request = lambda *a, **kw: called.append(1) or {}
    assert p1._latest() is None and not called, called

    # Real localhost HTTP/1.1 keep-alive server
    stats = {"accepted": 0, "requests": 0, "auth_ok": True}
    expected_auth = None

    class KeepAliveServer(http.server.ThreadingHTTPServer):
        def get_request(self):
            conn, addr = super().get_request()
            stats["accepted"] += 1
            return conn, addr

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            stats["requests"] += 1
            if self.headers.get("Authorization") != expected_auth:
                stats["auth_ok"] = False
            body = json.dumps({"state": "playing", "position": 0.25, "length": 400, "time": 100}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)

    srv = KeepAliveServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    srv_thread.start()
    saved_proxy = os.environ.get("HTTP_PROXY")
    os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"  # unreachable proxy
    p = players.ExternalPlayer(exe="vlc", port=port)
    expected_auth = p._auth
    try:
        st = p._request()
        assert st["length"] == 400 and stats["auth_ok"], (st, stats)
        # Now start poller and confirm it reuses a single TCP connection
        stats["accepted"] = 0
        stats["requests"] = 0
        p._stop_poll.clear()
        p._poller = threading.Thread(target=p._poll, daemon=True)
        p._poller.start()
        deadline = time.perf_counter() + 3.0
        while stats["requests"] < 4 and time.perf_counter() < deadline:
            time.sleep(0.03)
        assert stats["requests"] >= 4, stats
        assert stats["accepted"] == 1, f"poller opened {stats['accepted']} TCP sockets for {stats['requests']} polls"
        assert stats["auth_ok"], "Basic auth header mismatch"
        print(f"external HTTP: random password/port, proxy bypassed, {stats['requests']} polls over 1 TCP connection")
    finally:
        if saved_proxy is None:
            os.environ.pop("HTTP_PROXY", None)
        else:
            os.environ["HTTP_PROXY"] = saved_proxy
        p.stop()
        srv.shutdown()
        srv.server_close()
        srv_thread.join(timeout=2.0)


def player_edge_cases():
    """Embedded load/play/mute/toggle_pause and External seek/nudge/load edge cases."""
    saved = players.vlc, players.subprocess, sys.modules.get("matcher")
    players.vlc = FAKE_VLC
    try:
        # 1. EmbeddedPlayer.load() rejects None media without disturbing clock;
        #    a valid load() cancels any running correction and resets the clock.
        class MixMediaInst:
            def media_new(self, path):
                return None if path == "missing.mkv" else ("media", path)

        mp = AnchorMP()
        p = players.EmbeddedPlayer._around(MixMediaInst(), mp)
        p._clk.observe(50.0, 1.0)
        assert p._clk.count() == 1
        try:
            p.load("missing.mkv")
            raise AssertionError("load() accepted None media")
        except players.VLCError:
            pass
        assert p._clk.count() == 1, "failed load() cleared active film clock"
        p._working = True
        p._line = (50.0, 1.0)
        p.load("good.mkv")
        assert p._clk.count() == 0 and not p._working and p._line is None,             (p._clk.count(), p._working, p._line)

        # 2. ensure_playing() fails promptly when mp.play() returns -1
        class FailPlayMP(Libvlc3MP):
            def play(self):
                super().play()
                return -1

        p_fail = players.EmbeddedPlayer._around(None, FailPlayMP())
        p_fail.has_media = True
        began = time.perf_counter()
        try:
            p_fail.ensure_playing()
            raise AssertionError("play() == -1 did not raise VLCError")
        except players.VLCError:
            pass
        assert time.perf_counter() - began < 0.5

        # 3. toggle_pause() from Stopped/NothingSpecial re-applies self._muted
        mp_m = Libvlc3MP(state=FAKE_VLC.State.Stopped)
        p_m = players.EmbeddedPlayer._around(None, mp_m)
        p_m.has_media = True
        p_m.set_mute(True)
        mp_m.muted = False   # pretend VLC reset mute on stop
        p_m.toggle_pause()
        assert mp_m.muted is True, f"toggle_pause did not re-apply mute: {mp_m.log}"

        # 4. ExternalPlayer.seek(-5) clamps at 0; paused nudge sends direct seek clamped at 0
        ext = players.ExternalPlayer(exe="vlc")
        ext.duration = 200.0
        ext.has_media = True
        http = FakeHTTP(ext)
        ext.seek(-5.0)
        assert http.commands("seek")[-1][0]["val"] == "0", http.sent
        # Paused external nudge: direct whole-second seek, no loop worker, clamped at 0
        ext._latest = lambda: {"state": "paused", "position": 0.05, "length": 200, "time": 10}
        ext.nudge(-1.0)
        assert not ext._working and abs(ext._paused_at - 9.0) < 1e-6, ext._paused_at
        assert http.commands("seek")[-1][0]["val"] == "9", http.sent
        ext.nudge(-20.0)
        assert http.commands("seek")[-1][0]["val"] == "0" and ext._paused_at == 0.0, http.sent
        ext.stop()

        # 5. ExternalPlayer.load() breaks early if spawned VLC exits immediately
        sys.modules["matcher"] = types.SimpleNamespace(probe=lambda path: (100.0, 0.0))
        ext2 = players.ExternalPlayer(exe="vlc")
        FakeHTTP(ext2, up=False)

        class DeadProc:
            def poll(self):
                return 1

        players.subprocess = types.SimpleNamespace(Popen=lambda argv: DeadProc())
        began = time.perf_counter()
        try:
            ext2.load("film.mkv")
            raise AssertionError("exited VLC did not raise VLCError")
        except players.VLCError:
            pass
        assert time.perf_counter() - began < 1.0, "load() waited full timeout after VLC exited"
        ext2.stop()
        print("player edge cases: null media, play()=-1, toggle_pause mute, external clamp/nudge/dead-proc")
    finally:
        players.vlc, players.subprocess = saved[0], saved[1]
        if saved[2] is None:
            sys.modules.pop("matcher", None)
        else:
            sys.modules["matcher"] = saved[2]

def off_line(mp, line):
    """How far playback is from "T at time c, then 1x", in ms."""
    now = time.perf_counter()
    T, c = line
    return 1000 * (mp.truth(now) - (T + now - c))


def rate_steps():
    """libvlc keeps a rate as int(1000/rate), from a float: every step the
    loop asks for is the one it gets, and the one it reckons with."""
    for n in range(900, 1101):
        rate = players._vlc_rate(1000.0 / n - 1.0)
        assert abs(rate - 1000.0 / n) < 1e-12, (n, rate)
        asked = ctypes.c_float(float(f"{players._ask_rate(rate):.6f}")).value   # as HTTP sends it
        assert int(1000.0 / asked) == n, (n, asked)
    assert players._ask_rate(players._vlc_rate(0.0)) == 1.0
    print("rates: each of libvlc's steps from 0.91x to 1.11x is asked for so that it is played")


def trim_steps():
    """A trim moves playback by what it was asked, and the picture never
    jumps: a flat 5% showed as a 47 ms jump and 47 ms back. Errors to 150 ms,
    each way, no seek; the clock can be read all along."""
    p, mp = make(stall=0.1, seed=11)
    try:
        p.sync_seek(100.0, time.perf_counter(), 0.0)
        wait_done(p)
        seeks = len(mp.seeks)
        for d in (0.05, -0.15, 0.02, 0.15):
            line = p._line
            began = time.perf_counter()
            p.nudge(d)
            unread = 0
            while p.settling() and time.perf_counter() - began < 20:
                unread += p.clock() is None
                time.sleep(0.02)
            took = time.perf_counter() - began
            err = off_line(mp, (line[0] + d, line[1]))
            time.sleep(0.2)
            grid = [began + k / 24.0 for k in range(int((took + 0.1) * 24))]
            line_of = [mp.shown(t) - t for t in grid]
            steps = [abs(b - a) for a, b in zip(line_of, line_of[1:])]
            print(f"nudge {1000 * d:+.0f} ms: off by {err:+.1f} ms after {took:.1f} s, largest "
                  f"step in the picture {1000 * max(steps):.0f} ms")
            assert abs(err) < 6, err                 # (events are up to 4 ms late here)
            assert max(steps) < 0.03, max(steps)     # a frame is 42 ms
            assert unread == 0, f"{unread} reads of clock() answered None in a trim"
            assert not p._trimming and mp._rate() == 1.0, mp._rate()
        assert len(mp.seeks) == seeks, "a nudge became a seek"

        # a resume: readable from the second event on, not only once trimmed
        p.pause()
        time.sleep(0.3)
        p._stall = 0.2                       # it is 0.1: something to trim
        p.sync_seek(100.0, time.perf_counter(), 0.0)
        began = time.perf_counter()
        while p.clock() is None:
            time.sleep(0.01)
            assert time.perf_counter() - began < 5
        took = time.perf_counter() - began
        assert p.settling(), "settled before the clock could be read"
        wait_done(p)
        print(f"after a resume the clock is read in {took:.1f} s, settled in "
              f"{time.perf_counter() - began:.1f} s")
    finally:
        p._cancel()
        mp.stop()


def rates_taken_late():
    """Should libvlc's clock take rate changes a second late as well, a trim
    is judged by what is seen after it, not by what was reckoned."""
    p, mp = make(stall=0.1, seed=12, rate_late=1.0)
    try:
        c = time.perf_counter()
        p.sync_seek(100.0, c, 0.0)
        wait_done(p)
        p.nudge(-0.1)
        wait_done(p)
        time.sleep(1.2)
        err = off_line(mp, (99.9, c))
        print(f"a clock that takes rates 1 s late: nudged -100 ms, off by {err:+.1f} ms")
        assert abs(err) < 8 and mp._rate() == 1.0, (err, mp._rate())
    finally:
        p._cancel()
        mp.stop()


def line_moved():
    """A goal a little way from the one being worked toward moves the line,
    whatever the correction is doing: it used to be dropped while a sync
    settled (the film left 41 ms off), and to be a seek during a trim."""
    p, mp = make(stall=0.2, seed=13)
    try:
        for wait in (0.05, 0.6, 1.5):        # a seek stalling, a trim, a trim ending
            p._stall = 0.15          # it is 0.16 to 0.24: a trim is always left to do
            c, seeks = time.perf_counter(), len(mp.seeks)
            p.sync_seek(200.0, c, 0.0)
            time.sleep(wait)
            before = p.epoch()
            assert p.settling()
            p.sync_seek(200.001, c, 0.0)             # the same, for all that matters
            assert p.epoch() == before and p._line[0] - p._line[1] - (200.0 - c) < 1e-6
            p.sync_seek(200.04, c, 0.0)
            assert p.epoch() != before, "a moved line is a move: epoch() must say so"
            head = p.heading(c + 1.0)
            assert head is not None and abs(head - 201.04) < 1e-6, head
            wait_done(p)
            err = off_line(mp, (200.04, c))
            print(f"synced 40 ms away {wait:.2f} s into a sync: off by {err:+.1f} ms, "
                  f"{len(mp.seeks) - seeks} seek")
            assert abs(err) < 7 and len(mp.seeks) == seeks + 1, (err, mp.seeks[seeks:])
        # a host's nudge as a viewer's follow loop passes it on: many small
        # moves, each while the last is still being made
        c, seeks, T = time.perf_counter() - 5.0, len(mp.seeks), None
        T = p._line[0] + (c - p._line[1])
        for _ in range(8):
            T += 0.03
            p.sync_seek(T, c, 0.0)
            time.sleep(0.25)
        for d in (0.05, -0.02):
            p.nudge(d)
            T += d
        # ...and the other way in mid-trim
        time.sleep(0.4)
        T -= 0.15
        p.sync_seek(T, c, 0.0)
        wait_done(p)
        err = off_line(mp, (T, c))
        print(f"eleven small moves during trims: off by {err:+.1f} ms, "
              f"{len(mp.seeks) - seeks} seeks")
        assert abs(err) < 7 and len(mp.seeks) == seeks, (err, mp.seeks[seeks:])
        # a far one is a seek still
        p.sync_seek(T + 60.0, c, 0.0)
        assert len(mp.seeks) == seeks + 1 and not p._trimming
        wait_done(p)
        assert abs(off_line(mp, (T + 60.0, c))) < 7
    finally:
        p._cancel()
        mp.stop()


def held_on_its_line():
    """Playback that a stalled drive leaves behind is brought back to the
    line it was given: a trim, or a seek if it is far. A film
    that is on its line is not touched."""
    saved = players.HOLD_EVERY
    players.HOLD_EVERY = 0.3
    p, mp = make(stall=0.1, seed=14)
    try:
        c = time.perf_counter()
        p.sync_seek(300.0, c, 0.0)
        wait_done(p)
        time.sleep(0.2)
        asked, seeks, epoch = len(mp.asked), len(mp.seeks), p.epoch()
        time.sleep(3.0)
        assert not p.settling() and len(mp.asked) == asked and len(mp.seeks) == seeks, \
            "a film on its line was moved"
        for hang, seek in ((0.15, 0), (2.4, 1)):
            seeks, said = len(mp.seeks), len(logged)
            mp.hang(hang)
            time.sleep(hang + 0.1)
            behind = off_line(mp, (300.0, c))
            began = time.perf_counter()
            while abs(off_line(mp, (300.0, c))) > 7 or p.settling():
                assert time.perf_counter() - began < 20, off_line(mp, (300.0, c))
                time.sleep(0.05)
            print(f"a drive that hangs: {behind:+.0f} ms, back on its line in "
                  f"{time.perf_counter() - began:.1f} s, {len(mp.seeks) - seeks} seek")
            assert behind < -1000 * hang + 10, behind
            assert len(mp.seeks) == seeks + seek, mp.seeks[seeks:]
            assert any("behind its line" in m for m in logged[said:]), logged[said:]
            assert p.epoch() == epoch, "being brought back is not a move of the film"
        # a line that ease() drew is held as well, and ease is not fought
        time.sleep(0.5)
        pos, at = p.clock()
        assert p.ease(pos + 0.03, at, p.epoch()) and p.easing()
        wait_done(p)
        line = p._line
        mp.hang(0.1)
        time.sleep(0.3)
        began = time.perf_counter()
        while abs(off_line(mp, line)) > 7 or p.settling():
            assert time.perf_counter() - began < 15, off_line(mp, line)
            time.sleep(0.05)
        assert p._line == line
        print("a line drawn by ease() is held too")
    finally:
        players.HOLD_EVERY = saved
        p._cancel()
        mp.stop()


def not_held():
    """What must not be undone: the user's own seek and pause, a film that
    has no line, one that is further off than any stall (a PC that slept)."""
    saved = players.HOLD_EVERY
    players.HOLD_EVERY = 0.2
    p, mp = make(stall=0.1, seed=15)
    try:
        def quiet(what, seconds=2.0):
            asked, seeks = len(mp.asked), len(mp.seeks)
            time.sleep(seconds)
            assert len(mp.asked) == asked and len(mp.seeks) == seeks and not p.settling(), \
                (what, mp.asked[asked:], mp.seeks[seeks:])

        mp.hang(0.3)                          # no line yet
        quiet("a film with no line")
        p.sync_seek(100.0, time.perf_counter(), 0.0)
        wait_done(p)
        p.seek(50.0)
        quiet("the user's own seek")
        assert abs(mp.truth() - 52.0) < 1.0, mp.truth()
        p.sync_seek(100.0, time.perf_counter(), 0.0)
        wait_done(p)
        p.pause()
        quiet("paused")
        p.toggle_pause()
        quiet("played on by the user")
        p.sync_seek(100.0, time.perf_counter(), 0.0)
        wait_done(p)
        now = time.perf_counter()
        mp._set_segment(now, mp.truth(now) - 60.0, 1.0)
        quiet("a minute behind", 3.0)
        assert p._line is None, "a line a minute away is still held"
        print("left alone: no line, the user's seek, pause and play, a film a minute off")
    finally:
        players.HOLD_EVERY = saved
        p._cancel()
        mp.stop()


def commands_in_order():
    """A command of an old correction never lands after a new one. A seek
    that had passed its check could be sent after pause_at's, and a trim
    ending wiped the clock's filter for a new seek's echo."""
    p, mp = make(stall=0.1, seed=16)
    p.has_media = True
    try:
        # pause_at arrives with a goto's seek checked and not yet sent
        entered, reset = threading.Event(), p._clk.reset

        def slow_reset(*args, **kw):
            if kw.get("ignore") and not entered.is_set():
                entered.set()
                time.sleep(0.3)
            return reset(*args, **kw)

        p._clk.reset = slow_reset
        t = threading.Thread(target=p.goto, args=(500.0, time.perf_counter()))
        t.start()
        assert entered.wait(5)
        p.pause_at(40.0)
        t.join()
        p._clk.reset = reset
        time.sleep(0.3)
        assert mp.seeks[-1] == 40.0 and not mp.playing and abs(mp.truth() - 40.0) < 0.01, \
            (mp.seeks, mp.playing, mp.truth())

        # a trim that ends as a new seek is made
        p.toggle_pause()
        time.sleep(0.8)
        p.nudge(0.05)
        old = p._job
        p.seek(70.0)
        p._clk.reset(ignore=70.0)
        assert p._arrive(old) is False and p._trim(old) is False
        assert p._clk._ignore == 70.0, "an old trim wiped a new seek's echo filter"
        assert p._seek_line(0.1, old) is None and mp.seeks[-1] == 70.0
        assert mp._rate() == 1.0, mp._rate()
        print("in order: a pause_at during a goto's seek has the last word; an ended trim "
              "touches nothing")
    finally:
        p._cancel()
        mp.stop()


def odd_events():
    """Time events that do not advance: one alone is passed over, two
    running or one far behind clear the history, and all are counted."""
    clk = players.PlaybackClock()
    at = 10.0

    def feed(*steps):
        """(seconds later, how far off the line)"""
        nonlocal at
        for dt, off in steps:
            at += dt
            clk.observe(100.0 + at + off, at)

    feed((0.25, 0), (0.25, 0), (0.25, 0))
    feed((0.001, -0.001))                    # said twice
    assert clk.count() == 3
    feed((0.25, -0.26))                      # an old one, late
    assert clk.count() == 3 and abs(clk.position(at) - (100 + at)) < 1e-6
    feed((0.25, 0), (0.05, -0.1), (0.2, 0))
    assert clk.count() == 4 and abs(clk.position(at) - (100 + at)) < 1e-6
    got = clk.tally()
    assert (got["events"], got["repeats"], got["behind"], got["cleared"]) == (8, 1, 2, 0), got
    assert 0.25 < got["worst"] < 0.27 and clk.tally()["events"] == 0, got
    feed((0.25, -0.26), (0.25, -0.51))       # two running: it stands still
    assert clk.count() == 1, clk.count()
    feed((0.25, -0.51), (0.25, -0.51))
    assert clk.count() == 3 and abs(clk.position(at) - (100 + at - 0.51)) < 1e-6
    feed((0.25, -2.0))                       # one, but far behind
    assert clk.count() == 1 and clk.tally()["cleared"] == 2

    # as the player reports it
    p, mp = make(stall=0.1, seed=17)
    def reported():
        while p.clock() is None:
            time.sleep(0.05)
        p.clock_notes()
        assert p.clock_notes() == "", "nothing odd, yet a note"
        mp._emit(mp.last_report)             # as read before
        assert p.clock() is not None
        p._clk.reset()
        assert p.clock() is None
        note = p.clock_notes()
        assert "unreadable on 1 of 2 reads" in note, note
        return note
    try:
        for again in range(4, -1, -1):
            try:
                note = reported()
                break
            except AssertionError:           # a machine that stands still makes odd
                if not again:                # events of its own
                    raise
        print(f"odd time events: tolerated and counted - {note!r}")
    finally:
        p._cancel()
        mp.stop()


def waking_drive():
    """A sync ends on its line however its seeks stall. Four seeks, each
    aimed by the last one's stall, once left the film 2 s ahead on a drive
    waking up, and 0.6 s on a clip that needed no drive for it; the watch
    took it for someone else's move and let it be."""
    p, mp = make(stall=0.1, seed=18)
    real, stalls = mp.set_time, []

    def set_time(ms):
        mp.stall = stalls.pop(0) if stalls else 0.1
        real(ms)

    mp.set_time = set_time
    saved = players.SEEKS, players.HOLD_EVERY, players.HOLD_SEEK_EVERY
    try:
        stalls[:] = [1.3, 2.6, 3.4, 0.02]
        c, said = time.perf_counter(), len(logged)
        p.sync_seek(300.0, c, 0.0)
        wait_done(p, timeout=40)
        err = off_line(mp, (300.0, c))
        print(f"a drive waking up: off by {err:+.1f} ms after {time.perf_counter() - c:.1f} s, "
              f"{len(mp.seeks)} seeks")
        assert abs(err) < 7 and p._line is not None, (err, mp.seeks)
        assert not any("left there" in m for m in logged[said:]), logged[said:]
        # out of seeks, and far ahead by the last one's doing: brought back
        players.SEEKS, players.HOLD_EVERY, players.HOLD_SEEK_EVERY = 2, 0.2, 1.0
        stalls[:] = [1.3, 0.02]
        c = time.perf_counter()
        p.sync_seek(400.0, c, 0.0)
        wait_done(p)
        left = off_line(mp, (400.0, c))
        assert left > 500, f"the last seek was to land far ahead, not {left:+.0f} ms"
        end = time.perf_counter() + 15
        while abs(off_line(mp, (400.0, c))) > 7 or p.settling():
            assert time.perf_counter() < end and p._line is not None, \
                (off_line(mp, (400.0, c)), logged[said:])
            time.sleep(0.05)
        print(f"left {left:+.0f} ms off by its last seek: brought back "
              f"{time.perf_counter() - c:.1f} s after the sync")
    finally:
        players.SEEKS, players.HOLD_EVERY, players.HOLD_SEEK_EVERY = saved
        p._cancel()
        mp.stop()


def moved_as_a_trim_ends():
    """The line moved while a trim's end is waited out: what was reckoned
    through the trim is not gone by afterwards - clock() said that a film
    2 s behind was on its line, for good - and the last pass counts too."""
    saved = players.PASSES, players.HOLD_EVERY
    p, mp = make(stall=0.1, seed=19)
    real, moves = p._arrive, []

    def keys():
        while moves:
            p.sync_seek(moves.pop(0), c, 0.0)

    def arrive(job):
        if moves:
            threading.Timer(0.4, keys).start()
        return real(job)

    p._arrive = arrive
    try:
        c = time.perf_counter()
        p.sync_seek(100.0, c, 0.0)
        wait_done(p)
        players.PASSES = 1
        for what, d, then in (("there and back", 0.03, [100.05, 100.03]),
                              ("on by 6 ms", 0.05, [100.086])):
            while p.clock() is None:        # (a nudge is a seek then, not a trim)
                time.sleep(0.02)
            moves[:], T = then, then[-1]
            p.nudge(d)
            wait_done(p)
            time.sleep(0.3)
            err = off_line(mp, (T, c))
            print(f"the line moved as a trim ended, {what}: off by {err:+.1f} ms")
            assert p._run is None, "still reckoning with no trim running"
            line = p._line[0] - p._line[1] - (T - c)
            assert not moves, "no trim to move the line in"
            assert abs(err) < 6 and abs(line) < 1e-6, (err, 1000 * line)
        # and one that hardly moves, while a trim has more to do than a new
        # goal would be trimmed for, is no new start (a viewer's, each second)
        n, now = len(mp.seeks), time.perf_counter()
        assert p.ease(T + 0.4 + now - c, now, p.epoch())
        time.sleep(0.4)
        T += 0.405
        p.sync_seek(T, c, 0.0)
        wait_done(p)
        assert len(mp.seeks) == n and abs(off_line(mp, (T, c))) < 6, (off_line(mp, (T, c)), mp.seeks)
        players.PASSES, players.HOLD_EVERY = saved[0], 0.2
        mp.hang(0.25)
        time.sleep(0.8)
        end = time.perf_counter() + 20      # (7 as a rule, 11 at times)
        while abs(off_line(mp, (T, c))) > 7 or p.settling():
            assert time.perf_counter() < end, off_line(mp, (T, c))
            time.sleep(0.05)
    finally:
        players.PASSES, players.HOLD_EVERY = saved
        p._cancel()
        mp.stop()


class LatePauseMP(FakeMP):
    """is_playing() goes on saying so for a moment after a pause, and what
    is sent meanwhile is carried out after it, in order."""
    due = None

    def _send(self, *command):
        if self.due is None:
            self.due = []
            threading.Timer(0.02, self._take).start()
        self.due.append(command)

    def _take(self):
        due, self.due = self.due, None
        for do, *args in due:
            do(*args)

    def set_pause(self, flag):
        self._send(super().set_pause, flag)

    def play(self):
        (self._send if self.due is not None else lambda f: f())(super().play)

    def set_time(self, ms):
        (self._send if self.due is not None else lambda f, a: f(a))(super().set_time, ms)


def pause_and_sync():
    """A sync just after a pause plays the film; a pause just after a sync
    was decided on keeps it paused, down to the moment play() is sent."""
    global FakeMP
    plain, FakeMP = FakeMP, LatePauseMP
    try:
        p, mp = make(stall=0.1, seed=20)
    finally:
        FakeMP = plain
    try:
        p.pause()
        assert mp.is_playing(), "the pause was to be still on its way"
        c = time.perf_counter()
        p.sync_seek(50.0, c, 0.0)
        time.sleep(0.1)
        assert mp.is_playing(), "a sync 0 ms after a pause left the film paused"
        wait_done(p)
        assert abs(off_line(mp, (50.0, c))) < 7

        old, seeks = p.epoch(), len(mp.seeks)
        p.nudge(0.02)
        now = time.perf_counter()
        assert not p.goto(80.0, now, epoch=old) and not p.sync_seek(80.0, now, 0.0, epoch=old)
        assert not p.ease(mp.truth(now) + 0.05, now, old) and len(mp.seeks) == seeks, \
            "a move decided on before the last one was made"

        # Space, as ensure_playing has looked and is about to play
        old, looked = p.epoch(), mp.is_playing

        def is_playing():
            mp.is_playing = looked
            p.pause()
            time.sleep(0.1)
            return looked()

        mp.is_playing = is_playing
        assert not p.sync_seek(80.0, time.perf_counter(), 0.0, epoch=old)
        time.sleep(0.2)
        assert not mp.playing and len(mp.seeks) == seeks, "a film paused meanwhile was played"
    finally:
        p._cancel()
        mp.stop()

    # the same in VLC's window
    p = players.ExternalPlayer(exe="vlc")
    vlc = SteppedVLC(p)
    old, status = p.epoch(), p._status

    def paused_first():
        p._status = status
        p.pause()
        return status()

    p._status = paused_first
    assert not p.sync_seek(80.0, time.perf_counter(), 0.0, epoch=old)
    assert vlc.state == "paused" and not any(c == "pl_forceresume" for c, _ in vlc.sent), vlc.sent
    print("a sync 0 ms after a pause plays the film; a pause 0 ms before play() is kept, "
          "in both players")


def nudges_at_once():
    """Two nudges from two threads (a key, and a setting that moves the
    film) both count: each took the same line as its base, and one was lost."""
    p, mp = make(stall=0.1, seed=21)
    try:
        c = time.perf_counter()
        p.sync_seek(100.0, c, 0.0)
        wait_done(p)
        goto = p.goto

        def slow(*args, **kw):
            time.sleep(0.05)
            return goto(*args, **kw)

        p.goto = slow
        both = [threading.Thread(target=p.nudge, args=(d,)) for d in (0.03, -0.05)]
        for t in both:
            t.start()
        for t in both:
            t.join()
        moved = p._line[0] - p._line[1] - (100.0 - c)
        assert abs(moved + 0.02) < 1e-6, f"+30 and -50 ms at once moved the line {moved:+.3f} s"
        wait_done(p)
        print(f"nudged +30 and -50 ms at once: off by {off_line(mp, (99.98, c)):+.1f} ms")
        # one made while the clock cannot be read counts from the line as well
        p._clk.reset()
        p.nudge(0.03)
        moved = p._line[0] - p._line[1] - (100.0 - c)
        assert abs(moved - 0.01) < 1e-6, f"+30 ms on a line at -20 ms put it at {1000 * moved:+.1f}"
        wait_done(p)
    finally:
        p._cancel()
        mp.stop()


def busy_program():
    """Threads of this program that compute hold up libvlc's time events,
    and the film reads behind: not moved for it, as the watch's own naps run
    as late. Further behind than HOLD_LATE it is the film, and is moved."""
    saved = players.HOLD_EVERY, players.time
    p, mp = make(stall=0.1, seed=22)
    late = 0.045
    clock = {k: getattr(time, k) for k in dir(time) if not k.startswith("_")}
    try:
        c = time.perf_counter()
        p.sync_seek(100.0, c, 0.0)
        wait_done(p)
        players.HOLD_EVERY = 0.4
        players.time = types.SimpleNamespace(
            **{**clock, "sleep": lambda s: time.sleep(s + 0.045)})
        observe = p._clk.observe
        p._clk.observe = lambda pos, at: observe(pos, at + late)
        asked = len(mp.asked)
        time.sleep(4.0)
        assert len(mp.asked) == asked and not p.settling(), "moved, for late events"
        late = 0.1
        end = time.perf_counter() + 6
        while not p.settling():
            assert time.perf_counter() < end, "100 ms behind, and left there"
            time.sleep(0.02)
        print("events 45 ms late: left alone while this program's own threads run as late")
    finally:
        players.HOLD_EVERY, players.time = saved
        p._cancel()
        mp.stop()


class SteppedVLC:
    """The VLC app behind its HTTP interface: its position moves every
    0.25 s, a request takes 20 ms, and it seeks to whole seconds only."""

    def __init__(self, player, length=600.0):
        self.length, self.lock = length, threading.Lock()
        self.at, self.pos, self.rate = time.perf_counter(), 60.0, 1.0
        self.state, self.sent = "playing", []
        self.step = None                      # (0.25 s tick, position reported)
        player.duration, player.has_media = length, True
        player._request = self.request

    def truth(self, now=None):
        now = time.perf_counter() if now is None else now
        return self.pos + (self.rate * max(0.0, now - self.at) if self.state == "playing" else 0.0)

    def set(self, pos=None, rate=None, state=None, stall=0.0):
        now = time.perf_counter()
        self.pos = self.truth(now) if pos is None else pos
        self.at, self.rate = now + stall, self.rate if rate is None else rate
        self.state = state or self.state
        self.step = None

    def request(self, params=None, timeout=2.0):
        time.sleep(0.02)
        with self.lock:
            now = time.perf_counter()
            if params:
                self.sent.append((params["command"], params.get("val")))
                if params["command"] == "seek":
                    self.set(pos=float(params["val"]), stall=0.15)
                elif params["command"] == "rate":
                    self.set(rate=1000.0 / int(1000.0 / float(params["val"])))
                elif params["command"] in ("pl_forcepause", "pl_forceresume"):
                    self.set(state="paused" if "pause" in params["command"] else "playing")
            tick = int(now / 0.25)
            if self.step is None or self.step[0] != tick:
                self.step = tick, self.truth(now)
            return {"state": self.state, "position": self.step[1] / self.length,
                    "length": int(self.length), "rate": round(self.rate, 4)}


def external_loop():
    """External VLC's readings scatter by 50 ms and more, and four passes
    chased that. Judged by eight of them and to 25 ms, one or two do. And
    what the user does in VLC's own window is not undone."""
    saved = players.HOLD_EVERY
    players.HOLD_EVERY = 0.3
    p, vlc = external()
    real, passes = p._trim, []
    p._trim = lambda job: passes.append(job) or real(job)
    try:
        for T in (200.0, 300.0):
            c, passes[:], vlc.sent[:] = time.perf_counter(), [], []
            p.sync_seek(T, c, 0.0)
            wait_done(p, timeout=40)
            took = time.perf_counter() - c
            err = off_line(vlc, (T, c))
            print(f"external VLC synced: off by {err:+.0f} ms after {took:.1f} s, "
                  f"{len(passes)} trims")
            assert abs(err) < 60 and len(passes) <= 2, (err, len(passes), vlc.sent)
        p.nudge(0.1)
        wait_done(p, timeout=30)
        err = off_line(vlc, (T + 0.1, c))
        assert abs(err) < 60, err
        n = len(vlc.sent)
        time.sleep(3.0)
        assert len(vlc.sent) == n, vlc.sent[n:]          # its own noise is left alone

        # paused, then played on, in VLC's window: not brought back
        with vlc.lock:
            vlc.set(state="paused")
        time.sleep(1.0)
        with vlc.lock:
            vlc.set(state="playing")
        time.sleep(4.0)
        assert len(vlc.sent) == n and p._line is None, vlc.sent[n:]
        # ...nor a skip there
        c = time.perf_counter()
        p.sync_seek(200.0, c, 0.0)
        wait_done(p, timeout=40)
        n = len(vlc.sent)
        with vlc.lock:
            vlc.set(pos=vlc.truth() - 10.0)
        time.sleep(5.0)
        assert len(vlc.sent) == n and p._line is None, vlc.sent[n:]
        print("external VLC: its noise, and a pause or a skip in its own window, left alone")
    finally:
        players.HOLD_EVERY = saved
        p.stop()


def external():
    """An ExternalPlayer on a SteppedVLC, its poller running."""
    p = players.ExternalPlayer(exe="vlc")
    vlc = SteppedVLC(p)
    p._poller = threading.Thread(target=p._poll, daemon=True)
    p._poller.start()
    return p, vlc


def external_first_seek():
    """A viewer's goals, one after another and a coarse clock's step apart,
    while VLC's seek waits for its whole second: they move the line, and the
    seek goes out in time. Each started that wait again: 7 s to the first
    seek, and 19 s once."""
    p, vlc = external()
    rng = random.Random(23)
    try:
        time.sleep(0.6)
        for frac in (0.3, 0.7):          # too close to the next second, and not
            c, n = time.perf_counter(), len(vlc.sent)
            while len(vlc.sent) == n:
                took = time.perf_counter() - c
                assert took < 2.0, f"no seek after {took:.1f} s"
                p.sync_seek(200.0 + frac + rng.uniform(-0.008, 0.008), c, 0.0)
                time.sleep(0.1)
            print(f"external VLC, a goal every 0.1 s: first seek after "
                  f"{time.perf_counter() - c:.1f} s")
            time.sleep(0.2)
            assert [cmd for cmd, _ in vlc.sent[n:]] == ["seek"], vlc.sent[n:]
            p._cancel()
    finally:
        p.stop()


def external_old_answer():
    """An answer with the film's old place, come while a seek is sent or after
    it: not taken for the target's echo, which was counted in its stead and
    put the clock 0.1 s ahead."""
    p, vlc = external()
    send, trim, passes = p._cmd, p._trim, []
    p._trim = lambda job: passes.append(job) or trim(job)

    def cmd(command, *a, **k):
        asked = time.perf_counter()
        if command == "seek":
            p._clk.observe(vlc.truth() - 0.1, asked, asked)
        got = send(command, *a, **k)
        if command == "seek":
            late.append((vlc.pos - 20.0, asked))
        return got

    def reset(*a, **k):
        clear(*a, **k)
        if late and "after" in k:
            pos, asked = late.pop()
            assert p._clk.observe(pos, time.perf_counter(), asked) is False
            assert p._clk.count() == 0

    late, clear = [], p._clk.reset
    p._cmd, p._clk.reset = cmd, reset
    try:
        time.sleep(0.6)
        for T in (200.0, 300.0, 100.0):
            c, passes[:] = time.perf_counter(), []
            p.sync_seek(T, c, 0.0)
            wait_done(p, timeout=40)
            err, took = off_line(vlc, (T, c)), time.perf_counter() - c
            assert abs(err) < 60 and len(passes) <= 1, (err, len(passes), took)
        print(f"external VLC: an old place heard around a seek does not count; "
              f"off by {err:+.0f} ms after {took:.1f} s")
    finally:
        p.stop()


def external_left_right():
    """External VLC: a lost request is made again, a stall is made good, and
    what the user does on VLC's own slider or speed menu is left. A place
    measured off a film resting beside its line is gone to once."""
    saved = players.HOLD_EVERY
    players.HOLD_EVERY = 0.3
    p, vlc = external()
    real, lost = vlc.request, []

    def request(params=None, timeout=2.0):
        if params and lost and params.get("command") == "rate" and float(params["val"]) == 1.0:
            lost.pop()
            raise TimeoutError("timed out")
        return real(params, timeout)

    p._request = request

    def synced():
        c = time.perf_counter()
        p.sync_seek(200.0, c, 0.0)
        wait_done(p, timeout=40)
        return 200.0, c

    try:
        time.sleep(0.6)
        T, c = synced()
        lost.append(1)
        p.nudge(0.1)
        wait_done(p, timeout=30)
        time.sleep(1.0)
        assert not lost and vlc.rate == 1.0, f"VLC left at {vlc.rate:.3f}x by a lost request"
        err = off_line(vlc, (T + 0.1, c))
        assert abs(err) < 60 and p._line is not None, err
        print(f"external VLC: the request that ends a trim lost, made again; off by {err:+.0f} ms")

        # 40 ms ahead, inside what the watch leaves: where the stream was
        # heard is a place, not a distance to add to the line. (The watch leaves
        # more here than it does: 40 ms can read as 60 on a machine that stands
        # still, and is then brought back before this looks.)
        T += 0.1
        p._hold_tol = 0.15
        with vlc.lock:
            vlc.set(pos=vlc.truth())
            vlc.pos = T + (vlc.at - c) + 0.04       # (by the time set() took)
        time.sleep(3.0)
        pos, at = p.clock()
        assert abs(off_line(vlc, (T, c)) - 40) < 2 and pos - (T + at - c) > 0.01
        assert p.ease(T + at - c, at, p.epoch())
        wait_done(p, timeout=30)
        del p._hold_tol
        err = off_line(vlc, (T, c))
        assert abs(err) < 30, err

        with vlc.lock:
            vlc.set(stall=1.2)
        time.sleep(1.5)
        behind, end = off_line(vlc, (T, c)), time.perf_counter() + 25
        while abs(off_line(vlc, (T, c))) > 60 or p.settling():
            assert time.perf_counter() < end, off_line(vlc, (T, c))
            time.sleep(0.05)
        assert behind < -1100, behind
        print(f"external VLC: a place measured from beside the line gone to once, {err:+.0f} ms; "
              f"a stall of {-behind:.0f} ms made good")

        time.sleep(1.0)
        n = len(vlc.sent)
        with vlc.lock:
            vlc.set(pos=vlc.truth() - 2.0)
        time.sleep(4.0)
        assert len(vlc.sent) == n and p._line is None, vlc.sent[n:]
        synced()
        n = len(vlc.sent)
        with vlc.lock:
            vlc.set(rate=1.1)
        time.sleep(2.0)
        assert len(vlc.sent) == n and vlc.rate == 1.1 and p._line is None, vlc.sent[n:]
        print("external VLC: 2 s back on its slider, or 1.1x, is the user's")
    finally:
        players.HOLD_EVERY = saved
        p.stop()


def main():
    logged.clear()
    diagnostics.log = lambda message, echo=True: logged.append(message)   # not the user's log
    # 1. the clock: dated position vs truth, despite stale, late events
    p, mp = make()
    errs = []
    for _ in range(10):
        time.sleep(0.37)
        clk = p.clock()
        if clk:
            errs.append(abs(clk[0] - mp.truth(clk[1])))
    stale = abs(mp.get_time() / 1000 - mp.truth())
    print(f"clock: worst error {1000 * max(errs):.1f} ms over {len(errs)} reads "
          f"(raw get_time() is {1000 * stale:.0f} ms off right now)")
    assert len(errs) >= 8 and max(errs) < 0.01, errs

    # 2. syncs onto a moving target, through ~300 ms seek stalls: each
    # lands, and the stall guess (100 ms to start) learns the real one
    for target in (300.0, 420.0, 150.0):
        c = time.perf_counter()
        p.sync_seek(target, c, 0.0)
        # while the corrections run, heading() is the line itself (where
        # the stream is), whatever the film's own position; none after
        head = p.heading(c + 2.0)
        assert p.settling() and head is not None and abs(head - (target + 2.0)) < 1e-6, head
        wait_done(p)
        assert p.heading(c) is None
        time.sleep(0.3)
        now = time.perf_counter()
        err = mp.truth(now) - (target + now - c)
        print(f"sync to {target:.0f} s through a ~300 ms stall: error "
              f"{1000 * err:+.0f} ms, stall guess now {1000 * p._stall:.0f} ms")
        assert abs(err) < 0.03, err
    assert 0.22 < p._stall < 0.38, p._stall
    mp.stop()

    # 2b. a first seek that takes 3-5 s to play on, as a film opening cold
    # did on the 2026-11-04 live test (a 48 GB remux): waited out and put
    # right. The old 3 s wait gave up and left the film 3 s behind.
    p, mp = make(stall=4.0, seed=4)
    first_set_time = mp.set_time

    def set_time(ms):
        first_set_time(ms)
        mp.stall = 0.1                     # warm now: later seeks are quick
    mp.set_time = set_time
    c = time.perf_counter()
    p.sync_seek(500.0, c, 0.0)
    wait_done(p, timeout=40)
    time.sleep(0.3)
    now = time.perf_counter()
    err = mp.truth(now) - (500.0 + now - c)
    print(f"sync through a slow first seek (3-5 s to play on): error {1000 * err:+.0f} ms; "
          f"logged {logged}")
    assert abs(err) < 0.03, err
    assert any("a seek took" in m for m in logged), logged
    mp.stop()

    # 3. a nudge moves the picture by what it says
    p, mp = make(stall=0.1, seed=2)
    now = time.perf_counter()
    before = mp.truth(now)
    p.nudge(0.1)
    wait_done(p)
    time.sleep(0.3)
    later = time.perf_counter()
    net = mp.truth(later) - (before + (later - now))
    print(f"nudge +100 ms: net {1000 * net:+.0f} ms, no seek "
          f"(set_time calls: {sum(1 for s in mp.segments if s[2] == 0.0)})")
    assert abs(net - 0.1) < 0.02, net
    wait_done(p)

    # 3b. a nudge under SETTLE_TOL is made too: close enough is for where a
    # seek lands, and a sync's own 7.9 ms correction once moved nothing
    time.sleep(1.5)                       # settled, the clock seeing events again
    now = time.perf_counter()
    before = mp.truth(now)
    p.nudge(0.006)
    wait_done(p)
    time.sleep(0.3)
    later = time.perf_counter()
    net = mp.truth(later) - (before + (later - now))
    print(f"nudge +6 ms (under the {1000 * players.SETTLE_TOL:.0f} ms settle tolerance): "
          f"net {1000 * net:+.1f} ms")
    # made, not dropped (that netted 0). A trim can only run long - a sleep
    # that overshoots by 60 ms, as a macOS runner's did, adds 3 ms at 5% -
    # so more is allowed than less
    assert 0.0045 < net < 0.015, net

    # 4. pausing mid-trim puts the rate back
    p.nudge(-0.3)
    time.sleep(0.5)
    assert p._trimming
    p.pause()
    assert not p._trimming and not p._working
    time.sleep(1.2)
    assert mp._rate() == 1.0, mp._rate()
    print("pause during a trim: correction cancelled, rate back to 1x")
    mp.stop()

    # 4b. a slow first start is waited out, a dead film is not
    slow_start()

    # 5. external VLC: a second film, a fresh spawn, a Tk path
    external_load()

    # 5b. external VLC: the window's reads never wait on HTTP
    external_cached_status()

    # 6. embedded: the drawable is re-anchored on every load
    embedded_anchor()

    # 7. embedded: volume and subtitle reads for the video window's menu
    embedded_volume()

    # 8. embedded: the frame rate the +-1 frame buttons step by
    embedded_fps()

    # 9. embedded: a paused nudge is an exact seek
    paused_nudge()

    # 10. a film that has never played: paused at a host's position, and
    # at its start for a host - libvlc 3 as measured, then real libvlc
    paused_start()
    real_paused_start()

    # 11. the loop: what a trim shows and where it ends, moved lines, a drive
    # that stalls, what is left alone, commands in order, odd time events
    rate_steps()
    trim_steps()
    rates_taken_late()
    line_moved()
    held_on_its_line()
    not_held()
    commands_in_order()
    odd_events()
    external_loop()
    waking_drive()
    moved_as_a_trim_ends()
    pause_and_sync()
    nudges_at_once()
    busy_program()
    external_first_seek()
    external_old_answer()
    external_left_right()

    # 12. regression tests (A1, A2, S6, edge cases)
    rapid_small_nudges()
    moved_only_as_it_was()
    cancel_and_rate_cleanup()
    external_security_and_keepalive()
    external_handle_kept()
    player_edge_cases()
    print("PLAYERS TEST PASSED")


if __name__ == "__main__":
    main()
