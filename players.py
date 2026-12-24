"""Playback backends.

EmbeddedPlayer -- libvlc rendering into our own window.
ExternalPlayer -- drives the real VLC app through its HTTP interface, which
only seeks in whole seconds: sync_seek fires the seek at the instant the
moving target crosses one.

Both are closed-loop. Measured on libvlc 3 (1080p, frame-accurate ground
truth read off the displayed frames):

- get_time() is a sampled clock: it changes every 250-500 ms and is
  exact only at the instant it changes, so a plain read lags playback by
  ~200 ms typically and up to ~600 ms. PlaybackClock dates each change as
  it arrives and is within ~1 ms.
- A seek stalls playback by an amount no constant can stand for: 75 ms
  on a 1 s GOP, 250 ms on a 10 s GOP, three times that on a busy CPU. So
  every seek is checked once playback has restarted, and what is left is
  removed by a rate trim (1.05x / 0.95x - accurate to ~10 ms, no stall,
  and inaudible since the local copy is muted) rather than another seek.
  The stall guess is learned from those checks.
- Seek-based nudges went the wrong way: a +0.1 s nudge by set_time
  netted about -170 ms, the stale get_time() and the stall together
  outweighing it. Nudges are rate trims now - while playing: a paused
  film is stepped by an exact seek, as it has no stall to allow for.
"""

import base64
import ctypes
import http.client
import json
import math
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

try:
    import vlc
    _IMPORT_ERROR = None
except Exception as e:  # missing libvlc.dll, bitness mismatch, etc.
    vlc = None
    _IMPORT_ERROR = e

EMBED_STALL_GUESS = 0.10    # first guess at a seek's stall; learned after
EXT_CMD_LEAD = 0.12         # fire external seeks this early (http + exec time)
EXT_STALL_GUESS = 0.10
EXT_STATUS_STALE = 2.0      # VLC unheard this long: closed, hung or swamped
# A first play can sit opening its file for a long time with nothing wrong:
# macOS holding the open while it asks whether StreamSync may use the
# film's folder (Downloads, Desktop, Documents, an external drive), a disk
# spinning up, a network share. A sync waits that out, up to START_TIMEOUT,
# and tells its caller after SLOW_START so the status can say why.
START_TIMEOUT = 60.0
SLOW_START = 3.0
TRIM_RATE = 0.05            # trims run at 1 +- this
TRIM_MAX = 0.6              # errors up to this are trimmed; beyond, re-seeked
# Close enough - leave it. A fifth of a film frame: at 20 ms a sync could
# land half a frame out and stay there, and a correction smaller than that
# (the film window's own delay, 13 ms on a 144 Hz screen) was never made.
SETTLE_TOL = 0.008
# A nudge is made whatever its size, down to this: close enough is for where
# a seek lands, not for a move asked for - a sync's own 7.9 ms correction,
# under SETTLE_TOL, left the film where it was.
NUDGE_MIN = 0.001
RATE_SETTLE = 1.3           # libvlc applies a rate change ~1 s late
# A seek's playback is waited for this long before the correction gives
# up. A first sync on a film that has not played - a 48 GB UHD remux, on the
# 2026-11-04 live test - took about 3.4 s to play on from its seek; the old
# 3 s wait gave up first, left the film 3 s behind the stream, and the
# watcher took that for a pause. A wait over SLOW_SEEK is logged.
SEEK_SETTLE = 15.0
SLOW_SEEK = 2.0
CLOCK_EVENTS = 4
EXT_PORT = 9723             # legacy default; ExternalPlayer picks an ephemeral port
EXT_PASSWORD = None         # legacy symbol; ExternalPlayer generates a random secret
# Both are made up once and then kept: the controller hands back the pair
# it saved with the settings (ext_handle checks it). VLC stays open when
# StreamSync closes, and only the same port and password reach it again -
# a new pair every run left that VLC running beside a second one.
_EXT_SECRET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{15,127}")


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _port_free(port):
    """Whether VLC could listen on 127.0.0.1:`port` now."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False


def ext_handle(value):
    """A saved {"port", "password"} for ExternalPlayer if it is one this
    module could have made up, else None: the settings file can be edited
    by hand, and the password goes onto VLC's command line."""
    if not isinstance(value, dict):
        return None
    port, password = value.get("port"), value.get("password")
    if (isinstance(port, int) and not isinstance(port, bool) and 1024 <= port <= 65535
            and isinstance(password, str) and _EXT_SECRET.fullmatch(password)):
        return {"port": port, "password": password}
    return None

if sys.platform == "darwin":
    VLC_EXE_CANDIDATES = [
        "/Applications/VLC.app/Contents/MacOS/VLC",
        os.path.expanduser("~/Applications/VLC.app/Contents/MacOS/VLC"),
    ]
else:
    VLC_EXE_CANDIDATES = [
        r"C:\Program Files\VideoLAN\VLC\vlc.exe",
        r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe",
    ]


class VLCError(RuntimeError):
    pass


class PlaybackClock:
    """Where playback is right now, from a clock that only updates in steps.

    Each observation is a position at the moment it first appeared. Every
    observation can only be late (delivered after the change happened),
    so the tightest of the last few - the one implying the latest
    position - is the estimate, which filters out the occasional event
    delivered 15-200 ms late. Cleared on every seek, pause and rate
    change; a seek's own immediate echo (libvlc reports the target
    before playback has moved) is ignored.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._obs = []
        self._ignore = None
        self.rate = 1.0

    def reset(self, ignore=None, rate=None, skip=0):
        """Forget what was observed. `ignore` drops the one report equal to
        a seek's target; `skip` drops the next n reports, for sources that
        echo a target without saying exactly what it was."""
        with self._lock:
            self._obs = []
            self._ignore = ignore
            self._skip = skip
            if rate is not None:
                self.rate = rate

    def observe(self, pos, at):
        with self._lock:
            if self._ignore is not None and abs(pos - self._ignore) < 0.002:
                self._ignore = None
                return
            if getattr(self, "_skip", 0) > 0:
                self._skip -= 1
                return
            if self._obs and pos <= self._obs[-1][1] + 0.001:
                # not advancing: playback is stalled or restarting, and
                # whatever was seen before it says nothing about now
                self._obs = []
            self._obs.append((at, pos))
            del self._obs[:-CLOCK_EVENTS]

    def count(self):
        with self._lock:
            return len(self._obs)

    def position(self, at=None):
        at = time.perf_counter() if at is None else at
        with self._lock:
            if not self._obs:
                return None
            off = max(p - self.rate * t for t, p in self._obs)
            return off + self.rate * at


class _ClosedLoop:
    """Put playback on a line - "at T at time c, then 1x" - and see that it
    gets there: seek (or trim, if already close), measure once playback
    has settled, trim what is left. One correction runs at a time; a new
    goal or a pause cancels it. Subclasses provide _clk,
    _seek_line(guess, line, gen) and _set_rate(r)."""

    _async_seek = False

    def _init_loop(self, stall_guess):
        self._clk = PlaybackClock()
        self._stall = stall_guess
        self._gen = 0
        self._line = None           # (T, c): belongs at T + (now - c)
        self._working = False
        self._trimming = False
        self._paused_at = None      # where the last paused nudge put playback
        self._loop_lock = threading.Lock()
        self._rate_lock = threading.Lock()

    def _desired(self, at, line=None):
        if line is None:
            line = self._line
        T, c = line
        return T + (at - c)

    def _cancel(self):
        with self._rate_lock:
            with self._loop_lock:
                self._gen += 1
                self._line = None
                self._working = False
                self._paused_at = None
                trimming, self._trimming = self._trimming, False
            if trimming:
                self._set_rate(1.0)

    def goto(self, target, at, exact=False):
        """Playback should be at `target` at perf_counter() time `at`, and
        run at 1x from there. Returns at once; the check runs behind.
        exact (a nudge): get there even from under SETTLE_TOL away."""
        now = time.perf_counter()
        want = target + (now - at)
        with self._rate_lock:
            with self._loop_lock:
                if (not exact and self._working and self._line is not None
                        and abs(self._desired(now) - want) < 0.05):
                    return                # already on its way there
                self._gen += 1
                gen = self._gen
                line = (want, now)
                self._line = line
                self._working = True
                self._paused_at = None
                trimming, self._trimming = self._trimming, False
            if trimming:
                self._set_rate(1.0)
        if trimming:
            cur = None                     # mid-transition: not measurable
        else:
            cur = self._clk.position(now) if self._clk.count() >= 2 else None
        err = None if cur is None else cur - want
        if err is not None and abs(err) <= TRIM_MAX:
            guess, do_seek = None, False
        else:
            guess = self._stall
            if self._async_seek:
                do_seek = True
            else:
                self._seek_line(guess, line, gen)
                do_seek = False
        threading.Thread(target=self._correct,
                         args=(gen, line, guess, err, exact, do_seek),
                         daemon=True).start()

    def settling(self):
        """A goto's corrections are still running: the position is on its
        way to the line, not on it."""
        return self._working

    def heading(self, at):
        """Where the line a goto is still working toward puts playback at
        perf_counter() time `at`, or None when nothing is being corrected.
        A sync or a resume drew that line from where the stream was heard,
        so while the corrections run it says where the stream is, which
        the position on its way there does not."""
        with self._loop_lock:
            if not self._working or self._line is None:
                return None
            return self._desired(at)

    def _current(self, gen):
        return self._gen == gen

    def _wait(self, gen, seconds):
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            if not self._current(gen):
                return False
            time.sleep(min(0.05, max(0.0, end - time.perf_counter())))
        return self._current(gen)

    def _settle(self, gen, timeout=3.0, events=2):
        end = time.perf_counter() + timeout
        while time.perf_counter() < end:
            if not self._current(gen):
                return False
            if self._clk.count() >= events:
                return True
            time.sleep(0.02)
        return False

    def _error(self, line=None):
        now = time.perf_counter()
        pos = self._clk.position(now)
        if pos is None:
            return None
        if line is None:
            with self._loop_lock:
                line = self._line
            if line is None:
                return None
        return pos - self._desired(now, line)

    def _correct(self, gen, line, seek_guess, err, exact=False, do_seek=False):
        try:
            for _ in range(4):
                if do_seek:
                    do_seek = False
                    if not self._current(gen):
                        return
                    self._seek_line(seek_guess, line, gen)
                    if not self._current(gen):
                        return
                if seek_guess is not None:
                    began = time.perf_counter()
                    if not self._settle(gen, timeout=SEEK_SETTLE):
                        return
                    waited = time.perf_counter() - began
                    if waited > SLOW_SEEK:
                        import diagnostics
                        diagnostics.log(f"player: a seek took {waited:.1f} s to play on "
                                        f"(stall guess {self._stall:.2f} s)")
                    err = self._error(line)
                    if err is None:
                        return
                    if abs(err) < 1.5:
                        # landed at guess - stall: learn the stall
                        measured = seek_guess - err
                        self._stall = min(2.0, max(0.0, 0.6 * self._stall
                                                   + 0.4 * measured))
                    seek_guess = None
                # a nudge's first correction is made down to NUDGE_MIN; after
                # it, as for any goto, close enough is SETTLE_TOL
                close, exact = (NUDGE_MIN if exact else SETTLE_TOL), False
                if not self._current(gen) or abs(err) <= close:
                    return
                if abs(err) > TRIM_MAX:
                    seek_guess = self._stall
                    self._seek_line(seek_guess, line, gen)
                    if not self._current(gen):
                        return
                    continue
                # ahead (err > 0): run slow; behind: run fast
                rate = 1.0 - TRIM_RATE if err > 0 else 1.0 + TRIM_RATE
                with self._rate_lock:
                    with self._loop_lock:
                        if not self._current(gen):
                            return
                        self._trimming = True
                    self._set_rate(rate)
                if not self._wait(gen, abs(err) / TRIM_RATE):
                    return                 # cancelled: _cancel reset the rate
                with self._rate_lock:
                    with self._loop_lock:
                        if not self._current(gen):
                            return
                        self._trimming = False
                    self._set_rate(1.0)
                if not self._wait(gen, RATE_SETTLE):
                    return
                self._clk.reset()          # events in the transition are off
                if not self._settle(gen):
                    return
                err = self._error(line)
                if err is None:
                    return
        finally:
            with self._rate_lock:
                with self._loop_lock:
                    reset_rate = self._gen == gen and self._trimming
                    if self._gen == gen:
                        self._working = False
                        self._trimming = False
                if reset_rate:
                    try:
                        self._set_rate(1.0)
                    except Exception:
                        pass

    def nudge(self, delta):
        """Shift playback by `delta` seconds against where it is heading."""
        now = time.perf_counter()
        with self._loop_lock:
            base = self._desired(now) if (self._working and self._line) else None
        if base is None:
            base = self._clk.position(now) if self._clk.count() else self.time()
        if base is not None:
            self.goto(base + delta, now, exact=True)


def _why_no_vlc():
    """The reason this machine cannot load libvlc, in the user's terms.

    Falls back to the raw import error if the probe itself cannot run:
    a vague message still beats a message about the diagnostics."""
    try:
        import diagnostics
        summary = diagnostics.vlc_summary()
        where = diagnostics.log_report("player failed to start")
        return (f"{summary}\n\n"
                f"Full details were written to:\n{where}\n\n"
                f"Details: {_IMPORT_ERROR}")
    except Exception:
        return ("Could not load VLC (libvlc).\n\n"
                "Install VLC from videolan.org (64-bit on Windows, "
                f"matching your Python).\n\nDetails: {_IMPORT_ERROR}")


def _why_no_instance():
    """libvlc is loadable but produced no instance - say what is missing."""
    try:
        import diagnostics
        info = diagnostics.probe_vlc()
        where = diagnostics.log_report("libvlc gave no instance")
        detail = info.get("plugins") or "could not locate VLC's plugins"
        return ("VLC loaded, but would not start.\n\n"
                "This is normally its plugins folder being missing or "
                "unreadable; reinstalling VLC restores it.\n\n"
                f"Plugins: {detail}\n\nFull details: {where}")
    except Exception:
        return "Could not create a VLC instance."


def _tk_nsview(win_id):
    """The NSView behind a Tk widget on macOS, or None.

    Tk's own C library is already loaded into this process the moment
    tkinter is imported, so the symbol is resolved from the process image
    rather than from a guessed dylib path - the path differs between a
    source checkout and a frozen app, and the loaded copy is by
    definition the right one.
    """
    try:
        lib = ctypes.CDLL(None)
        f = lib.TkMacOSXGetRootControl
    except (OSError, AttributeError, TypeError):
        # TypeError: Windows' CDLL cannot open "the process image" at all
        # (it tests the name for path separators, and None has none)
        return None
    f.restype = ctypes.c_void_p
    f.argtypes = [ctypes.c_void_p]
    try:
        return f(win_id)
    except Exception:
        return None


class EmbeddedPlayer(_ClosedLoop):
    def __init__(self, hwnd=None):
        """hwnd: Tk window handle to render into (Windows). On macOS pass
        None and call attach_tk() with a Tk widget id once one exists.

        The first Mac field test shipped on the assumption that with no
        drawable libvlc "opens its own video window". It does not: the
        macOS vout needs an NSView it can render into, and without one
        playback runs - audio, position, a successful sync - while no
        window ever appears. python-vlc's own Tk example embeds via
        TkMacOSXGetRootControl for exactly this reason, and attach_tk
        below is that technique."""
        if vlc is None:
            # "Install VLC from videolan.org" was the whole message here,
            # which is wrong advice for every cause except the one where
            # VLC is genuinely absent - and it reads the same when VLC is
            # installed but built for the other processor. Ask what is
            # actually on this machine and say that instead.
            raise VLCError(_why_no_vlc())
        self.instance = vlc.Instance("--no-video-title-show", "--quiet")
        if self.instance is None:
            # libvlc loaded but would not start. Nearly always its plugin
            # directory: the library alone cannot decode anything, and it
            # reports that by handing back a null instance rather than by
            # saying so.
            raise VLCError(_why_no_instance())
        self.mp = self.instance.media_player_new()
        self._init_loop(EMBED_STALL_GUESS)
        self._watch_time()
        self.embedded = False
        self._muted = None              # what set_mute() last said, if anything
        # the drawable, kept so load() can hand it back to libvlc
        self.hwnd = self.nsview = None
        if hwnd is not None:
            self.hwnd = int(hwnd)
            self.mp.set_hwnd(self.hwnd)
            # let Tk keep mouse/keyboard events, not the VLC child window
            self.mp.video_set_mouse_input(False)
            self.mp.video_set_key_input(False)
            self.embedded = True
        self.has_media = False

    def _watch_time(self):
        """Feed libvlc's own "time changed" events to the clock, dated the
        moment they arrive - far tighter than polling get_time()."""
        def changed(event):
            ms = event.u.new_time
            if ms > 0:
                self._clk.observe(ms / 1000.0, time.perf_counter())
        self._on_time = changed        # keep a reference: libvlc holds none
        self.mp.event_manager().event_attach(
            vlc.EventType.MediaPlayerTimeChanged, changed)

    @classmethod
    def _around(cls, instance, mp):
        """A player around an existing libvlc instance and media player -
        how tests (and the timing harness) supply their own."""
        self = cls.__new__(cls)
        self.instance, self.mp = instance, mp
        self._init_loop(EMBED_STALL_GUESS)
        self._watch_time()
        self.embedded = False
        self._muted = None
        self.hwnd = self.nsview = None
        self.has_media = False
        return self

    def _seek_line(self, guess, line=None, gen=None):
        if gen is not None and not self._current(gen):
            return
        if line is None:
            with self._loop_lock:
                line = self._line
            if line is None:
                return
        t = max(0.0, self._desired(time.perf_counter(), line) + guess)
        ms = int(round(t * 1000))
        self._clk.reset(ignore=ms / 1000.0)
        self.mp.set_time(ms)

    def _set_rate(self, rate):
        self._clk.reset(rate=rate)
        self.mp.set_rate(rate)

    def attach_tk(self, win_id):
        """Render into the Tk widget with this winfo_id() (macOS).

        Must happen before playback starts; safe to call once, cheap to
        skip. Returns whether embedding actually took, because the
        fallback - libvlc with no drawable - plays sound to an invisible
        player, and the caller should say so rather than let anyone
        watch a black nothing and doubt their film.
        """
        if self.embedded:
            return True
        # No platform gate: off macOS the symbol simply does not exist
        # and _tk_nsview says None, which is also the honest answer.
        view = _tk_nsview(int(win_id))
        if not view:
            return False
        self.mp.set_nsobject(view)
        # Mouse input on, key input off: the one setting both Mac probes
        # agree on. Clicks, double-clicks, right-clicks, the wheel, Space
        # and F all reach Tk, and libvlc acts on none of them. (Windows
        # keeps both off: with mouse input off its vout is created
        # disabled and clicks fall through to our frame - see
        # test_videomouse.vout_hits.)
        self.mp.video_set_mouse_input(True)
        self.mp.video_set_key_input(False)
        self.nsview = view
        self.embedded = True
        return True

    def load(self, path):
        media = self.instance.media_new(path)
        if media is None:
            raise VLCError(f"VLC could not open {path}.")
        self._cancel()
        self._clk.reset()
        self.mp.set_media(media)
        # A guard, and an idempotent one: hand libvlc our drawable again
        # and turn its own fullscreen off. libvlc keeps both across
        # set_media already (checked on 3.0.23: get_hwnd() and
        # get_fullscreen() survive it), and nothing of ours sets its
        # fullscreen once a drawable is set, so this re-writes values it
        # holds. It answers a Windows field report - VLC's D3D11 output
        # detached into a top-level window of its own - but is not shown
        # to bring back a vout that has already gone; that needs a playing
        # video on real Windows VLC to check.
        if self.hwnd is not None:
            self.mp.set_hwnd(self.hwnd)
            self.mp.set_fullscreen(False)
        elif self.nsview is not None:
            self.mp.set_nsobject(self.nsview)
            self.mp.set_fullscreen(False)
        self._paused_at = None      # a new film: no paused step to go on from
        self.has_media = True

    def ensure_playing(self, timeout=START_TIMEOUT, waiting=None):
        """Start playback if it is not running, and wait until it runs.

        It waits while libvlc is still opening the film, not a fixed few
        seconds. A first play once sat 58 s in Opening while macOS asked
        whether StreamSync could open the film's Downloads folder; the old
        6 s limit failed that sync, and the film then started anyway, from
        0:00 and out of sync. A film that will not play ends the wait at
        once. waiting() is called once the wait passes SLOW_START, so the
        caller can say what it is waiting for.
        """
        if not self.has_media:
            raise VLCError("No video file loaded.")
        if not self.mp.is_playing():
            self._clk.reset()
            self._restartable()
            if self.mp.play() == -1:
                raise VLCError("VLC could not start playing the film - is it "
                               "still where it was? Open it again to check.")
        began = time.perf_counter()
        told = moved = False
        while True:
            if self.mp.is_playing() and self.mp.get_time() >= 0:
                return
            waited = time.perf_counter() - began
            if vlc is not None:
                # A film that cannot be played - gone, or not a film - ends
                # within a few hundredths of a second, as Ended rather than
                # Error. But a film that had played to its end reads Ended
                # for a moment after play() too: a stop only counts once
                # the player has moved since, or once it has lasted.
                # Stopped, by contrast, can read for a while after the
                # stop-then-play of _restartable while the open is held: it
                # counts only once the player has moved (someone stopped it).
                state = self.mp.get_state()
                if state in (vlc.State.Opening, vlc.State.Buffering,
                             vlc.State.Playing, vlc.State.Paused):
                    moved = True
                elif state in (vlc.State.Ended, vlc.State.Error) and \
                        (moved or waited > 1.0):
                    raise VLCError("VLC could not play the film - is it "
                                   "still where it was? Open it again to "
                                   "check.")
                elif state == vlc.State.Stopped and moved:
                    raise VLCError("Playback was stopped before the film "
                                   "started.")
            if waiting is not None and not told and waited >= SLOW_START:
                told = True
                waiting()
            if waited >= timeout:
                raise VLCError(
                    f"VLC was still opening the film after {timeout:.0f} s. "
                    "If macOS is asking whether StreamSync may open the "
                    "film's folder, allow it; if the film is on an external "
                    "or network drive, check it is connected. Then sync again.")
            time.sleep(0.05)

    def _restartable(self):
        """libvlc 3 ignores play() on a player that has ended (or failed):
        it stays Ended. Stopped, it plays again - measured on 3.0.23,
        playing 0.02 s after play()."""
        if vlc is not None and self.mp.get_state() in (vlc.State.Ended,
                                                       vlc.State.Error):
            self.mp.stop()

    def sync_seek(self, match_t, t0_perf, offset, waiting=None):
        """Line playback up with a stream moment captured at t0_perf: the
        film belongs at match_t + offset then, and 1x from there. However
        long playback took to start, the line is drawn from t0_perf, so a
        slow start costs no accuracy."""
        self.ensure_playing(waiting=waiting)
        self.goto(match_t + offset, t0_perf)

    def pause_at(self, seconds, waiting=None):
        """Paused at `seconds`, whatever the film was doing: how a viewer
        follows a paused host.

        libvlc 3 ignores a seek until the film has played, so a viewer
        whose film had never played sat at 0:00 for a paused host, and
        for every jump it made while paused, until the host played. A film
        that has not played, or has stopped or ended, is first started and
        paused as soon as it plays (_prime). That waits for a film slow to
        open, as a sync does, and a film that will not play raises
        VLCError."""
        if not self.has_media:
            raise VLCError("No video file loaded.")
        if vlc is not None and self.mp.get_state() not in (vlc.State.Playing,
                                                            vlc.State.Paused):
            self._prime(waiting)
        self.pause()
        self.seek(seconds)

    def _prime(self, waiting=None):
        """Start the film and pause it as soon as it plays, muted meanwhile.

        A paused libvlc 3 player takes a seek and shows its frame (checked
        on 3.0.23, a never-played film paused at 37.3 s and played on from
        there); one that has not played takes neither. It plays for about
        a tenth of a second first. The user's own mute is put back once it
        has paused, so nothing of that is heard - or once it has failed to
        start."""
        before = self.mp.audio_get_mute()
        self.mp.audio_set_mute(True)
        try:
            self.ensure_playing(waiting=waiting)
            self.mp.set_pause(1)
            # set_pause takes effect a few hundredths of a second later
            end = time.perf_counter() + 1.0
            while (self.mp.get_state() != vlc.State.Paused
                   and time.perf_counter() < end):
                time.sleep(0.01)
        finally:
            muted = self._muted if self._muted is not None else before == 1
            self.mp.audio_set_mute(muted)

    def nudge(self, delta):
        """Shift playback by `delta` seconds. Playing: the closed loop's
        trim or seek, as before. Paused: an exact seek from where the last
        paused step put it. The loop's seek adds the learned stall guess
        (0.1 s, learned up to 2 s), which suits a playing film and not a
        paused one: a one-frame step back landed 0.06 s *ahead*, and the
        offset no longer said where the picture was."""
        if self.mp.is_playing():
            return super().nudge(delta)
        base = self._paused_at
        if base is None:
            base = self.time()
        if base is None:
            return                      # never started: nothing to step
        target = max(0.0, base + delta)
        # seek() cancels the loop, which clears _paused_at, so it is set
        # after: quick presses step on from here, not from a get_time()
        # that has not caught up with the last one
        self.seek(target)
        self._paused_at = target

    def toggle_pause(self):
        if not self.has_media:
            return
        self._cancel()
        self._clk.reset()
        state = self.mp.get_state()
        if state in (vlc.State.Ended, vlc.State.Error, vlc.State.Stopped,
                     vlc.State.NothingSpecial):
            self._restartable()
            if self._muted is not None:
                self.mp.audio_set_mute(self._muted)
            self.mp.play()
        else:
            self.mp.pause()

    def pause(self):
        self._cancel()
        if self.mp.is_playing():
            self._clk.reset()
            self.mp.set_pause(1)

    def seek(self, seconds):
        self._cancel()
        ms = max(0, int(round(seconds * 1000)))
        self._clk.reset(ignore=ms / 1000.0)
        self.mp.set_time(ms)

    def time(self):
        if self.mp.is_playing() and self._clk.count():
            return self._clk.position()
        t = self.mp.get_time()
        return None if t is None or t < 0 else t / 1000.0

    def clock(self):
        """(position, perf_counter when it was true) while playing and
        measurable, else None - a position is only useful for timing if
        it is dated, and only trustworthy once the clock has settled."""
        if not self.mp.is_playing() or self._clk.count() < 2 or self._trimming:
            return None
        now = time.perf_counter()
        return self._clk.position(now), now

    def clock_state(self):
        """(position, playing, perf_counter) for a watch-party host.

        A film that is loaded and has not played, or was stopped, is at
        its start: libvlc gives no time for it until it plays, and a host
        whose film had not played sent viewers nothing until its first
        Play. Anything else libvlc cannot place stays None."""
        now = time.perf_counter()
        playing = self.is_playing()
        pos = self._clk.position(now) if playing and self._clk.count() else None
        if pos is None:
            pos = self.time()
        if pos is None and self._at_start():
            pos = 0.0
        return pos, playing, now

    def _at_start(self):
        """A film is loaded and libvlc has not started it - it has never
        played, or was stopped: it plays from its start, and takes no seek
        until it does."""
        return (self.has_media and vlc is not None
                and self.mp.get_state() in (vlc.State.NothingSpecial,
                                            vlc.State.Stopped))

    def length(self):
        n = self.mp.get_length()
        return None if n is None or n <= 0 else n / 1000.0

    def fps(self):
        """The film's frame rate, or None while libvlc cannot say.

        libvlc reports 0 until a picture is out. The video track's own
        structs are not read: they differ between python-vlc versions
        (3.0.21203 flattens the `u` union)."""
        try:
            f = float(self.mp.get_fps() or 0)
        except Exception:
            return None
        return f if f > 0 else None

    def set_mute(self, mute):
        self._muted = bool(mute)        # put back after _prime's own mute
        self.mp.audio_set_mute(self._muted)

    def volume(self):
        """Player volume 0-125, or None before audio output exists."""
        v = self.mp.audio_get_volume()
        return int(v) if v >= 0 else None

    def set_volume(self, v):
        self.mp.audio_set_volume(max(0, min(125, int(v))))

    # NOTE: do not add a marquee/OSD helper here. libvlc's marquee calls
    # block until the vout window makes progress; when that window is
    # hosted by the caller's own UI thread (set_hwnd from Tk), the call
    # deadlocks the whole UI. Draw overlays with the toolkit instead.

    def set_fullscreen(self, flag):
        """Fullscreen for a libvlc-owned video window. Returns whether it
        did anything.

        Once a drawable is set the window is ours, not libvlc's, and
        whoever owns it has to resize it: on macOS libvlc accepts the
        call, reports the new state and changes nothing, and on Windows
        it would move the picture out of our window into one of libvlc's
        own. So the call is not made."""
        if self.hwnd is not None or self.nsview is not None:
            return False
        self.mp.set_fullscreen(bool(flag))
        return True

    def is_playing(self):
        return bool(self.mp.is_playing())

    def stop(self):
        self._cancel()
        self.mp.stop()

    # --- subtitles (embedded only; external mode uses VLC's own menu) ---

    def subtitle_tracks(self):
        try:
            descs = self.mp.video_get_spu_description() or []
        except Exception:
            return []
        out = []
        for tid, name in descs:
            if isinstance(name, bytes):
                name = name.decode("utf-8", "replace")
            out.append((int(tid), str(name)))
        return out

    def set_subtitle(self, track_id):
        self.mp.video_set_spu(int(track_id))

    def current_subtitle(self):
        try:
            return int(self.mp.video_get_spu())
        except Exception:
            return -1

    def add_subtitle_file(self, path):
        uri = Path(path).absolute().as_uri()
        self.mp.add_slave(vlc.MediaSlaveType.subtitle, uri, True)


class ExternalPlayer(_ClosedLoop):
    """Controls a real VLC window via its built-in HTTP interface.

    The interface reports time and length in whole seconds, so position is
    `position` (a full-precision fraction) times the file's duration as
    ffmpeg measures it. A poller watches for that value to change - like
    get_time() it only moves every few hundred ms - and feeds the changes
    to the same PlaybackClock the embedded player uses.

    time(), length() and is_playing() answer from what the poller last
    heard: the window reads them on the Tk thread every 700 ms, and a
    request of their own there would freeze it for as long as a slow or
    hung VLC took to answer.
    """

    POLL = 0.05
    _async_seek = True

    def __init__(self, exe=None, port=None, password=None):
        self.exe = exe or self._find_vlc()
        self.port = _free_port() if port is None else port
        self.password = secrets.token_hex(16) if password is None else password
        self.proc = None
        self.has_media = False
        self.duration = None
        self._playing = False
        self._heard = (None, float("-inf"))   # (status, when) the poller got
        self._auth = "Basic " + base64.b64encode(
            (":" + self.password).encode()).decode()
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._load_lock = threading.Lock()
        self._init_loop(EXT_STALL_GUESS)
        self._poller = None
        self._stop_poll = threading.Event()

    @staticmethod
    def _find_vlc():
        try:
            import depcheck
            dll = depcheck.vlc_dll_path()
            if dll:
                p = Path(dll)
                exe = (p.parent.parent / "VLC") if sys.platform == "darwin" else (p.parent / "vlc.exe")
                if exe.is_file():
                    return str(exe)
        except Exception:
            pass
        for p in VLC_EXE_CANDIDATES:
            if Path(p).is_file():
                return p
        name = "VLC.app" if sys.platform == "darwin" else "vlc.exe"
        raise VLCError(f"Could not find {name} - install VLC from videolan.org.")

    def _request(self, params=None, timeout=2.0):
        url = f"http://127.0.0.1:{self.port}/requests/status.json"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"Authorization": self._auth})
        with self._opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    def _cmd(self, command, val=None, key="val"):
        params = {"command": command}
        if val is not None:
            params[key] = val
        return self._request(params)

    def _alive(self):
        try:
            self._request(timeout=0.6)
            return True
        except Exception:
            return False

    def _reap_proc(self):
        p = self.proc
        if p is None:
            return
        poll = getattr(p, "poll", None)
        if poll is not None and poll() is not None:
            try:
                if hasattr(p, "wait"):
                    p.wait(timeout=0.1)
            except Exception:
                pass
            self.proc = None

    def load(self, path):
        # Native separators: VLC on Windows silently ignores a forward-slash
        # path - empty playlist, state "stopped", no error - on both the
        # command line and in_play, and Tk's file dialog hands paths back
        # with forward slashes. The identical backslash path plays fine.
        # No-op on macOS.
        path = str(Path(path))
        self._cancel()
        self._clk.reset()
        try:
            from matcher import probe
            duration = probe(path)[0]
        except Exception:
            duration = None
        with self._load_lock:
            self._reap_proc()
            if self._alive():
                # in_play takes the MRL as `input=`; `val=` is silently ignored
                # and the film already playing carries on
                self._cmd("in_play", path, key="input")
            else:
                if not _port_free(self.port):
                    # something else has the port - another program, or a
                    # VLC this password does not open: VLC could not listen
                    # there, and would be given up on after 12 s
                    self.port = _free_port()
                argv = [
                    self.exe, "--extraintf", "http",
                    "--http-host", "127.0.0.1",
                    "--http-port", str(self.port),
                    "--http-password", self.password,
                    "--no-video-title-show",
                ]
                if sys.platform != "darwin":
                    # Cocoa VLC has no one-instance option and treats an
                    # unknown option as fatal: it would exit before the HTTP
                    # interface ever came up. (Not needed there anyway: the
                    # binary is exec'd directly, so Launch Services never
                    # hands the file to a running copy.)
                    argv.append("--no-one-instance")
                argv.append(path)
                proc = subprocess.Popen(argv)
                self.proc = proc
                deadline = time.perf_counter() + 12.0
                while time.perf_counter() < deadline:
                    if self._alive():
                        break
                    poll = getattr(proc, "poll", None)
                    if poll is not None and poll() is not None:
                        self._reap_proc()
                        raise VLCError("External VLC exited before its HTTP "
                                       "interface came up.")
                    time.sleep(0.25)
                else:
                    try:
                        if hasattr(proc, "terminate"):
                            proc.terminate()
                        if hasattr(proc, "wait"):
                            proc.wait(timeout=3.0)
                    except Exception:
                        try:
                            if hasattr(proc, "kill"):
                                proc.kill()
                            if hasattr(proc, "wait"):
                                proc.wait(timeout=2.0)
                        except Exception:
                            pass
                    if self.proc is proc:
                        self.proc = None
                    raise VLCError("External VLC did not come up with its HTTP "
                                   "interface enabled.")
            # Only once VLC has accepted the new film (in_play returned, or the
            # spawned VLC answered): the poller turns its position fraction
            # into seconds with this, and the new film's length over the old
            # film's playback is a wrong clock for everything reading it.
            # Accepted is not yet switched - VLC changes film on its own thread
            # after in_play, so for a moment its status can still show the old
            # one, scaled by this. That window is left open.
            self.duration = duration
            self.has_media = True
            self._clk.reset()
            self._paused_at = None
            if self._poller is None or not self._poller.is_alive():
                self._stop_poll.clear()
                self._poller = threading.Thread(target=self._poll, daemon=True)
                self._poller.start()

    def _poll_status(self, conn, timeout=0.5):
        """Fetch status.json over a persistent HTTP/1.1 keep-alive connection,
        falling back to self._request when tests override it."""
        if "_request" in self.__dict__:
            return self._status(timeout=timeout), None
        headers = {"Authorization": self._auth, "Connection": "keep-alive"}
        for attempt in range(2):
            reused = conn is not None
            try:
                if conn is None:
                    conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
                conn.request("GET", "/requests/status.json", headers=headers)
                resp = conn.getresponse()
                body = resp.read()
                if resp.status != 200:
                    conn.close()
                    return None, None
                if resp.will_close:
                    conn.close()
                    conn = None
                return json.loads(body.decode("utf-8", "replace")), conn
            except Exception:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
                if not reused:
                    return None, None
        return None, None

    def _poll(self):
        last = None
        conn = None
        try:
            while not self._stop_poll.is_set():
                before = time.perf_counter()
                st, conn = self._poll_status(conn, timeout=0.5)
                after = time.perf_counter()
                if st:
                    self._heard = (st, after)
                    self._playing = st.get("state") == "playing"
                    if self._playing:
                        self._paused_at = None
                    pos = self._position(st)
                    if self._playing and pos is not None and pos != last:
                        self._clk.observe(pos, (before + after) / 2)
                    last = pos
                elif after - self._heard[1] > EXT_STATUS_STALE:
                    # not known to be playing any more, so its clock is not
                    # one to run on: time() would count up a closed VLC
                    self._playing = False
                self._stop_poll.wait(self.POLL)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _status(self, timeout=1.0):
        try:
            return self._request(timeout=timeout)
        except Exception:
            return None

    def _latest(self):
        """VLC's status as the poller last heard it, None if the poller is not
        running or has not heard VLC lately (never blocks the caller on HTTP)."""
        if self._poller is None or not self._poller.is_alive():
            return None
        st, at = self._heard
        if time.perf_counter() - at > EXT_STATUS_STALE:
            return None
        return st

    def ensure_playing(self, timeout=8.0, waiting=None):
        if not self.has_media:
            raise VLCError("No video file loaded in external VLC.")
        deadline = time.perf_counter() + timeout
        slow = time.perf_counter() + SLOW_START
        while time.perf_counter() < deadline:
            if waiting is not None and time.perf_counter() >= slow:
                waiting()
                waiting = None
            st = self._status()
            if st and st.get("state") == "playing":
                return
            if st and st.get("state") in ("paused", "stopped"):
                try:
                    self._clk.reset()
                    self._cmd("pl_forceresume")
                    if st.get("state") == "stopped":
                        self._cmd("pl_play")
                except Exception:
                    pass
            time.sleep(0.2)
        raise VLCError("External VLC did not start playing in time.")

    def sync_seek(self, match_t, t0_perf, offset, waiting=None):
        self.ensure_playing(waiting=waiting)
        self.goto(match_t + offset, t0_perf)

    def pause_at(self, seconds, waiting=None):
        """Paused at `seconds`. The VLC app plays a film as it opens it, so
        there is no unplayed film to start first (EmbeddedPlayer._prime)."""
        self.pause()
        self.seek(seconds)

    def _seek_line(self, guess, line=None, gen=None):
        """HTTP seeks are whole-second only: pick the next whole second the
        line will reach and fire the seek at exactly that wall moment."""
        if line is None:
            with self._loop_lock:
                line = self._line
            if line is None:
                return

        def target():
            return self._desired(time.perf_counter(), line) + guess

        t0 = target()
        if t0 <= 0.0:
            n = 0
        else:
            n = math.floor(t0) + 1
            if n - t0 < 0.35:  # too tight to schedule reliably
                n += 1
            while True:
                if gen is not None and not self._current(gen):
                    return
                d = (n - EXT_CMD_LEAD) - target()
                if d <= 0:
                    break
                time.sleep(min(d, 0.05))
        if gen is not None and not self._current(gen):
            return
        self._clk.reset(skip=1)          # the status echoes the target first
        try:
            self._cmd("seek", str(int(max(0, n))))
        except Exception:
            pass

    def _set_rate(self, rate):
        self._clk.reset(rate=rate)
        try:
            self._cmd("rate", f"{rate:.3f}")
        except Exception:
            pass

    def toggle_pause(self):
        self._cancel()
        self._clk.reset()
        try:
            self._cmd("pl_pause")
        except Exception:
            pass

    def pause(self):
        self._cancel()
        self._clk.reset()
        try:
            self._cmd("pl_forcepause")
        except Exception:
            pass

    def nudge(self, delta):
        """Shift playback by `delta` seconds. Playing: closed-loop trim or
        seek; paused: direct non-loop seek so paused nudges never wait on a
        whole-second tick or leave settling() stuck."""
        if self.is_playing():
            return super().nudge(delta)
        base = self._paused_at
        if base is None:
            base = self.time()
        if base is None:
            return
        target = max(0.0, base + delta)
        self.seek(target)
        self._paused_at = target

    def seek(self, seconds):
        self._cancel()
        self._clk.reset(skip=1)
        try:
            self._cmd("seek", str(max(0, int(round(seconds)))))
        except Exception:
            pass

    def time(self):
        if self._playing and self._clk.count():
            return self._clk.position()
        return self._position(self._latest())

    def _position(self, st):
        if not st:
            return None
        pos = st.get("position")
        if self.duration and isinstance(pos, (int, float)) and pos > 0:
            return float(pos) * self.duration
        length = st.get("length") or 0
        if length > 0 and isinstance(pos, (int, float)) and pos > 0:
            return float(pos) * float(length)  # whole-second length: rough
        t = st.get("time")
        return float(t) if isinstance(t, (int, float)) and t >= 0 else None

    def clock(self):
        """(position, perf_counter when it was true) while playing."""
        if not self._playing or self._clk.count() < 2 or self._trimming:
            return None
        now = time.perf_counter()
        return self._clk.position(now), now

    def clock_state(self):
        now = time.perf_counter()
        if self._playing and self._clk.count():
            return self._clk.position(now), True, now
        st = self._latest()
        return self._position(st), bool(st and st.get("state") == "playing"), now

    def length(self):
        if self.duration:
            return self.duration
        st = self._latest()
        if st and (st.get("length") or 0) > 0:
            return float(st["length"])
        return None

    def set_mute(self, mute):
        try:
            self._cmd("volume", "0" if mute else "256")
        except Exception:
            pass

    def is_playing(self):
        st = self._latest()
        return bool(st and st.get("state") == "playing")

    def fullscreen_toggle(self):
        try:
            self._cmd("fullscreen")
        except Exception:
            pass

    def stop(self):
        # leave the user's VLC window alone on app close
        self._cancel()
        self._stop_poll.set()
