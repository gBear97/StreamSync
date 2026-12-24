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
  removed by a rate trim (no stall, and inaudible since the local copy is
  muted) rather than another seek. The stall guess is learned from those
  checks.
- A rate change shows in the picture 0.95 s late and all at once, as a
  jump of the change times 0.95 s: a trim at a flat 5% jumped 47 ms, and
  47 ms back. Trims climb and fall in steps of 0.5% now: no jump in them
  over 15 ms from an MKV, 17-27 from an MP4, where several steps reach the
  picture together. libvlc's own clock is on the new line at once, so a
  film being trimmed is always known to be somewhere (_here).
- Seek-based nudges went the wrong way: a +0.1 s nudge by set_time
  netted about -170 ms, the stale get_time() and the stall together
  outweighing it. Nudges are rate trims now - while playing: a paused
  film is stepped by an exact seek, as it has no stall to allow for.
- A drive that stops answering for longer than libvlc has read ahead
  leaves the film behind for good. The line it belongs on is held, and
  the film brought back to it (_keep).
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
EXT_ANSWER = 0.02           # VLC reads its position at most this long before it answers
EXT_STATUS_STALE = 2.0      # VLC unheard this long: closed, hung or swamped
EXT_BACK = 0.5              # its position back by this much: seeked, a stall only stops it
# A first play can sit opening its file for a long time with nothing wrong:
# macOS holding the open while it asks whether StreamSync may use the
# film's folder (Downloads, Desktop, Documents, an external drive), a disk
# spinning up, a network share. A sync waits that out, up to START_TIMEOUT,
# and tells its caller after SLOW_START so the status can say why.
START_TIMEOUT = 60.0
SLOW_START = 3.0
# A trim's speed is stepped up to a size that fits the error and down again,
# each step a jump of 0.95 s times its height in the picture (_trim). At 0.5%
# every 0.05 s no jump measured over 15 ms from an MKV, 5-8 of it the
# measurement's; 1% steps gave 20-30, 2% steps 35 and late frames. (An MP4's
# picture takes them about 0.25 s at a time: 17-27 ms, under one frame of it.)
TRIM_STEP = 0.005
TRIM_TICK = 0.05
TRIM_RATE = 0.06            # the most a trim runs off 1x,
TRIM_SIZED = 0.6            # ...and the error over this many seconds, if less:
TRIM_SLOWEST = 0.004        # a 10 ms trim at 5% put the picture 25 ms past the line
TRIM_LAST = 0.2             # at least this long at the slowest, to end on
TRIM_DONE = 0.0003          # reckoned this near, a trim is over
TRIM_MAX = 0.35             # a playing film is trimmed this far; beyond, seeked
# ...and one that a seek has just put this far off (its picture has jumped
# already) is seeked once more: from 0.15 s that is the quicker, 3.9 s to
# settle in the middle case against 4.7 on a 10 s GOP. It mostly lands nearer,
# 50 ms off in the middle case against 110, going by the stall the first one
# met (_correct says when it does not).
SEEK_AGAIN = 0.15
EASE_MAX = 0.6              # ...but ease() never seeks: up to this
# Close enough - leave it. At 8 ms the landings inside it stayed where they
# fell (sd 4.9 ms, up to 8.0).
SETTLE_TOL = 0.002
# A nudge is made whatever its size, down to this: close enough is for where
# a seek lands, not for a move asked for.
NUDGE_MIN = 0.001
SAME_LINE = 0.002           # a sync this near the one still settling is the same one
EASE_BAND = 0.02            # a trim this small is an easing(): in step all along
PASSES = 4                  # trims in a row before the rest is left to _keep
# Seeks in a row, likewise; past PASSES of them anything within EASE_MAX is
# trimmed. Stopped after four, 2 syncs of 38 on a clip of varying frame rate
# ended 0.5 s off, and every one on a drive waking up slowly 2 s off.
SEEKS = 8
RATE_SETTLE = 1.0           # the picture shows a rate change 0.95 s late (sd 0.05)
HOLD_EVERY = 1.0            # s between looks that the film is still on its line
HOLD_TOL = 0.008            # out by more on two of them, it is brought back
HOLD_FAR = 15.0             # further is not a drive's stall (8 s of one: 3.9 s): let go
HOLD_SEEK_EVERY = 20.0      # s between such seeks: they are reads too, on a slow drive
HOLD_LATE = 0.05            # ...plus what this program's own threads run late by, up to this
# A seek's playback is waited for this long before the correction gives
# up. A first sync on a film that has not played - a 48 GB UHD remux, on the
# 2026-11-04 live test - took about 3.4 s to play on from its seek; the old
# 3 s wait gave up first, left the film 3 s behind the stream, and the
# watcher took that for a pause. A wait over SLOW_SEEK is logged.
SEEK_SETTLE = 15.0
SLOW_SEEK = 2.0
CLOCK_EVENTS = 4
CLOCK_SAME = 0.02           # an event not advancing, yet this near the estimate: a repeat
CLOCK_BEHIND = 0.4          # an event this far behind it: playback stalled (late ones: 0.2)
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

    An event that does not advance used to clear it too, as a stall. On
    three real nights the film's clock was then unreadable on 18-40% of the
    checks, the film playing on all the while. Of the clips made to look for
    such events only one kind has them: an MKV whose playing sound ends
    before its picture. libvlc's time stands still from there, the film
    playing on, and nothing here can tell where it is. Whether that was it on
    those nights is not known, so they are counted (tally), and one alone is
    passed over: only two running, or one far behind the estimate, say that
    playback stopped.
    """

    def __init__(self, keep=CLOCK_EVENTS):
        self._lock = threading.Lock()
        self._keep = keep
        self._obs = []
        self._ignore = None
        self._skip = 0
        self._after = float("-inf")
        self._odd = 0               # events not advancing, running
        self.rate = 1.0
        self._tally = self._no_events()

    @staticmethod
    def _no_events():
        return {"events": 0, "repeats": 0, "behind": 0, "cleared": 0, "worst": 0.0}

    def reset(self, ignore=None, rate=None, skip=0, after=None):
        """Forget what was observed. `ignore` drops the one report equal to
        a seek's target; `skip` drops the next n reports, for sources that
        echo a target without saying exactly what it was. Reports asked for
        before `after` are of before it, and are no reports: not dropped in
        the place of one that `skip` is for."""
        with self._lock:
            self._obs = []
            self._ignore = ignore
            self._skip = skip
            if after is not None:
                self._after = after
            self._odd = 0
            if rate is not None:
                self.rate = rate

    def _estimate(self, at):
        return max(p - self.rate * t for t, p in self._obs) + self.rate * at

    def observe(self, pos, at, asked=None):
        """Playback was seen at `pos` at `at`; `asked`: when it was asked for,
        by a source that has to ask. False if that was too early to count."""
        with self._lock:
            if asked is not None and asked < self._after:
                return False
            if self._ignore is not None and abs(pos - self._ignore) < 0.002:
                self._ignore = None
                return
            if self._skip > 0:
                self._skip -= 1
                return
            self._tally["events"] += 1
            if self._obs:
                behind = self._estimate(at) - pos
                still = pos <= self._obs[-1][1] + 0.001
                if still and behind < CLOCK_SAME:
                    # the last event over again, at once: true, and no news
                    self._tally["repeats"] += 1
                    return
                if still:
                    self._odd += 1
                    self._tally["behind"] += 1
                    self._tally["worst"] = max(self._tally["worst"], behind)
                else:
                    self._odd = 0
                if behind > CLOCK_BEHIND or self._odd >= 2:
                    # playback stalled or was restarted, and whatever was
                    # seen before says nothing about now
                    self._obs = []
                    self._odd = 0
                    self._tally["cleared"] += 1
                elif still:
                    return
            self._obs.append((at, pos))
            del self._obs[:-self._keep]

    def count(self):
        with self._lock:
            return len(self._obs)

    def position(self, at=None):
        at = time.perf_counter() if at is None else at
        with self._lock:
            return self._estimate(at) if self._obs else None

    def tally(self):
        """What came in since this was last asked: events, how many repeated
        the one before or fell behind the estimate without advancing (and
        the worst of those, in seconds), and how often that cleared it."""
        with self._lock:
            got, self._tally = self._tally, self._no_events()
        return got


def _vlc_rate(speed):
    """The rate libvlc 3 will really run at when asked for `speed` off 1x
    (+0.02 is 2% fast). It keeps a rate as the whole number 1000/rate, so
    only steps of about 0.1% exist."""
    return 1000.0 / int(round(1000.0 / (1.0 + speed)))


def _ask_rate(rate):
    """What to ask libvlc for to get `rate`, one of _vlc_rate's: its whole
    number is cut off, not rounded, so a rate a hair under a step is played
    at the next one (0.9999 asked, 0.999 played). Asked a little inside."""
    return 1.0 if rate == 1.0 else 1000.0 / (round(1000.0 / rate) + 0.02)


def _trim_speed(left, speed, cap, step, tick):
    """How far off 1x to run for the next `tick` seconds of a trim, with
    `left` seconds still to go (+ to run ahead) and `speed` the rate now.

    Up by a `step` a tick to `cap`, held, and down again so that the last
    step comes as `left` runs out; TRIM_LAST at the slowest closes it. Also
    from a trim already running, either way: its line may have moved."""
    way = 1.0 if left > 0 else -1.0
    now = speed * way
    # the speed from which steps down cover what is left: step*tick*(1+2+..n)
    far = max(0.0, abs(left) - TRIM_SLOWEST * TRIM_LAST)
    brake = step * (math.sqrt(0.25 + 2.0 * far / (step * tick)) - 0.5)
    want = min(cap, now + step, max(brake, TRIM_SLOWEST))
    return way * max(want, now - step)


class _ClosedLoop:
    """Put playback on a line - "at T at time c, then 1x" - see that it gets
    there, and keep it there: seek (or trim, if already close), measure once
    playback has settled, trim what is left; then look once a second that
    the film is still on it. Subclasses provide _clk, _seek_line(guess, job),
    _set_rate(rate) and _plays().

    One thread does that per line (_work), under a job number: a cancel, or
    a goal too far off to trim to, ends the job, and whatever that thread
    was about to do is checked against the number and sent under one lock
    (_rate_lock), so nothing of an old job lands after a new command. A goal
    a small way from the line being worked toward only moves the line: the
    thread goes on to the new one."""

    _async_seek = False
    _tol = SETTLE_TOL           # close enough: left alone
    _looks = 2                  # observations a reading of the clock needs,
    _land_looks = 2             # ...and the first one, where a seek landed
    _keep_events = CLOCK_EVENTS
    _hold_tol, _hold_far = HOLD_TOL, HOLD_FAR
    _step, _tick = TRIM_STEP, TRIM_TICK
    _seek_again = SEEK_AGAIN

    def _init_loop(self, stall_guess):
        self._clk = PlaybackClock(self._keep_events)
        self._stall = stall_guess
        self._gen = 0               # epoch()
        self._job = 0               # the thread that may move playback
        self._line = None           # (T, c): belongs at T + (now - c)
        self._exact = False         # the line is a nudge's: under _tol too
        self._eased = False         # the line is ease()'s: trimmed to, not seeked
        self._working = False
        self._trimming = False      # the rate is off 1x
        self._run = None            # (position, when, rate) through a trim
        self._seek_due = False      # a seek is to come: playback is where it was
        self._easing = False        # what is working is a small trim
        self._paused_at = None      # where the last paused nudge put playback
        self._returns = 0           # times _keep brought playback back
        self._unread = {"reads": 0, "not playing": 0, "not settled": 0}
        self._loop_lock = threading.Lock()
        # Held while a job's number is checked and its command sent, and by
        # whatever replaces the job. Never slept under. (Re-entrant: seek()
        # and pause() cancel and send as one step.)
        self._rate_lock = threading.RLock()

    def _desired(self, at, line=None):
        if line is None:
            line = self._line
        T, c = line
        return T + (at - c)

    def _here(self, at, need=2):
        """Playback's position at `at`, or None if it is not known (from
        `need` observations: one alone may be 0.2 s late).

        Through a trim it is reckoned: the position the trim started from,
        and the rates since. On real libvlc that is right to about 1 ms
        (64 trims of 10 to 150 ms), and it is what its own time events say
        from the moment of each change; the picture follows RATE_SETTLE
        later. While a trim runs, the picture is off it by the trim's speed
        times that: 0.02 s for a move of 10 ms, 0.055 at the most."""
        run = self._run
        if run is not None:
            pos, since, rate = run
            return pos + rate * (at - since)
        return self._clk.position(at) if self._clk.count() >= need else None

    def _reading(self):
        """clock(): (position, now), or None, and why not is counted."""
        self._unread["reads"] += 1
        if not self._plays():
            self._unread["not playing"] += 1
            return None
        now = time.perf_counter()
        here = self._here(now)
        if here is None:
            self._unread["not settled"] += 1
            return None
        return here, now

    def clock_notes(self):
        """A line for the log on how the player's clock did since this was
        last asked, or "" when nothing was odd. Cheap: for a controller to
        call every few minutes, so that a night on which clock() kept
        answering None says why."""
        got, unread = self._clk.tally(), self._unread
        self._unread = {"reads": 0, "not playing": 0, "not settled": 0}
        # (a read or two after each seek or resume is as it should be)
        if not (got["repeats"] or got["behind"] or got["cleared"]
                or unread["not settled"] > 0.03 * unread["reads"]):
            return ""
        return (f"player clock: {got['events']} time events, {got['repeats']} said twice, "
                f"{got['behind']} not advancing (worst {got['worst'] * 1000:.0f} ms behind), "
                f"history dropped {got['cleared']} times; unreadable on "
                f"{unread['not settled']} of {unread['reads']} reads"
                + (f", {unread['not playing']} more while not playing"
                   if unread["not playing"] else ""))

    def epoch(self):
        """A number that changes with every move, pause, seek, load and
        toggle. A decision about where the film belongs takes a moment to
        reach - a look is judged, a search runs - and is about the film as
        it was then: sync_seek and ease given the epoch read beforehand do
        nothing once it has changed (the user pressed Space meanwhile, and
        a film moved all the same would play on under him). Bringing the
        film back to the line it was given (_keep) does not change it:
        where the film belongs has not."""
        return self._gen

    def _cancel(self):
        with self._rate_lock:
            with self._loop_lock:
                self._gen += 1
                self._job += 1
                self._line = self._run = None
                self._working = self._easing = self._seek_due = False
                self._paused_at = None
                trimming, self._trimming = self._trimming, False
            if trimming:
                self._set_rate(1.0)

    def goto(self, target, at, exact=False, epoch=None):
        """Playback should be at `target` at perf_counter() time `at`, and
        run at 1x from there. Returns at once; the check runs behind.
        exact (a nudge): get there even from under SETTLE_TOL away.
        False if `epoch` was given and is no longer epoch()."""
        now = time.perf_counter()
        want = target + (now - at)
        with self._rate_lock:
            with self._loop_lock:
                if epoch is not None and epoch != self._gen:
                    return False
                moved = None
                if self._working and self._line is not None:
                    moved = want - self._desired(now)
                    if not exact and abs(moved) < SAME_LINE:
                        return True           # already on its way there
                # Not measurable while a seek plays on, or not yet sent (VLC's
                # waits for a whole second): then it will land about on the
                # old line, however far that is from this one. Gone by where
                # the film still was, a viewer's goals, once a second and
                # 15 ms apart by a coarse clock, each started that wait
                # again: 7 s to a first seek.
                here = None if self._seek_due else self._here(now)
                off = moved if here is None else here - want
                near = (off is not None and abs(off) <= TRIM_MAX
                        or moved is not None and abs(moved) <= EASE_BAND)
                self._gen += 1
                self._line = (want, now)
                self._exact, self._eased = exact, False
                self._easing = False
                self._paused_at = None
                if self._working and near:
                    # What runs goes on to this line. Started over, every
                    # small move that came during a trim was a seek - ten in
                    # one host's nudge, for a viewer - and a sync 40 ms from
                    # one still settling was dropped, the film left 41 ms off.
                    return True
                job = self._start()
                trimming, self._trimming = self._trimming, False
                self._seek_due = not near
                if not near:
                    self._run = None
            if trimming:
                self._set_rate(1.0)
        self._spawn_work(job, seek=not near)
        return True

    def ease(self, target, at, epoch):
        """goto by a rate trim or not at all: how a film that plays in step
        is kept there. Never a seek, never a start: False, with nothing
        done, if epoch() has moved on from `epoch`, a correction is running,
        or playback is not measured or further than EASE_MAX away."""
        now = time.perf_counter()
        want = target + (now - at)
        with self._loop_lock:
            if epoch != self._gen or self._working:
                return False
            here = self._here(now)
            if here is None or abs(here - want) > EASE_MAX:
                return False
            self._gen += 1
            self._line = (want, now)
            self._exact = self._eased = True
            self._paused_at = None
            job = self._start()
            self._easing = True
        self._spawn_work(job)
        return True

    def _start(self):
        """A new job, with _loop_lock held."""
        self._job += 1
        self._working = True
        return self._job

    def _spawn_work(self, job, seek=False):
        sought = None
        if seek and not self._async_seek:
            guess, seek = self._stall, False
            line = self._seek_line(guess, job)
            if line is None:
                return                  # already replaced
            sought = guess, line
        threading.Thread(target=self._work, args=(job, sought, seek), daemon=True).start()

    def settling(self):
        """A goto's corrections are still running: the position is on its
        way to the line, not on it."""
        return self._working

    def easing(self):
        """What settling() reports is a small trim - ease()'s, or the end of
        a goto's: playback is within a few hundredths of a second of the
        line (heading) all along."""
        return self._working and self._easing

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

    def _current(self, job):
        return self._job == job

    def _wait(self, job, seconds):
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            if not self._current(job):
                return False
            time.sleep(min(0.05, max(0.0, end - time.perf_counter())))
        return self._current(job)

    def _settle(self, job, timeout=3.0, looks=None):
        """Wait for playback to be measurable; False if it is not to be."""
        end = time.perf_counter() + timeout
        while time.perf_counter() < end:
            if not self._current(job):
                return False
            if self._clk.count() >= (looks or self._looks):
                return True
            time.sleep(0.02)
        return False

    def _off(self, line):
        """How far playback is ahead of `line`, or None if not measurable."""
        now = time.perf_counter()
        here = self._here(now)
        return None if here is None else here - self._desired(now, line)

    def _work(self, job, sought, seek):
        """A line's thread: playback put on it, then kept on it."""
        try:
            self._keep(job, self._correct(job, sought, seek))
        finally:
            with self._rate_lock:
                with self._loop_lock:
                    mine = self._current(job)
                    reset_rate = mine and self._trimming
                    if mine:
                        self._trimming = False
                        self._rest()
                if reset_rate:
                    try:
                        self._set_rate(1.0)
                    except Exception:
                        pass

    def _rest(self):
        """A correction is over, with _loop_lock held. What is seen counts
        again, not what was reckoned: left set, _run had clock() say that a
        film 2 s behind was on its line, for good."""
        self._working = self._easing = self._seek_due = False
        self._run = None

    def _correct(self, job, sought=None, seek=False):
        """Bring playback to the line, and say whether it got there. sought:
        (guess, line) of a seek that has been sent; seek: send one first."""
        line, met, seeks, trims = None, None, 0, 0
        while True:
            far = TRIM_MAX if seeks < PASSES else EASE_MAX
            if seek:
                # Aimed with all of the stall that the last one met. Most of a
                # long one is decoding up from the last keyframe, so when the
                # next keyframe comes in between, this lands up to 0.9 s ahead
                # (5 syncs of 12 on a 4K film) - for half a second: the one
                # after is near then. With the usual stall, or halfway to it,
                # neither is near, and what is left takes a long trim: over 10
                # such syncs the film stayed within 50 ms from 2.5 s on this
                # way, 5.5 halfway, and 6.4 with the usual one (5 syncs).
                seek, guess = False, self._stall if met is None else met
                sent = self._seek_line(guess, job)
                if sent is None:
                    return False
                sought = guess, sent
            if sought is not None:
                (guess, sent), sought = sought, None
                seeks += 1
                if seeks == 1:
                    far = self._seek_again
                began = time.perf_counter()
                if not self._settle(job, SEEK_SETTLE, self._land_looks):
                    break
                waited = time.perf_counter() - began
                if waited > SLOW_SEEK:
                    import diagnostics
                    diagnostics.log(f"player: a seek took {waited:.1f} s to play on "
                                    f"(stall guess {self._stall:.2f} s)")
                landed = self._off(sent)
                if landed is not None and -1.5 < landed < guess + 0.5:
                    # landed at guess - stall: learn the stall
                    met = min(2.0, max(0.0, guess - landed))
                    self._stall = 0.6 * self._stall + 0.4 * met
                    if abs(landed) <= 2 * self._tol:
                        self._settle(job)   # near enough to stay: a full reading
            with self._loop_lock:
                if not self._current(job):
                    return False
                if self._line is not line:
                    # moved: a goal of its own
                    line, seeks, trims = self._line, min(seeks, 1), 0
                off = self._off(line)
                if off is None:
                    break
                # a nudge's first correction is made down to NUDGE_MIN; after
                # it, as for any goto, close enough is _tol
                close, self._exact = (NUDGE_MIN if self._exact else self._tol), False
                there = abs(off) <= close
                seek = abs(off) > far and not self._eased
                if there or (seeks >= SEEKS if seek else trims >= PASSES):
                    self._rest()
                    return there
                self._easing = abs(off) <= EASE_BAND or (self._eased and self._easing)
                self._seek_due = seek
            if not seek:
                trims += 1
                if not (self._trim(job) and self._arrive(job)):
                    break
        with self._loop_lock:
            if self._current(job):
                self._rest()
        return False

    def _trim(self, job):
        """Run a little fast or slow until playback is on the line, wherever
        that is moved meanwhile; False if the job ended first.

        A rate change shows in the picture all at once, about 0.95 s late,
        as a jump of the change times that (what was queued before it keeps
        its times): 47 ms for the 5% that every trim once used, a frame
        dropped, and 47 ms back at its end. So the rate goes up and down in
        steps of TRIM_STEP, none of which shows, and only as high as the
        size of the error calls for."""
        line = cap = last = None
        speed, rate, tick = 0.0, 1.0, self._tick
        while True:
            with self._rate_lock:
                with self._loop_lock:
                    if not self._current(job):
                        return False
                    now = time.perf_counter()
                    here = self._here(now)
                    if here is None:
                        return False
                    left = self._desired(now) - here
                    if self._line is not line:
                        line = self._line
                        cap = min(TRIM_RATE, max(TRIM_SLOWEST, abs(left) / TRIM_SIZED))
                    done = abs(left) < TRIM_DONE and abs(speed) <= 1.5 * self._step
                    if last is not None:
                        # a sleep runs long on a busy machine (by 20-50 ms
                        # here, 60 on a Mac): steps down that took longer
                        # than reckoned carried it 10 ms past the line
                        tick = max(self._tick, 0.8 * tick + 0.2 * min(0.25, now - last))
                    last = now
                    step = self._step * min(2.0, tick / self._tick)
                    want = 0.0 if done else _trim_speed(left, speed, cap, step, tick)
                    new = _vlc_rate(want)
                    self._trimming = new != 1.0
                    self._run = here, now, rate
                if new != rate:
                    self._set_rate(new)
                    with self._loop_lock:
                        if self._current(job):
                            sent = time.perf_counter()
                            self._run = here + rate * (sent - now), sent, new
                speed, rate = new - 1.0, new
            if done:
                return True
            wait = self._tick
            if left * speed > 0:
                there = left / speed
                if there < wait or abs(left) <= 1.5 * TRIM_SLOWEST * TRIM_LAST:
                    wait = there                # the last stretch, in one
            if not self._wait(job, wait):
                return False                    # cancelled: _cancel reset the rate

    def _arrive(self, job):
        """After a trim: wait until the picture shows it, then hand over
        from the reckoned position to the measured one. False if the job
        ended first; True at once if the line has moved, to trim on."""
        line, end = self._line, time.perf_counter() + RATE_SETTLE
        while time.perf_counter() < end:
            if not self._current(job):
                return False
            if self._line is not line:
                return True
            time.sleep(min(0.05, max(0.0, end - time.perf_counter())))
        self._settle(job)
        now = time.perf_counter()
        seen, reckoned = self._clk.position(now), self._here(now)
        if seen is None or reckoned is None or abs(seen - reckoned) > self._tol:
            # Not where the trim should have put it: the drive stalled under
            # it, or what was seen is from before the change. Fresh ones.
            with self._rate_lock:
                if not self._current(job):
                    return False
                self._clk.reset()
            self._settle(job)
        with self._loop_lock:
            if not self._current(job):
                return False
            if self._line is line:
                self._run = None
        return True

    def _keep(self, job, there):
        """Look once a second that playback is still on its line, and bring
        it back when it is not. there: whether it has been on it.

        libvlc plays on from where a drive that stopped answering left it:
        reads blocked for 4 s left the film 177 ms behind for good, 6 s 2.4 s,
        8 s 3.9 s, with clock() saying so and nobody asking. Off by _hold_tol
        on two looks running is taken for that. It is the line's own thread
        that looks: there is one only while there is a line, so nothing is
        watched, and nothing runs, for a film the user has paused, moved or
        closed (each of those cancels the line), and a line drawn by goto or
        ease is by construction the one it holds. A call from the
        controller's loops would need all of them to make it, in and out of
        a watch party, and stops with whichever is waiting on something."""
        import diagnostics
        since = time.perf_counter()
        out, sought = 0, float("-inf") if there else since
        while True:
            late = 0.0
            for _ in range(4):
                nap = time.perf_counter()
                time.sleep(HOLD_EVERY / 4)
                late = max(late, time.perf_counter() - nap - HOLD_EVERY / 4)
            if not self._current(job):
                return
            if self._users_own(since):
                with self._loop_lock:
                    if self._current(job):
                        self._line = None
                diagnostics.log("player: the film was paused, moved or put at another speed "
                                "in the player's own window - left so")
                return
            off = None
            if self._plays() and self._clk.count() >= self._looks:
                with self._loop_lock:
                    if not self._current(job):
                        return
                    off = self._off(self._line)
            # Time events wait for their turn among this program's threads as
            # this one does: with four of them computing, a film on its line
            # read 17 ms behind, and was moved
            if off is None or abs(off) <= self._hold_tol + min(late, HOLD_LATE):
                out, there = 0, there or off is not None
                continue
            out += 1
            if out < 2:
                continue
            now, far = time.perf_counter(), abs(off) > TRIM_MAX
            if there and (abs(off) > self._hold_far or (far and off > 0)):
                # no stall: the PC slept, or something else moved the film.
                # (Where it has not been on its line yet, it is where the last
                # seek of this loop's own put it.)
                with self._loop_lock:
                    if self._current(job):
                        self._line = None
                diagnostics.log(f"player: the film is {off:+.1f} s from its line - left there")
                return
            if far and now - sought < HOLD_SEEK_EVERY:
                continue                # a drive this slow: seeks only add to it
            with self._loop_lock:
                if not self._current(job):
                    return
                self._working, self._seek_due = True, far
                self._easing = abs(off) <= EASE_BAND
                self._eased = self._eased and not far
            self._returns += 1
            if self._returns <= 5 or self._returns % 20 == 0:
                why = "nothing had moved it" if there else "its seeks had left it there"
                diagnostics.log(f"player: the film was {abs(off) * 1000:.0f} ms "
                                f"{'ahead of' if off > 0 else 'behind'} its line and {why} "
                                "(a drive slow to answer?) - "
                                f"{'seeking' if far else 'trimming'} back"
                                + (f", time {self._returns}" if self._returns > 1 else ""))
            out = 0
            if far:
                sought = now
            there = self._correct(job, seek=far)
            since = time.perf_counter()

    def _users_own(self, since):
        """Playback was moved or paused past this module, by the user in a
        player window of its own, at some time after `since`: not to be
        undone."""
        return False

    def nudge(self, delta):
        """Shift playback by `delta` seconds.

        Playing: a trim or a seek, against where it is heading or the line it
        is on. The loop leaves a film up to _tol off its line (25 ms on
        external VLC), and that is not built upon: presses add up to what was
        pressed. So a difference measured against clock() is not for here: it
        would be made twice, a film 20 ms ahead ending 20 ms behind. The
        place it was worked out from goes to sync_seek() or ease().

        Paused: an exact seek from where the last paused step put it. The
        loop's seek adds the learned stall guess (0.1 s, learned up to 2 s),
        which suits a playing film and not a paused one: a one-frame step
        back landed 0.06 s *ahead*, and the offset no longer said where the
        picture was."""
        with self._rate_lock:           # or of two at once, one is lost
            if not self.is_playing():
                base = self._paused_at
                if base is None:
                    base = self.time()
                if base is None:
                    return              # never started: nothing to step
                target = max(0.0, base + delta)
                # seek() cancels the loop, which clears _paused_at, so it is
                # set after: quick presses step on from here, not from a time
                # that has not caught up with the last one
                self.seek(target)
                self._paused_at = target
                return
            now, base = time.perf_counter(), None
            with self._loop_lock:
                if self._line is not None:
                    base = self._desired(now)
                    here = self._here(now)
                    if (not self._working and here is not None
                            and abs(here - base) > self._hold_tol):
                        base = here     # it has slipped off it: from where it is
                    # (Not known where it is, as for a moment after the PC stood
                    # still: from the line. The clock's one reading till then
                    # put such a press 3 ms out, libvlc's own time 70.)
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

    def _plays(self):
        return bool(self.mp.is_playing())

    def _seek_line(self, guess, job):
        """Seek to where the line will be once playback has restarted,
        `guess` seconds from now. The line that was, or None if `job` is no
        longer the one that may."""
        with self._rate_lock:
            with self._loop_lock:
                if not self._current(job):
                    return None
                line, self._run, self._seek_due = self._line, None, False
            t = max(0.0, self._desired(time.perf_counter(), line) + guess)
            ms = int(round(t * 1000))
            self._clk.reset(ignore=ms / 1000.0)
            self.mp.set_time(ms)
        return line

    def _set_rate(self, rate):
        self._clk.reset(rate=rate)
        self.mp.set_rate(_ask_rate(rate))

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

    def ensure_playing(self, timeout=START_TIMEOUT, waiting=None, epoch=None):
        """Start playback if it is not running, and wait until it runs.

        It waits while libvlc is still opening the film, not a fixed few
        seconds. A first play once sat 58 s in Opening while macOS asked
        whether StreamSync could open the film's Downloads folder; the old
        6 s limit failed that sync, and the film then started anyway, from
        0:00 and out of sync. A film that will not play ends the wait at
        once. waiting() is called once the wait passes SLOW_START, so the
        caller can say what it is waiting for. A film paused or moved since
        `epoch` was read is left so.
        """
        if not self.has_media:
            raise VLCError("No video file loaded.")
        if not self.mp.is_playing():
            if epoch is not None and epoch != self.epoch():
                return
            self._clk.reset()
            self._restartable()         # (may wait for the window: not under the lock)
        with self._rate_lock:           # a pause changes the epoch under it, then pauses
            if epoch is not None and epoch != self.epoch():
                return
            # Sent to a film that plays, too. For about 3 ms after a pause
            # libvlc goes on saying that it plays: a sync made then left the
            # film paused, or waited out its 60 s. Commands are carried out
            # in order, and a play() that is not needed does nothing.
            if self.mp.play() == -1:
                raise VLCError("VLC could not start playing the film - is it "
                               "still where it was? Open it again to check.")
        began = time.perf_counter()
        told = moved = False
        while True:
            if self.mp.is_playing() and self.mp.get_time() >= 0:
                return
            if epoch is not None and epoch != self.epoch():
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
                if state == vlc.State.Paused and waited > 1.0:
                    raise VLCError("The film was paused before it could be "
                                   "lined up. Sync again to play it.")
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

    def sync_seek(self, match_t, t0_perf, offset, waiting=None, epoch=None):
        """Line playback up with a stream moment captured at t0_perf: the
        film belongs at match_t + offset then, and 1x from there. However
        long playback took to start, the line is drawn from t0_perf, so a
        slow start costs no accuracy. False, with nothing done, if `epoch`
        was given and is no longer epoch()."""
        if epoch is not None and epoch != self.epoch():
            return False
        self.ensure_playing(waiting=waiting, epoch=epoch)
        return self.goto(match_t + offset, t0_perf, epoch=epoch)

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
        ms = max(0, int(round(seconds * 1000)))
        with self._rate_lock:           # nothing of a goto's can land after it
            self._cancel()
            self._clk.reset(ignore=ms / 1000.0)
            self.mp.set_time(ms)

    def time(self):
        if self.mp.is_playing():
            here = self._here(time.perf_counter(), need=1)
            if here is not None:
                return here
        t = self.mp.get_time()
        return None if t is None or t < 0 else t / 1000.0

    def clock(self):
        """(position, perf_counter when it was true) while playing and
        measurable, else None - a position is only useful for timing if
        it is dated, and only trustworthy once the clock has settled.

        Through a trim it is the reckoned position (_here), up to 0.055 s
        from the picture, and on its way to the line: whoever judges the film
        by it asks settling() too, as None no longer says that. It was None
        from a resume to the end of its trim, 1.4 s in the middle case; now
        only until playback is measured, 0.6 s."""
        return self._reading()

    def clock_state(self):
        """(position, playing, perf_counter) for a watch-party host.

        A film that is loaded and has not played, or was stopped, is at
        its start: libvlc gives no time for it until it plays, and a host
        whose film had not played sent viewers nothing until its first
        Play. Anything else libvlc cannot place stays None."""
        now = time.perf_counter()
        playing = self.is_playing()
        pos = self._here(now, need=1) if playing else None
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
    # What is polled is seen up to POLL and an answer (22 ms) after it
    # changed: single readings spread -61 to +37 ms about their middle, the
    # best of 4 still 37 ms from run to run, of 8 23, of 16 12. Judged by 4
    # and held to the embedded player's tolerance, the loop trimmed its own
    # noise: all four passes in 7 syncs of 20, 11.6 s in the middle case.
    _keep_events = 16
    _looks, _land_looks = 8, 4  # 4 are enough to start a trim by
    _tol = 0.025
    _hold_tol, _hold_far = 0.05, 2.5
    # each step is a request: fewer, larger ones
    _step, _tick = 0.01, 0.1
    _seek_again = TRIM_MAX      # another seek waits for a whole second first

    def __init__(self, exe=None, port=None, password=None):
        self.exe = exe or self._find_vlc()
        self.port = _free_port() if port is None else port
        self.password = secrets.token_hex(16) if password is None else password
        self.proc = None
        self.has_media = False
        self.duration = None
        self._playing = False
        self._heard = (None, float("-inf"))   # (status, when) the poller got
        self._went_back = float("-inf")       # when it last heard a position go back
        self._rates, self._rate_at = [], 0.0  # trims' rates sent; when the last one was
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
                    self._rate_kept(st.get("rate"), before)
                    pos = self._position(st)
                    if None not in (pos, last) and pos < last - EXT_BACK:
                        self._went_back = after
                    if self._playing and pos is not None and pos != last:
                        # read some time while it was asked for: the middle,
                        # but an answer that took long was not read long ago:
                        # dated so, one of 150 ms would put the clock 65 ms
                        # ahead for as long as it is remembered
                        at = max((before + after) / 2, after - EXT_ANSWER)
                        if self._clk.observe(pos, at, asked=before) is False:
                            pos = None      # of before a seek: the next is news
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

    def ensure_playing(self, timeout=8.0, waiting=None, epoch=None):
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
                with self._rate_lock:   # as EmbeddedPlayer's: one paused since stays so
                    if epoch is not None and epoch != self.epoch():
                        return
                    try:
                        self._clk.reset()
                        self._cmd("pl_forceresume")
                        if st.get("state") == "stopped":
                            self._cmd("pl_play")
                    except Exception:
                        pass
            time.sleep(0.2)
        raise VLCError("External VLC did not start playing in time.")

    def sync_seek(self, match_t, t0_perf, offset, waiting=None, epoch=None):
        if epoch is not None and epoch != self.epoch():
            return False
        self.ensure_playing(waiting=waiting, epoch=epoch)
        return self.goto(match_t + offset, t0_perf, epoch=epoch)

    def pause_at(self, seconds, waiting=None):
        """Paused at `seconds`. The VLC app plays a film as it opens it, so
        there is no unplayed film to start first (EmbeddedPlayer._prime)."""
        self.pause()
        self.seek(seconds)

    def _plays(self):
        return self._playing

    def _users_own(self, since):
        """VLC's own window has its own keys and a slider: a film paused or
        moved back there, or run at another speed, is as the user wants it (a
        pause of ours never leaves a line held). A skip on is let go of as
        any film found ahead is."""
        st = self._heard[0] or {}
        rate = st.get("rate")
        return (st.get("state") in ("paused", "stopped") or self._went_back > since
                or (isinstance(rate, (int, float)) and abs(rate - 1.0) > 0.0005
                    and not self._trims_own(rate)))

    def _trims_own(self, rate):
        return any(abs(rate - r) < 0.0005 for r in self._rates)

    def _rate_kept(self, rate, asked):
        """VLC says that it runs at `rate`, asked at `asked`. A trim ends on
        one request for 1x. VLC was busy and it timed out: the film ran on at
        0.996x, 14 s an hour, and that was taken for the user's own speed. So
        it is sent again for as long as VLC is at one of the trim's rates."""
        if not self._rates or not isinstance(rate, (int, float)):
            return
        if self._trimming or asked < self._rate_at:
            return
        with self._rate_lock:
            if self._trimming or asked < self._rate_at:
                return
            if self._trims_own(rate):
                self._set_rate(1.0)
            else:
                self._rates.clear()     # 1x, or a speed the user chose

    def _seek_line(self, guess, job):
        """HTTP seeks are whole-second only: pick the next whole second the
        line will reach and fire the seek at exactly that wall moment. The
        line it was fired for, or None if `job` ended first."""
        def target():
            with self._loop_lock:
                if not self._current(job):
                    return None
                return self._desired(time.perf_counter()) + guess

        t0 = target()
        if t0 is None:
            return None
        n = 0
        if t0 > 0.0:
            n = math.floor(t0) + 1
            if n - t0 < 0.35:  # too tight to schedule reliably
                n += 1
            while True:
                t = target()             # the line may move while this waits
                if t is None:
                    return None
                d = (n - EXT_CMD_LEAD) - t
                if d <= 0:
                    break
                time.sleep(min(d, 0.05))
        with self._rate_lock:
            with self._loop_lock:
                if not self._current(job):
                    return None
                line, self._run, self._seek_due = self._line, None, False
            self._send_seek(int(max(0, n)))
        return line

    def _send_seek(self, second):
        """VLC sent to a whole second. Its status then gives the target first,
        before playback has moved: that report is dropped. One of the old place,
        asked for before the seek was answered, used to be dropped in its stead
        - and the clock was then ahead by as long as the seek took to play on,
        0.1 s: a sync ended that far off, or took 14 s for 6."""
        self._clk.reset(skip=1)
        try:
            self._cmd("seek", str(second))
        except Exception:
            pass
        self._clk.reset(skip=1, after=time.perf_counter())

    def _set_rate(self, rate):
        self._clk.reset(rate=rate)
        self._rate_at = float("inf")    # nothing heard meanwhile says it was lost
        if rate != 1.0 and rate not in self._rates:
            self._rates.append(rate)
        try:
            self._cmd("rate", f"{_ask_rate(rate):.6f}")
        except Exception:
            pass                        # (_rate_kept sees to the last one)
        self._rate_at = time.perf_counter()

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

    def seek(self, seconds):
        with self._rate_lock:           # nothing of a goto's can land after it
            self._cancel()
            self._send_seek(max(0, int(round(seconds))))

    def time(self):
        if self._playing:
            here = self._here(time.perf_counter(), need=1)
            if here is not None:
                return here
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
        return self._reading()

    def clock_state(self):
        now = time.perf_counter()
        here = self._here(now, need=1) if self._playing else None
        if here is not None:
            return here, True, now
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

    def sounding(self):
        """Whether VLC's volume is up, whoever set it there - its own window
        has a mute button too - as last polled; None when not known."""
        volume = (self._latest() or {}).get("volume")
        return volume > 0 if isinstance(volume, (int, float)) else None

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
