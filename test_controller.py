"""SyncController decisions, driven against a simulated stream.

No window, no sound card, no film: a fake stream plays (or pauses) on a
fake clock, a fake player can be seeked and nudged, and the matcher is
replaced by one that "hears" the stream exactly when its audio is
audible, inside the search window and in the film searched. What is
tested is the controller's judgement - when to seek, how far, and when
to leave playback alone:

- auto mode leaves a nudged film alone (it once "corrected" any nudge over
  0.35 s at every check, forever);
- real drift is corrected, to the right place;
- a weak match on Resync does not move the film; the very first sync
  still uses its best guess;
- a weak first look listens longer before giving up;
- auto mode checks every interval, timed from the start of each pass,
  and no longer pauses the film: a silent stream is a miss, tried again;
- a film that cannot be read (its drive unplugged) is not taken for a
  paused stream: the same failure three times running is reported once
  and switches auto mode off, while failures that differ, in type or in
  message, are not a run;
- Pause with the stream (the watcher) waits for a sync; pauses the film
  when the stream stops carrying its sound and plays it from the exact
  spot when it comes back; leaves a quiet stretch of film alone; under
  talk-over, pauses as each rule says, and recovers from a false pause
  where the stream really is; obeys a hand on Play until it hears the
  film again; corrects a steady drift; plays a stream that comes back a
  second or two from where it stopped or would be from there at once,
  even where the film repeats its own sound at that distance, and near
  the film's start; finds a stream that comes back far away with a wide
  search; keeps its pause across a weak Resync, lets it
  go for another film, stands aside for a watch party; and its switch
  and rule are saved, the old Follow setting carried over;
- nudges during a watch party go to the session, which would otherwise
  undo them, and a session that takes the playhead while auto mode is
  listening is not overruled by what auto mode then finds;
- leaving a session, or quitting, does not wait on the relay (the UI
  thread froze for the websocket's closing handshake), though quitting
  gives a goodbye still going out - even one from a Leave just before -
  a moment before the player stops;
- the time readout carries its rounding (119.96 s once read "1:60.0");
- switching back from external VLC hands the built-in player a film
  opened meanwhile, and leaves one it already holds where it is;
- every decided match tells the shell what happened, once ("synced": a
  manual sync trusted or weak, applied or not; an auto check only when it
  could measure the drift; a resume), and a sync that failed says nothing;
- a film the built-in player could not load is not named as loaded.
"""

import collections
import json
import queue
import shutil
import tempfile
import threading
import time
import types
from pathlib import Path

import numpy as np

import controller
import session

REAL_TAIL_SILENT = controller._tail_silent   # the fake matcher replaces these
REAL_ANY_SILENT = controller._any_silent
REAL_SILENCES = controller._silences
REAL_LONGEST_GAP = controller._longest_gap


class Clock:
    """Simulated perf_counter, advanced by hand."""
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Stream:
    """The live stream: film position as a function of time."""
    def __init__(self, clock, pos=600.0):
        self.clock = clock
        self.anchor = (pos, clock())
        self.playing = True
        self.film = "film.mkv"    # what the streamer is playing
        self.audible = True       # can the matcher hear the film at all?
        self.weak_until = 0.0     # recordings shorter than this are weak
        self.coarse = 0.0         # how far out the matcher's answer is (its steps)
        self.unclear = 0          # refinements that come back unclear before one doesn't
        self.quiet = False        # the film's track is quiet here: nothing to listen for
        self.talk_ncc = 0.2       # what a look scores while talk-over hides the film
        self.film_clear = 0.5     # how clear a look that hears the film stands (Presence.clear)
        # paused, a voice the film's sound resembles as though the film
        # played on from where it stopped: what a look scores then (None:
        # no such voice), and how clear it stands
        self.voice_ncc = None
        self.voice_clear = 0.1
        self.voice_every = 1      # ...on every look, or every nth (the rest miss)
        # the film repeats this stretch of its sound (lag, ncc): a look also
        # finds the stream `lag` s further on in the film, at that ncc
        self.repeat = None
        # a film with a centre channel of its own: (ncc, clear) of a look at
        # the centre alone, which lines up where the stream is, while the
        # mix's best alignment sits mix_lag off (the stream's copy has its
        # music elsewhere). None: no centre
        self.centre = None
        self.mix_lag = 0.0
        self.mix_misses = 0       # every nth look the mix misses the film (ncc 0.2); 0: never
        self.plays = 0
        self.wide_centre = []     # the `centre` asked for by each look reaching past 0.4 s
        self.find_centre = []     # ...and by each search (find_match_audio)
        self.music_lag = 0.0      # a search of the mix finds the stream this far off (its music)
        # the film's sound sits this far from where the stream is, to every
        # look and search, mix and centre alike (a stretch whose narration
        # and music the stream's copy has at another moment)
        self.sound_lag = 0.0
        self.looks = 0
        # the waveform's word on each look (Presence.wave), None: a matcher
        # that gives none. How high it stands where the stream carries the
        # film, and the next best place; heard False: another copy, whose
        # spectra are the film's and whose waveform is not
        self.wave = None
        self.wave_next = 5.0
        self.wave_heard = True
        self.own_wave = (90.0, 0.0, 5.0)    # the film's own waveform against itself here
        self.echo = False         # a recording that began before a pause hears the film in it
        self.silent = False       # paused, the stream is digitally silent (a recording ends so)
        self.film_silent = False  # the film's own track is silent where the stream was
        self.before = None        # (when, anchor): where it was until it last jumped
        self.silences = []        # when each of its silences ended (_silences)
        self.slip = lambda t: 0.0    # how far off its line the tracker finds its sound at t
        self.paused_since = None

    def pos(self, at=None):
        at = self.clock() if at is None else at
        p, t = self.anchor
        if self.before is not None and at < self.before[0]:
            p, t = self.before[1]
        return p + (at - t if self.playing else 0.0)

    def pause(self):
        self.anchor = (self.pos(), self.clock())
        self.playing = False
        self.paused_since = self.clock()

    def play(self):
        self.anchor = (self.pos(), self.clock())
        self.playing = True


class Player:
    def __init__(self, clock):
        self.now = clock
        self.anchor = None        # (pos, at) once started
        self.playing = False
        self.seeks = []
        self.nudges = []
        self.slow_start = False      # sync_seek reports a slow start
        self.settle = 0.0            # how long a sync_seek's corrections run
        self.settle_until = -1.0
        self.moves = 0               # epoch()
        self.eased = []              # the errors ease() put right

    def pos(self):
        if self.anchor is None:
            return None
        p, t = self.anchor
        return p + (self.now() - t if self.playing else 0.0)

    def time(self):
        return self.pos()

    def clock(self):
        if not self.playing or self.anchor is None or self.settling():
            return None
        return self.pos(), self.now()

    def is_playing(self):
        return self.playing

    def epoch(self):
        return self.moves

    def pause(self):
        self.moves += 1
        if self.playing:
            self.anchor = (self.pos(), self.now())
            self.playing = False

    def load(self, path):
        self.moves += 1
        self.path = path          # another film: stopped, nowhere yet
        self.anchor, self.playing = None, False

    def sync_seek(self, match_t, t0, offset, waiting=None, epoch=None):
        if epoch is not None and epoch != self.moves:
            return False
        self.moves += 1
        if waiting is not None and self.slow_start:
            waiting()
        target = match_t + (self.now() - t0) + offset
        self.seeks.append(target)
        self.anchor = (target, self.now())
        self.playing = True
        self.settle_until = self.now() + self.settle
        return True

    def ease(self, target, at, epoch):
        if epoch != self.moves or not self.playing or self.settling():
            return False
        want = target + (self.now() - at)
        self.eased.append(want - self.pos())
        self.moves += 1
        self.anchor = (want, self.now())
        return True

    def nudge(self, delta):
        self.moves += 1
        self.nudges.append(delta)
        if self.anchor is not None:
            self.anchor = (self.pos() + delta, self.now())

    def set_mute(self, mute):
        pass

    def stop(self):
        pass

    def settling(self):
        return self.playing and self.now() < self.settle_until

    def heading(self, at):
        """Where the line being corrected toward puts the film at `at`."""
        if not self.settling():
            return None
        p, t = self.anchor
        return p + (at - t)


class Rec:
    """A 'recording': just (start time, length in seconds), cut as samples
    are."""
    def __init__(self, t0, seconds, sr=48000):
        self.t0, self.seconds, self.sr = t0, seconds, sr

    def __iter__(self):
        return iter((self.t0, self.seconds))

    def __len__(self):
        return int(round(self.seconds * self.sr))

    def __getitem__(self, part):
        i, j, _ = part.indices(len(self))
        return Rec(self.t0 + i / self.sr, (j - i) / self.sr, self.sr)


class Monitor:
    """Hands out 'recordings' that are just (start time, length); a frame is
    the time it was heard."""
    def __init__(self, clock):
        self.clock = clock
        self.frame = 0
        self.on_capture = None    # runs while "recording": the world moves on

    def running(self):
        return True

    def mark(self):
        return self.clock()

    def frame_at(self, perf):
        return perf

    def capture_span(self, seconds, start=None, **_kw):
        if self.on_capture:
            self.on_capture()
        t0 = self.clock() - seconds if start is None else start
        # recording takes real (simulated) time when it must wait
        self.clock.now = max(self.clock.now, t0 + seconds)
        return Rec(t0, seconds), 48000, t0, t0

    def capture(self, seconds, start=None):
        return self.capture_span(seconds, start)[:3]

    def stop(self):
        pass


MISSED_AT = 0.3     # a look that misses the film correlates best somewhere, just not at its place


def install_fakes(stream):
    def prep(samples, sr):
        return samples

    # scores relative to the matcher's own gates, whatever scale they use
    S, Z = controller.audio_matcher.SCORE_OK, controller.audio_matcher.Z_OK

    def find(path, feats, lo=None, hi=None, progress=None, centre=False):
        t0, seconds = feats
        true = stream.pos(t0)
        stream.find_centre.append(centre)
        if stream.music_lag and not centre:
            # a copy whose music sits elsewhere: its mix finds the stream
            # where the file has that music; only its centre, where it is
            true += stream.music_lag
        true += stream.sound_lag
        inside = (lo is None or lo <= true) and (hi is None or true <= hi)
        # with echo on, a recording that began before a pause still holds
        # the film it heard then, and matches it there
        heard = stream.playing or (stream.echo and stream.paused_since is not None
                                   and t0 < stream.paused_since)
        if (path != stream.film or not stream.audible or not heard
                or not inside):
            return (lo or 0.0) + 7.0, 0.2 * S, 0.6 * Z    # noise
        if seconds < stream.weak_until:
            return true + stream.coarse, 0.4 * S, Z       # right but weak
        return true + stream.coarse, 3.0 * S, 2.5 * Z

    def refine(samples, sr, path, t, search=controller.audio_matcher.REFINE_SEARCH):
        t0, seconds = samples
        true = stream.pos(t0)
        if (path != stream.film or not stream.audible or not stream.playing
                or abs(true - t) > search):
            return None
        if stream.unclear:
            stream.unclear -= 1
            return None
        return true
    def presence(path, samples, sr, at, lo=-controller.audio_matcher.PRESENCE_SEARCH,
                 hi=controller.audio_matcher.PRESENCE_SEARCH,
                 heard=controller.audio_matcher.PRESENCE_HEARD,
                 missing=controller.audio_matcher.PRESENCE_MISSING, centre=True):
        # a look at the stream against the film where it should be: heard
        # where the stream carries that stretch of film, missing where it
        # carries none (paused, another film), quiet where the film has
        # nothing to hear, and talk_ncc while talk-over hides it
        t0, seconds = samples
        P = controller.audio_matcher.Presence
        if hi > controller.audio_matcher.PRESENCE_SEARCH + 1e-9:
            stream.wide_centre.append(centre)    # a paused watcher's look

        def scored(ncc, shift, clear):
            state = "heard" if ncc >= heard else ("missing" if ncc < missing else "unsure")
            return P(state, shift, ncc, 0.0, 1.0, clear)
        if at + lo < 0:
            return P("quiet", None, 0.0, -40.0, 0.0)  # as the real one: before the film starts
        if stream.quiet:
            return P("quiet", None, 0.0, -40.0, 0.0)
        if (path == stream.film and not stream.playing and stream.voice_ncc is not None
                and stream.paused_since is not None):
            stream.looks += 1
            shift = stream.pos() + (t0 - stream.paused_since) - at
            if stream.looks % stream.voice_every == 0 and lo <= shift <= hi:
                return scored(stream.voice_ncc, shift, stream.voice_clear)
        if path != stream.film or not stream.playing:
            return P("missing", None, 0.05, 0.0, 1.0, 0.0)
        if not stream.audible:
            return scored(stream.talk_ncc, MISSED_AT, 0.1)
        shift = stream.pos(t0) + stream.sound_lag - at
        peaks = [(0.8, shift)]
        if stream.repeat is not None:
            lag, ncc = stream.repeat
            peaks.append((ncc, shift + lag))
        seen = [pk for pk in peaks if lo <= pk[1] <= hi]
        if not seen:
            return P("missing", MISSED_AT, 0.05, 0.0, 1.0, 0.0)
        # the best peak in the look, standing clear of the other if that
        # is in the look too
        ncc, best = max(seen)
        rest = [n for n, s in seen if abs(s - best) > 0.1]
        clear = min(stream.film_clear, ncc - max(rest)) if rest else stream.film_clear
        best_mix = best + stream.mix_lag
        stream.plays += 1
        if stream.mix_misses and stream.plays % stream.mix_misses == 0:
            # the mix misses the film here: its music elsewhere
            ncc, best_mix, clear = 0.2, MISSED_AT, 0.1
        Look = controller.audio_matcher.Look
        mix = Look(ncc, best_mix, clear)
        if stream.centre is None or not centre:
            return scored(mix.ncc, mix.shift, mix.clear)._replace(by="mix", mix=mix)
        cen = Look(stream.centre[0], shift, stream.centre[1])
        win = cen if cen.ncc > mix.ncc else mix
        return P(controller.audio_matcher._presence_state(mix, cen, heard, missing), win.shift,
                 win.ncc, 0.0, 1.0, win.clear, "centre" if win is cen else "mix", cen, mix)

    def measure(path, samples, sr, at, reach=0.25):
        t0, seconds = samples
        shift = stream.pos(t0) + stream.slip(t0) - at
        if (path != stream.film or not stream.audible or not stream.playing
                or stream.quiet or abs(shift) > reach):
            return None
        if stream.unclear and reach > 0.25:         # (_past_a_jump's looks are clear)
            stream.unclear -= 1
            return None
        return controller.audio_matcher.Offset(shift, 50.0)

    controller.audio_matcher.measure_offset = measure

    def waved(path, samples, sr, at, lo=-controller.audio_matcher.PRESENCE_SEARCH,
              hi=controller.audio_matcher.PRESENCE_SEARCH, **kw):
        p = presence(path, samples, sr, at, lo, hi, **kw)
        if stream.wave is None or p.shift is None:
            return p
        Wave = controller.audio_matcher.Wave
        w = Wave(5.0, MISSED_AT, 4.9)            # what chance gives
        if path == stream.film and stream.playing and stream.wave_heard:
            shift = stream.pos(samples.t0) - at
            if lo <= shift <= hi:
                w = Wave(stream.wave, shift, stream.wave_next)
        return p._replace(wave=w)

    controller.audio_matcher.prep_capture = prep
    controller.audio_matcher.find_match_audio = find
    controller.audio_matcher.soundtracks = lambda path: 1
    controller.audio_matcher.refine_match = refine
    controller.audio_matcher.film_presence = waved
    controller.audio_matcher.presence_cached = lambda path, start: True
    controller.audio_matcher.own_wave = lambda path, at, seconds: controller.audio_matcher.Wave(
        *stream.own_wave)
    controller._tail_silent = lambda samples, sr: stream.silent and not stream.playing
    controller._any_silent = lambda samples, sr: stream.silent and not stream.playing
    # (0.3 s of silence before each of stream.silences; the film has sound there)
    controller._silences = lambda samples, sr: [
        (b - 0.3 - samples.t0, b - samples.t0) for b in stream.silences
        if samples.t0 < b <= samples.t0 + samples.seconds]
    controller.audio_matcher.film_silent = lambda path, t0, t1: stream.film_silent
    controller._longest_gap = lambda samples, sr: 0.0


def test_wide_search_wants_unbroken_sound_at_the_end():
    """The real _tail_silent, which the fake matcher stands in for. A wide
    search's recording is matched only if it ends in half a second of
    unbroken sound: one that ends in silence holds film from before a
    stop, and one that is silence and then a blip (the stream just back)
    matched 17.5 s off with a trusted score, live on 2026-11-22."""
    sr = 48000
    rng = np.random.default_rng(5)
    sound = (0.1 * rng.standard_normal(4 * sr)).astype(np.float32)

    def rec(*silent):                    # (from s, to s) stretches blanked
        x = sound.copy()
        for a, b in silent:
            x[int(a * sr):int(b * sr)] = 0.0
        return x
    tail_silent = REAL_TAIL_SILENT
    assert not tail_silent(rec(), sr), "a stream playing throughout"
    assert tail_silent(rec((3.7, 4.0)), sr), "a stream that stopped inside the recording"
    assert tail_silent(rec((0.0, 3.94)), sr), "60 ms of sound after silence was searched"
    assert tail_silent(rec((0.0, 3.7)), sr), "0.3 s of sound after silence was searched"
    assert not tail_silent(rec((0.0, 3.4)), sr), "0.6 s of sound after silence was not searched"
    assert tail_silent(rec((3.6, 3.7)), sr), "a gap inside the last half second"
    blip = rec((0.0, 4.0))
    blip[-1] = 0.5
    assert tail_silent(blip, sr), "one loud sample passed for sound"
    assert tail_silent(sound[:int(0.2 * sr)], sr), "a recording shorter than the stretch"
    # the search for displaced sound (_watch_displaced) wants none anywhere
    any_silent = REAL_ANY_SILENT
    assert not any_silent(rec(), sr) and any_silent(rec((1.0, 1.1)), sr) \
        and any_silent(rec((0.0, 3.4)), sr) and not tail_silent(rec((1.0, 1.1)), sr)
    # sound the PC was too busy to fetch leaves a hole, which AudioMonitor
    # fills: not a stream that stopped, however long. A stop still is one
    def recorded(lost, stopped=False):
        mon = controller.audio_capture.AudioMonitor(sr=sr, log=lambda m: None)
        t = 0.0
        for k in range(0, 2 * sr, sr // 100):
            gone = lost if k == int(1.8 * sr) else 0.0
            t += gone + 0.01
            block = sound[k:k + sr // 100]
            mon._take(0 * block if stopped and k >= 1.8 * sr else block, t,
                      int(round(gone * sr)))
        return mon._slice(0, mon._total)
    x = recorded(0.2)
    assert len(x) == int(2.2 * sr) and not any_silent(x, sr) and not tail_silent(x, sr)
    x = recorded(0.2, stopped=True)
    assert len(x) == int(2.2 * sr) and any_silent(x, sr) and tail_silent(x, sr)
    print("watcher: a wide search wants its recording to end in half a second of unbroken "
          "sound - not silence, and not a blip after it")


def failing_matcher(errors):
    """Make each look at the film raise the next of `errors` (None: hear
    the stream as usual). Returns the ones not yet raised."""
    hear = controller.audio_matcher.find_match_audio
    todo = list(errors)

    def find(path, feats, lo=None, hi=None, progress=None, **kw):
        e = todo.pop(0) if todo else None
        if e is not None:
            raise e
        return hear(path, feats, lo, hi, progress, **kw)
    controller.audio_matcher.find_match_audio = find
    return todo


class Log:
    """Stands in for diagnostics: what would have gone to the user's log."""
    def __init__(self):
        self.lines = []
        self.blocks = []          # (title, text), e.g. a traceback

    def log(self, message):
        self.lines.append(message)

    def log_block(self, title, text):
        self.blocks.append((title, text))


def make(offset=0.0):
    clock = Clock()
    stream = Stream(clock)
    install_fakes(stream)
    controller.diagnostics = Log()
    player = Player(clock)
    q = queue.Queue()
    ctl = controller.SyncController(q, player,
                                    monitor_factory=lambda name: Monitor(clock))
    ctl.video_path = "film.mkv"
    ctl.offset = offset
    ctl._now = clock
    ctl._log = lambda *a, **k: None
    return ctl, stream, player, clock, q


def new_state():
    return {"failures": 0, "fail_sig": None, "fail_n": 0}


def run_sync(ctl, fn, *args):
    """Run a manual sync's worker inline instead of on a thread."""
    real = threading.Thread

    class Inline:
        def __init__(self, target, args=(), daemon=None):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)
    controller.threading.Thread = Inline
    try:
        return fn(*args)
    finally:
        controller.threading.Thread = real


def press(ctl, fn, *args):
    """A sync button pressed: claimed now, as the UI thread does, with its
    worker handed back to run later - so an auto loop in between sees the
    sync running."""
    workers = []
    real = threading.Thread

    class Deferred:
        def __init__(self, target, args=(), daemon=None):
            workers.append(lambda: target(*args))

        def start(self):
            pass
    controller.threading.Thread = Deferred
    try:
        assert fn(*args), "the sync did not start"
    finally:
        controller.threading.Thread = real
    return workers[0]


def run_loop(ctl, clock, seconds, events=()):
    """Run the real _auto_loop, on this thread, for `seconds` of simulated
    time. Its sleeps advance the clock; `events` are (after, fn) pairs run
    once `after` seconds have passed, so the loop meets a button press or
    a session start between its passes, as it would live."""
    start = clock.now
    todo = sorted(events, key=lambda e: e[0])

    def sleep(dt):
        clock.now += dt
        while todo and clock.now - start >= todo[0][0]:
            todo.pop(0)[1]()
        if clock.now - start >= seconds:
            ctl._closing = True
    real = controller.time
    controller.time = types.SimpleNamespace(sleep=sleep, monotonic=clock)
    ctl._closing = False
    try:
        ctl._auto_loop()
    finally:
        controller.time = real


def drain(q):
    out = []
    while not q.empty():
        out.append(q.get())
    return out


def statuses(q):
    return [item[1] for item in drain(q) if item[0] == "status"]


def test_nudged_film_left_alone():
    ctl, stream, player, clock, q = make(offset=0.5)
    run_sync(ctl, ctl.sync, "")
    assert abs(player.pos() - (stream.pos() + 0.5)) < 1e-6, "first sync missed"
    n = len(player.seeks)
    state = new_state()
    for _ in range(5):
        clock.now += ctl.auto_step(state)
    assert len(player.seeks) == n, \
        f"auto mode re-seeked a nudged film {len(player.seeks) - n} times"
    print("auto mode: a +0.5 s nudge is kept, not 'corrected'")


def test_drift_corrected():
    ctl, stream, player, clock, q = make(offset=0.2)
    run_sync(ctl, ctl.sync, "")
    player.anchor = (player.pos() - 1.3, clock())     # the film slipped
    state = new_state()
    clock.now += ctl.auto_step(state)
    err = player.pos() - (stream.pos() + 0.2)
    assert abs(err) < 1e-6, f"drift not corrected to the offset: {err:+.3f}"
    assert any("corrected -1.30s" in s or "corrected +1.30s" in s for s in statuses(q))
    print("auto mode: 1.3 s of drift corrected onto stream + offset")


def test_weak_resync_not_applied():
    ctl, stream, player, clock, q = make()
    run_sync(ctl, ctl.sync, "")
    stream.audible = False                       # every look comes back weak
    run_sync(ctl, ctl.resync, "")
    assert len(player.seeks) == 1, "a weak Resync moved the film"
    assert any("NOT applied" in s for s in statuses(q))

    ctl, stream, player, clock, q = make()
    stream.audible = False
    run_sync(ctl, ctl.sync, "")
    assert len(player.seeks) == 1, "first sync should still use its best guess"
    print("weak match: Resync leaves the film alone; first sync still guesses")


def test_slow_film_start_says_why():
    """A film slow to start on a sync (macOS asking about its folder, a
    drive spinning up) gets a status saying what it is waiting for, and
    the sync still lands."""
    ctl, stream, player, clock, q = make()
    player.slow_start = True
    run_sync(ctl, ctl.sync, "")
    msgs = statuses(q)
    assert any(s.startswith("Opening the film...") for s in msgs), msgs
    assert abs(player.pos() - stream.pos()) < 1e-6, "the slow start lost the sync"
    print("slow film start: says why it waits, and still lands")


def test_weak_first_look_listens_longer():
    ctl, stream, player, clock, q = make()
    stream.weak_until = 10.0                     # 6 s is not enough, 12 s is
    run_sync(ctl, ctl.sync, "")
    msgs = statuses(q)
    assert any("listening longer (12 s)" in s for s in msgs), msgs
    assert abs(player.pos() - stream.pos()) < 1e-6
    print("weak first look: extended to 12 s and matched")


def test_auto_passes_timed_from_their_start():
    # "checking every 30 s" means every 30 s: timing each pass from its end
    # added the listen to every interval
    ctl, stream, player, clock, q = make()
    ctl.auto_enabled = True
    run_sync(ctl, ctl.sync, "")
    passes = []
    hear = controller.audio_matcher.find_match_audio

    def find(path, feats, lo=None, hi=None, progress=None, **kw):
        t0, seconds = feats
        if seconds == controller.AUTO_RECORD_SECONDS:
            passes.append(t0)             # a pass's first look starts it
        return hear(path, feats, lo, hi, progress, **kw)
    controller.audio_matcher.find_match_audio = find
    start = clock.now
    run_loop(ctl, clock, 200)
    ts = [t - start for t in passes]
    gaps = [round(y - x, 1) for x, y in zip(ts, ts[1:])]
    assert gaps and all(g <= ctl.auto_interval + 0.5 for g in gaps), \
        f"checking every {ctl.auto_interval} s took {gaps}"
    print(f"auto cadence: checks every {max(gaps):.0f} s")

def test_vanished_film_gives_up():
    ctl, stream, player, clock, q = make()
    ctl.auto_enabled = True
    run_sync(ctl, ctl.sync, "")
    drain(q)
    controller.diagnostics = Log()      # what the failures log, not the sync
    gone = controller.matcher.MatchError(
        "ffmpeg could not read this file as a video.")  # drive unplugged
    failing_matcher([gone] * 100)
    run_loop(ctl, clock, 600)
    got = drain(q)
    offs = [e[1] for e in got if e[0] == "auto_off"]
    assert offs, "auto mode never gave up on a film it could not read"
    assert len(offs) == 1 and "still available" in offs[0], offs
    assert not ctl.auto_enabled
    assert player.playing, "an unreadable film was taken for a stream pause"
    failed = [e for e in got if e[0] == "status" and "check failed" in e[1]]
    assert len(failed) == 1, failed
    log = controller.diagnostics
    assert len(log.blocks) == 1 and "MatchError" in log.blocks[0][1], \
        "want one traceback per failure streak"
    assert len(log.lines) == 2, log.lines     # one repeat, then giving up
    print("vanished film: one report, one traceback, then auto re-sync off")


def test_give_up_needs_a_run():
    a = controller.matcher.MatchError("Could not decode audio from the file "
                                      "in that range.")
    b = OSError("[Errno 2] No such file or directory")

    def run(errors, arm=()):
        """`arm`: (after, on) pairs ticking Auto on or off meanwhile."""
        ctl, stream, player, clock, q = make()
        ctl.auto_enabled = True
        run_sync(ctl, ctl.sync, "")
        drain(q)
        left = failing_matcher(errors)
        run_loop(ctl, clock, 400, [
            (after, lambda on=on: setattr(ctl, "auto_enabled", on))
            for after, on in arm])
        offs = [e[1] for e in drain(q) if e[0] == "auto_off"]
        return ctl, offs, left

    # a clean check in between: a blip each time, never permanent
    ctl, offs, left = run([a, a, None] * 3)
    assert not offs and ctl.auto_enabled and not left, offs
    assert len(controller.diagnostics.blocks) == 3   # one per streak
    # different failures in turn are not the same failure repeating - and
    # a failure is what went wrong, not just its type: one kind with two
    # messages is two failures, and so is one message from two kinds
    other = controller.matcher.MatchError("Audio scan produced no candidates.")
    for c in (b, other, RuntimeError(str(a))):
        ctl, offs, left = run([a, c] * 4)
        assert not offs and ctl.auto_enabled and not left, (c, offs)
    # an idle spell (unticked, re-ticked) starts the count over...
    ctl, offs, left = run([a] * 5, [(45, False), (50, True)])
    assert len(offs) == 1 and not left, (offs, left)
    # ...and anything else gives up too, just worded for what it is
    ctl, offs, left = run([ValueError("bad window")] * 3)
    assert len(offs) == 1 and "bad window" in offs[0], offs
    assert "still available" not in offs[0]
    print("give-up: only the same failure three times running, counted "
          "afresh after a clean check or an idle spell")


def test_silent_capture_is_a_miss():
    # auto mode no longer pauses for a silent stream (the watcher does):
    # silence is a miss, tried again - never a failure that gives up
    ctl, stream, player, clock, q = make()
    ctl.auto_enabled = True
    run_sync(ctl, ctl.sync, "")
    drain(q)

    def silence():
        raise RuntimeError("Captured only silence.")
    ctl._loopback().on_capture = silence
    run_loop(ctl, clock, 120)
    got = drain(q)
    assert player.playing, "auto mode paused the film - that is the watcher's to do"
    assert not any(e[0] == "auto_off" for e in got)
    assert not any("check failed" in e[1] for e in got if e[0] == "status")
    print("silent capture: a miss, tried again, the film left playing")

def test_viewer_nudge_goes_to_session():
    ctl, stream, player, clock, q = make()
    viewer = session.ViewerSession("ws://x", "CODE", "film.mkv", player, q)
    ctl.session = viewer
    shown = ctl.nudge(0.5)
    assert viewer.offset == 0.5 and ctl.offset == 0.0 and shown == 0.5
    ctl.reset_offset()
    assert viewer.offset == 0.0
    print("watch party: nudges go to the session's offset")


def test_session_start_mid_listen_wins():
    ctl, stream, player, clock, q = make()
    run_sync(ctl, ctl.sync, "")
    mon = ctl._loopback()
    viewer = session.ViewerSession("ws://x", "CODE", "film.mkv", player, q)

    def party_starts():
        ctl.session = viewer

    # drift to correct - but a watch party takes over during the listen
    player.anchor = (player.pos() - 1.3, clock())
    n = len(player.seeks)
    mon.on_capture = party_starts
    clock.now += ctl.auto_step(new_state())
    assert len(player.seeks) == n, "auto mode corrected drift under a session"

    # a sync by hand gives way to it in the same way...
    ctl, stream, player, clock, q = make()
    run_sync(ctl, ctl.sync, "")
    player.anchor = (player.pos() - 20.0, clock())
    n = len(player.seeks)
    ctl._loopback().on_capture = lambda: setattr(ctl, "session", viewer)
    run_sync(ctl, ctl.resync, "")
    assert len(player.seeks) == n, "a sync from before the party moved the film under it"

    print("watch party: a session started mid-listen keeps the playhead")


def test_sync_in_a_watch_party():
    """A host places the film for everyone by syncing: Sync and Resync work
    in a party, for the party they were started in."""
    ctl, stream, player, clock, q = make()
    ctl.session = SlowSession(hang=0.0)
    for start in (ctl.sync, ctl.resync):
        if player.seeks:
            player.anchor = (player.pos() - 20.0, clock())
        n = len(player.seeks)
        drain(q)
        run_sync(ctl, start, "")
        done = [e[1] for e in drain(q) if e[0] == "synced"]
        assert len(player.seeks) == n + 1 and done and done[0]["trusted"], \
            f"{start.__name__} did nothing in a watch party"

    # the party ending meanwhile does not undo it; another one starting does
    player.anchor = (player.pos() - 20.0, clock())
    n = len(player.seeks)
    ctl._loopback().on_capture = lambda: setattr(ctl, "session", None)
    run_sync(ctl, ctl.resync, "")
    assert len(player.seeks) == n + 1, "leaving the party dropped the sync"
    ctl.session = SlowSession(hang=0.0)
    player.anchor = (player.pos() - 20.0, clock())
    ctl._loopback().on_capture = lambda: setattr(ctl, "session", SlowSession(hang=0.0))
    run_sync(ctl, ctl.resync, "")
    assert len(player.seeks) == n + 1, "a sync from the last party moved the film in this one"
    print("watch party: Sync and Resync place the host's film; a party begun since keeps it")


class SlowSession:
    """A session whose stop() hangs, as a websocket closing handshake does
    when the relay has gone away - and whose stop flag only goes up once
    it is done, so a caller that relies on stop() for it is caught."""
    def __init__(self, hang=5.0, order=None, name="session", release=None):
        self.stop_flag = threading.Event()
        self.hang = hang
        self.order = order if order is not None else []
        self.name = name
        self.called = threading.Event()
        self.release = release

    def stop(self):
        self.called.set()
        if self.release is not None:
            self.release.wait(self.hang)
        else:
            time.sleep(self.hang)
        self.stop_flag.set()
        self.order.append(self.name)


def test_session_teardown_does_not_block():
    saved_wait = controller.SESSION_CLOSE_WAIT
    controller.SESSION_CLOSE_WAIT = 0.35
    unblock = threading.Event()
    try:
        ctl, stream, player, clock, q = make()
        sess = ctl.session = SlowSession(release=unblock)
        t = time.perf_counter()
        ctl.leave()
        took = time.perf_counter() - t
        assert took < 0.25, f"Leave blocked the UI thread for {took:.2f} s"
        assert sess.stop_flag.is_set() and not ctl.session_running(), \
            "the session was still running when Leave returned"
        assert sess.called.wait(2), "the session was never stopped"

        ctl, stream, player, clock, q = make()
        sess = ctl.session = SlowSession(release=unblock)
        t = time.perf_counter()
        ctl.close()
        took = time.perf_counter() - t
        assert took < controller.SESSION_CLOSE_WAIT + 0.25, \
            f"quitting waited {took:.2f} s on the relay"
        assert sess.stop_flag.is_set(), "the session was still running at quit"

        # a relay that answers still gets its goodbye before the player stops
        # (quitting goes on as soon as they are out: a long wait here only
        # lets a computer that stalls for a moment pass)
        controller.SESSION_CLOSE_WAIT = 10.0
        order = []
        ctl, stream, player, clock, q = make()
        ctl.session = SlowSession(hang=0.05, order=order)
        player.stop = lambda: order.append("player")
        ctl.close()
        assert order == ["session", "player"], order

        # ...and so does one from a Leave just before quitting, which once
        # found no session at quit and stopped the player under the goodbye
        order = []
        ctl, stream, player, clock, q = make()
        ctl.session = SlowSession(hang=0.08, order=order)
        player.stop = lambda: order.append("player")
        ctl.leave()
        ctl.close()
        assert order == ["session", "player"], \
            f"quitting after Leave stopped the player first: {order}"

        # Leave, join another party, quit: both goodbyes go out first, in
        # whichever order...
        order = []
        ctl, stream, player, clock, q = make()
        ctl.session = SlowSession(hang=0.14, order=order, name="left")
        player.stop = lambda: order.append("player")
        ctl.leave()
        ctl.session = SlowSession(hang=0.03, order=order, name="joined")
        ctl.close()
        assert sorted(order[:-1]) == ["joined", "left"] and order[-1] == "player", order

        # ...but two dead relays still hold quitting SESSION_CLOSE_WAIT in all
        controller.SESSION_CLOSE_WAIT = 0.35
        ctl, stream, player, clock, q = make()
        ctl.session = SlowSession(release=unblock)
        ctl.leave()
        ctl.session = SlowSession(release=unblock)
        t = time.perf_counter()
        ctl.close()
        took = time.perf_counter() - t
        assert took < controller.SESSION_CLOSE_WAIT + 0.25, \
            f"quitting after Leave waited {took:.2f} s on the relays"
    finally:
        unblock.set()
        controller.SESSION_CLOSE_WAIT = saved_wait
    print("sessions: Leave returns at once, quitting waits "
          f"{controller.SESSION_CLOSE_WAIT:.1f} s at most - for a goodbye "
          "from a Leave just before, too")


def test_fmt_time_carries():
    fmt = controller.fmt_time
    cases = {0: "0:00.0", 59.94: "0:59.9", 59.96: "1:00.0",
             119.96: "2:00.0", 3599.96: "1:00:00.0", 3661.2: "1:01:01.2",
             -3.0: "0:00.0"}
    for s, want in cases.items():
        assert fmt(s) == want, f"fmt_time({s}) = {fmt(s)!r}, want {want!r}"
    for m in range(1, 150):              # every minute mark to 2.5 h
        for k in range(-10, 10):
            s = m * 60 + k / 100
            out = fmt(s)
            *hm, sec = out.split(":")
            assert float(sec) < 60 and all(int(p) < 60 for p in hm[1:]), \
                f"fmt_time({s}) = {out!r}"
            assert abs(controller.parse_time(out) - s) <= 0.05 + 1e-9, out
    print("clock: 119.96 s reads 2:00.0, and no minute mark shows :60")

class FilmPlayer(Player):
    """A player that has to be given the film first, as EmbeddedPlayer
    and ExternalPlayer do: until then a sync fails the way theirs does."""
    def __init__(self, clock):
        super().__init__(clock)
        self.films = []

    def load(self, path):
        self.films.append(path)
        self.anchor, self.playing = None, False

    def seek(self, t):
        self.anchor = (t, self.now())

    def sync_seek(self, match_t, t0, offset, waiting=None):
        if not self.films:
            raise controller.VLCError("No video file loaded.")
        super().sync_seek(match_t, t0, offset, waiting)


def switchable():
    """A controller whose players both need the film loaded, with
    external VLC standing by."""
    clock = Clock()
    stream = Stream(clock)
    install_fakes(stream)
    embedded, external = FilmPlayer(clock), FilmPlayer(clock)
    q = queue.Queue()
    ctl = controller.SyncController(q, embedded,
                                    monitor_factory=lambda name: Monitor(clock))
    ctl._now = clock
    ctl._log = lambda *a, **k: None
    ctl.external = external             # no real VLC to start
    return ctl, stream, embedded, external, q


def test_switch_back_loads_the_film():
    # the usual way: a film opened in the built-in player, synced and
    # paused, is neither reloaded nor restarted by a trip to VLC and back
    ctl, stream, embedded, external, q = switchable()
    ctl.load_file("film.mkv")
    run_sync(ctl, ctl.sync, "")
    assert embedded.seeks, statuses(q)
    embedded.pause()
    here = embedded.pos()
    run_sync(ctl, ctl.use_external, False)
    assert external.films == ["film.mkv"]
    ctl.use_embedded()
    assert embedded.films == ["film.mkv"] and embedded.pos() == here, \
        f"switching back reloaded the film opened in the built-in " \
        f"player: {embedded.films}, at {embedded.pos()} not {here}"

    ctl, stream, embedded, external, q = switchable()
    # a film opened while external VLC has playback goes to VLC alone...
    run_sync(ctl, ctl.use_external, False)
    run_sync(ctl, ctl.load_file, "film.mkv")
    assert external.films == ["film.mkv"] and embedded.films == []
    # ...and reaches the built-in player when that takes over again
    ctl.use_embedded()
    assert ctl.player is embedded
    assert embedded.films == ["film.mkv"], \
        "switching back left the built-in player without the film"
    statuses(q)
    run_sync(ctl, ctl.sync, "")
    msgs = statuses(q)
    assert embedded.seeks and abs(embedded.pos() - stream.pos()) < 1e-6, msgs

    # a film it already holds is not reloaded: it keeps its place
    embedded.pause()
    here = embedded.pos()
    run_sync(ctl, ctl.use_external, False)
    ctl.use_embedded()
    ctl.use_embedded()                  # the menu item picked again
    assert embedded.films == ["film.mkv"] and embedded.pos() == here, \
        f"switching back reloaded the film: {embedded.films}"

    # a film opened in VLC meanwhile replaces the one it had
    run_sync(ctl, ctl.use_external, False)
    run_sync(ctl, ctl.load_file, "sequel.mkv")
    ctl.use_embedded()
    assert embedded.films == ["film.mkv", "sequel.mkv"], \
        f"the built-in player kept the film it had before: {embedded.films}"
    print("player switch: the built-in player keeps its film, gets VLC's")


def synced(events):
    return [e[1] for e in events if e[0] == "synced"]


def test_synced_events():
    # a trusted manual sync: one event, before busy_off, at the stream's spot
    ctl, stream, player, clock, q = make()
    run_sync(ctl, ctl.sync, "")
    got = drain(q)
    infos = synced(got)
    assert len(infos) == 1, got
    info = infos[0]
    assert (info["trusted"], info["applied"], info["source"]) == (True, True, "sync"), info
    assert abs(info["match"] - stream.pos(info["at"])) < 1e-6, info
    kinds = [e[0] for e in got]
    assert kinds.index("synced") < kinds.index("busy_off"), kinds

    # a weak first sync is used as a first guess; a weak later one is not
    ctl, stream, player, clock, q = make()
    stream.audible = False
    run_sync(ctl, ctl.sync, "")
    info, = synced(drain(q))
    assert (info["trusted"], info["applied"]) == (False, True), info
    run_sync(ctl, ctl.resync, "")
    info, = synced(drain(q))
    assert (info["trusted"], info["applied"], info["source"]) == (False, False, "sync"), info

    # a sync that failed decided nothing: busy_off alone
    ctl, stream, embedded, external, q = switchable()
    ctl.video_path = "film.mkv"          # named, never loaded: sync_seek raises
    run_sync(ctl, ctl.sync, "")
    got = drain(q)
    assert not synced(got) and ("busy_off",) in got, got

    # auto checks: in sync (nothing moved), then drift corrected
    ctl, stream, player, clock, q = make()
    run_sync(ctl, ctl.sync, "")
    drain(q)
    state = new_state()
    clock.now += ctl.auto_step(state)
    info, = synced(drain(q))
    assert (info["trusted"], info["applied"], info["source"]) == (True, False, "auto"), info
    player.anchor = (player.pos() - 1.3, clock())
    clock.now += ctl.auto_step(state)
    info, = synced(drain(q))
    assert (info["trusted"], info["applied"], info["source"]) == (True, True, "auto"), info
    # ...and none when the drift could not be measured (the film paused
    # while the stream was being heard): nothing was checked
    ctl._loopback().on_capture = player.pause
    clock.now += ctl.auto_step(state)
    got = drain(q)
    assert not synced(got), got
    ctl._loopback().on_capture = None

    # a resume after a pause the watcher followed
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 1.0, state=state)
    drain(q)
    stream.play()
    watch(ctl, clock, 0.5, state=state)
    info, = synced(drain(q))
    assert (info["trusted"], info["applied"], info["source"]) == (True, True, "resume"), info
    print("synced events: one per decided match - sync (trusted, weak, not "
          "applied), auto only with a measured drift, resume; none on failure")


class BrokenFilmPlayer(FilmPlayer):
    """A player that cannot open one particular film."""
    def load(self, path):
        if path == "broken.mkv":
            raise controller.VLCError("VLC could not open broken.mkv")
        super().load(path)


def test_failed_load_keeps_film():
    clock = Clock()
    player = BrokenFilmPlayer(clock)
    ctl = controller.SyncController(queue.Queue(), player,
                                    monitor_factory=lambda name: Monitor(clock))
    try:
        ctl.load_file("broken.mkv")
        raise AssertionError("the failed load did not raise")
    except controller.VLCError:
        pass
    assert ctl.video_path is None and ctl._embedded_path is None, \
        f"a film that never loaded is named: {ctl.video_path!r}"
    ctl.load_file("film.mkv")
    ctl._lined_up = ("film.mkv", player)
    ctl._centre_count = 3
    ctl._line.append(1.0)
    ctl._disp = {"d": 1.0, "seen": 1.0}
    try:
        ctl.load_file("broken.mkv")
        raise AssertionError("the second failed load did not raise")
    except controller.VLCError:
        pass
    assert ctl.video_path == "film.mkv" and ctl._embedded_path == "film.mkv", \
        (ctl.video_path, ctl._embedded_path)
    assert ctl._lined_up == ("film.mkv", player) and ctl._centre_count == 3
    assert list(ctl._line) == [1.0] and ctl._disp == {"d": 1.0, "seen": 1.0}
    print("failed load: the film that was in stays named; none is named "
          "when there was none")


class FakeFilm:
    """A film for picture timing: shots of 1-3 s, each a smooth picture
    panning a pixel a frame, made on demand from the frame number, so any
    stretch of it can be 'decoded' or 'shown'."""

    FPS = 24000 / 1001

    def __init__(self, seed=3):
        import numpy as np
        self.np = np
        rng = np.random.default_rng(seed)
        self.starts = np.cumsum(rng.integers(24, 72, 1000))     # shot starts, in frames
        self.cache = {}

    def _shot(self, k):
        np = self.np
        if k not in self.cache:
            rng = np.random.default_rng(1000 + k)
            coarse = rng.uniform(20, 235, (9, 30))
            big = np.kron(coarse, np.ones((6, 6)))
            kern = np.ones(5) / 5
            big = np.apply_along_axis(lambda r: np.convolve(r, kern, mode="same"), 1, big)
            big = np.apply_along_axis(lambda c: np.convolve(c, kern, mode="same"), 0, big)
            self.cache[k] = big[:36, :180]
        return self.cache[k]

    def frame(self, i):
        k = int(self.np.searchsorted(self.starts, i, side="right"))
        start = 0 if k == 0 else int(self.starts[k - 1])
        d = min(i - start, 110)
        return self._shot(k)[:, d:d + 64].astype(self.np.uint8)

    def at(self, t):
        """The frame showing at film time t."""
        return self.frame(int(self.np.floor(t * self.FPS + 1e-9)))

    def decode(self, path, t0, dur, size, crop=None):
        np = self.np
        first = int(np.ceil(t0 * self.FPS - 1e-9))
        last = int(np.floor((t0 + dur) * self.FPS))
        idx = np.arange(first, last)
        return idx / self.FPS, np.array([self.frame(i) for i in idx])


def picture_fakes(ctl, clock, film, shown_at):
    """Give ctl a screen to grab, on the simulated clock: each grab (7 ms
    apart) shows film.at(shown_at(t)). A grab of the whole window (rect
    (0, 0, 1600, 900)) puts it in a page, at grab pixels x 40-104, y 20-56;
    any other rect is the picture alone. The rects grabbed are kept in
    ctl.grab.rects. Returns what it restores."""
    import numpy as np
    rng = np.random.default_rng(5)
    rects = []

    def grab(rect, seconds, width):
        rects.append(tuple(rect))
        times, images = [], []
        end = clock.now + seconds
        while clock.now < end:
            clock.now += rng.uniform(0.0065, 0.0075)
            pic = film.at(shown_at(clock.now))
            if tuple(rect) == (0, 0, 1600, 900):
                page = np.full((90, 160), 40, np.uint8)
                page[20:56, 40:104] = pic
                pic = page
            times.append(clock.now)
            images.append(pic)
        return np.array(times), np.array(images)
    grab.rects = rects
    ctl.grab = grab
    saved = (controller.picture_timing.decode_frames, controller.time)
    controller.picture_timing.decode_frames = film.decode

    def sleep(dt):
        clock.now += dt
    controller.time = types.SimpleNamespace(sleep=sleep, monotonic=clock, perf_counter=clock,
                                            strftime=time.strftime)
    return saved


def restore_picture_fakes(saved):
    controller.picture_timing.decode_frames, controller.time = saved


def test_line_up_places_film():
    ctl, stream, player, clock, q = make()
    ctl.picture_lags = {"willneff - Twitch": {"lag": 0.142, "when": "x", "cuts": 9}}
    ctl.stream_key = "willneff - Twitch"
    ctl.film_lead = 0.012
    run_sync(ctl, ctl.sync, "")
    err = player.pos() - (stream.pos() + 0.012)
    assert abs(err) < 1e-6, f"on the sound, the film is not a lead ahead: {err:+.4f}"
    ctl.set_line_up("picture")
    assert abs(player.nudges[-1] + 0.142) < 1e-9, player.nudges
    err = player.pos() - (stream.pos() + 0.012 - 0.142)
    assert abs(err) < 1e-6, f"lined up with the picture, the film is off: {err:+.4f}"
    n = len(player.seeks)
    state = new_state()
    clock.now += ctl.auto_step(state)
    assert len(player.seeks) == n, "auto mode undid the picture's lag"
    player.anchor = (player.pos() + 1.3, clock())       # the film slipped
    clock.now += ctl.auto_step(state)
    err = player.pos() - (stream.pos() + 0.012 - 0.142)
    assert abs(err) < 1e-6, f"drift corrected to the sound, not the picture: {err:+.4f}"
    ctl.set_stream_key("another - Twitch")              # no lag measured there
    assert abs(player.nudges[-1] - 0.142) < 1e-9, player.nudges
    ctl.set_stream_key("willneff - Twitch")
    ctl.set_line_up("sound")
    assert abs(player.nudges[-1] - 0.142) < 1e-9, player.nudges
    assert abs(ctl.placement_offset() - 0.012) < 1e-9
    print("line-up: the sound or the stream's picture, through syncs, checks and "
          "drift corrections; a setting change moves the film")


def test_external_vlc_handle_saved():
    """The external VLC's port and password are saved with the settings and
    handed to the next run's player: VLC stays open when StreamSync closes,
    and only they reach it again."""
    import json
    import os
    import tempfile
    saved_path, saved_cls = controller.CONFIG_PATH, controller.ExternalPlayer
    made = []

    class Ext(FilmPlayer):
        def __init__(self, port=None, password=None):
            super().__init__(time.perf_counter)
            self.port = 40000 + len(made) if port is None else port
            self.password = "feedc0de" * 4 if password is None else password
            made.append((port, password))

        def set_mute(self, m):
            pass

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "streamsync.json")
        controller.CONFIG_PATH = controller.Path(path)
        controller.ExternalPlayer = Ext
        try:
            ctl, *_ = make()
            ctl.save_config({})
            with open(path, encoding="utf-8") as f:
                assert "external_vlc" not in json.loads(f.read())   # never used: nothing to keep
            assert ctl.use_external(True) is None and made == [(None, None)], made
            ctl.save_config({})
            with open(path, encoding="utf-8") as f:
                assert json.loads(f.read())["external_vlc"] == \
                    {"port": 40000, "password": "feedc0de" * 4}
            # the next run: the same pair, and kept through a run that never uses VLC
            back, *_ = make()
            back.load_config()
            back.save_config({})
            back, *_ = make()
            back.load_config()
            assert back.use_external(True) is None
            assert made[-1] == (40000, "feedc0de" * 4), made
            # a pair edited by hand is not passed on
            with open(path, encoding="utf-8") as f:
                cfg = json.loads(f.read())
            cfg["external_vlc"] = {"port": 40000, "password": "-I rc"}
            with open(path, "w", encoding="utf-8") as f:
                f.write(json.dumps(cfg))
            odd, *_ = make()
            odd.load_config()
            assert odd.use_external(True) is None and made[-1] == (None, None), made
        finally:
            controller.CONFIG_PATH, controller.ExternalPlayer = saved_path, saved_cls
    print("external VLC: its port and password are saved, and the next run's player gets them")


def test_picture_settings_saved():
    import json
    import os
    import tempfile
    saved_path = controller.CONFIG_PATH
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "streamsync.json")
        controller.CONFIG_PATH = controller.Path(path)
        try:
            ctl, *_ = make()
            ctl.line_up, ctl.stream_key, ctl.film_lead = "picture", "willneff - Twitch", 0.0123
            ctl.picture_lags = {"willneff - Twitch": {"lag": 0.142, "when": "2026-10-28 22:15",
                                                      "cuts": 10}}
            ctl.save_config({})
            back, *_ = make()
            back.load_config()
            assert (back.line_up, back.stream_key, back.film_lead, back.picture_lags) == \
                ("picture", "willneff - Twitch", 0.0123, ctl.picture_lags)
            with open(path, encoding="utf-8") as f:
                cfg = json.loads(f.read())
            cfg.update(line_up="upside down", film_lead=0.9,
                       picture_lags={"a": {"lag": 9.0}, "b": "x", "c": {"lag": 0.05}})
            with open(path, "w", encoding="utf-8") as f:
                f.write(json.dumps(cfg))
            odd, *_ = make()
            odd.load_config()
            assert (odd.line_up, odd.film_lead, list(odd.picture_lags)) == ("sound", None, ["c"]), \
                (odd.line_up, odd.film_lead, odd.picture_lags)
        finally:
            controller.CONFIG_PATH = saved_path
    print("picture settings: saved and read back; values out of range are not believed")


def test_measure_stream_picture():
    ctl, stream, player, clock, q = make()
    film = FakeFilm()
    lag = 0.142
    saved = picture_fakes(ctl, clock, film, lambda t: stream.pos(t) - lag)
    try:
        run_sync(ctl, ctl.sync, "")
        drain(q)
        ctl.set_line_up("picture")
        nudges = len(player.nudges)
        assert run_sync(ctl, ctl.measure_stream_picture, lambda: (0, 0, 1600, 900),
                        "willneff - Twitch")
        done = [p for kind, *p in drain(q) if kind == "picture"]
        assert len(done) == 1 and done[0][0]["ok"], done
        info = done[0][0]
        # a cut is first seen up to a grab after it showed: half a grab late
        err = (info["lag"] - (lag + 0.0035)) * 1000
        assert abs(err) < 4.0, f"lag {info['lag'] * 1000:.1f} ms, error {err:+.1f} ms"
        assert ctl.picture_lags["willneff - Twitch"]["lag"] == round(info["lag"], 4)
        assert abs(player.nudges[nudges] + info["lag"]) < 1e-3, player.nudges[nudges:]
        assert not ctl.measuring
        # the whole window only finds the video; the cuts are timed in a band
        # through it (the video is at 400-1040 x 200-560 on screen)
        rects = ctl.grab.rects
        whole = [i for i, r in enumerate(rects) if r == (0, 0, 1600, 900)]
        bands = [r for r in rects if r != (0, 0, 1600, 900)]
        assert whole == [0] and bands, rects
        assert all(r[3] < 0.35 * 360 and 290 <= r[1] <= 330 and 380 <= r[0] <= 420
                   for r in bands), bands
        # no film sound in the stream: a clear reason, nothing changed
        stream.audible = False
        run_sync(ctl, ctl.measure_stream_picture, lambda: (0, 0, 1600, 900), "other")
        done = [p for kind, *p in drain(q) if kind == "picture"]
        assert not done[0][0]["ok"] and "sound" in done[0][0]["why"], done
        assert "other" not in ctl.picture_lags
        # a window that has gone
        stream.audible = True
        run_sync(ctl, ctl.measure_stream_picture, lambda: None, "gone")
        done = [p for kind, *p in drain(q) if kind == "picture"]
        assert not done[0][0]["ok"] and "not on screen" in done[0][0]["why"], done
    finally:
        restore_picture_fakes(saved)
    print(f"stream picture: timed {info['lag'] * 1000:.0f} ms behind its sound "
          f"({info['cuts']} cuts); film moved onto it; no sound or no window says why")


def test_film_window_timed_after_sync():
    ctl, stream, player, clock, q = make()
    film = FakeFilm()
    lead = 0.0125
    clock_at = lambda t: player.pos() - (clock.now - t) if player.playing else 0.0
    saved = picture_fakes(ctl, clock, film, lambda t: clock_at(t) - lead)
    ctl.film_picture_rect = lambda: (0, 0, 640, 360)
    try:
        run_sync(ctl, ctl.sync, "")
        timed = [p for kind, *p in drain(q) if kind == "picture"]
        assert len(timed) == 1 and timed[0][0]["what"] == "film", timed
        # a frame is first seen up to a grab after it showed: half a grab late
        err = (ctl.film_lead - (lead + 0.0035)) * 1000
        assert abs(err) < 2.0, f"lead {ctl.film_lead * 1000:.1f} ms, error {err:+.1f} ms"
        assert abs(player.nudges[-1] - ctl.film_lead) < 1e-9, player.nudges
        # the film's picture is grabbed in the band the stream's is
        assert set(ctl.grab.rects) == {controller.picture_timing.band((0, 0, 640, 360))[0]}, \
            ctl.grab.rects
        ctl.film_picture_rect = lambda: None                 # the film window hidden
        before = ctl.film_lead
        run_sync(ctl, ctl.sync, "")
        assert ctl.film_lead == before and not [p for k, *p in drain(q) if k == "picture"]
        # a still scene names too few frames: looked at again, and timed then
        ctl.film_picture_rect = lambda: (0, 0, 640, 360)
        real, looks = controller.picture_timing.film_lead, []

        def still_first(*a):
            looks.append(1)
            return None if len(looks) == 1 else real(*a)
        try:
            controller.picture_timing.film_lead = still_first
            run_sync(ctl, ctl.sync, "")
            assert len(looks) == 2 and [p for k, *p in drain(q) if k == "picture"], looks
            # never clear: three looks, a line saying so, the lead kept
            controller.picture_timing.film_lead = lambda *a: None
            kept_lead = ctl.film_lead
            run_sync(ctl, ctl.sync, "")
            assert ctl.film_lead == kept_lead and any(
                "could not be timed in 3 tries" in line for line in controller.diagnostics.lines), \
                controller.diagnostics.lines[-3:]
        finally:
            controller.picture_timing.film_lead = real
    finally:
        restore_picture_fakes(saved)
    print(f"film window: its {lead * 1000:.1f} ms picture delay timed after a sync "
          f"({ctl.film_lead * 1000:.1f} ms) and the film run that far ahead")


def test_inexact_sync_made_exact_later():
    # the matcher works in 16 ms steps: a sync its own recording could not
    # refine (a quiet scene) once left the film 21 ms off the stream. The
    # tracker makes it exact, whether or not anything else asks for it
    lines = lambda: controller.diagnostics.lines

    def inexact(by, unclear):
        ctl, stream, player, clock, q = make()
        ctl.watch_enabled = ctl.auto_enabled = False
        stream.coarse, stream.unclear = by, unclear
        return ctl, stream, player, clock, q
    ctl, stream, player, clock, q = inexact(0.0, 0)
    looks = []
    ctl._loopback().on_capture = lambda: looks.append(1)
    run_sync(ctl, ctl.sync, "")
    track(ctl, clock, 10.0)
    n = len(looks)                    # (made sure of, though nothing else asks for looks)
    track(ctl, clock, 60.0)
    assert 1 < len(looks) == n and not player.eased and \
        any("refined to" in line for line in lines()), (looks, player.eased, lines())
    # unclear for the sync and the look after: the looks after that make it exact
    ctl, stream, player, clock, q = inexact(0.021, 2)
    run_sync(ctl, ctl.sync, "")
    assert abs(off(player, stream) - 21) < 1e-3
    track(ctl, clock, 10.0)
    assert abs(off(player, stream)) < 1e-3, f"left {off(player, stream):+.1f} ms off the stream"
    assert len(player.eased) == 1 and abs(player.eased[0] + 0.021) < 1e-9, player.eased
    assert any("made exact" in line and "-21.0 ms" in line for line in lines()), lines()
    # lined up with the stream's picture, it goes where that puts it
    ctl, stream, player, clock, q = inexact(-0.015, 1)
    ctl.film_lead, ctl.stream_key, ctl.line_up = 0.012, "s", "picture"
    ctl.picture_lags = {"s": {"lag": 0.142, "when": "x", "cuts": 9}}
    run_sync(ctl, ctl.sync, "")
    track(ctl, clock, 10.0)
    err = off(player, stream, 0.012 - 0.142)
    assert abs(err) < 1e-3, f"lined up with the picture, the film is {err:+.1f} ms off"
    # never clear: it listens for a while, says so, and the film stays as matched
    ctl, stream, player, clock, q = inexact(0.021, 9999)
    run_sync(ctl, ctl.sync, "")
    track(ctl, clock, controller.TRACK_EXACT_FOR + 60)
    assert not player.eased and abs(off(player, stream) - 21) < 1e-3, player.eased
    assert sum("not made exact" in line for line in lines()) == 1, lines()
    # the stream itself moved 68 ms after the match (a stand-in VLC settling
    # after a seek): followed once the looks after it agree
    ctl, stream, player, clock, q = inexact(0.0, 1)
    run_sync(ctl, ctl.sync, "")
    track(ctl, clock, 10.0, [(0.4, lambda: slipped(stream, -0.068))])
    assert len(player.eased) == 1 and abs(player.eased[0] - 0.068) < 1e-9, player.eased
    assert abs(off(player, stream)) < 1e-3
    # ...but not chased while it keeps moving
    ctl, stream, player, clock, q = inexact(0.0, 1)
    run_sync(ctl, ctl.sync, "")
    began = clock.now
    stream.slip = lambda t: 0.1 * (t - began)
    track(ctl, clock, 3.0)
    assert not player.eased, player.eased
    # a new sync while it listened: what it heard before moves nothing
    ctl, stream, player, clock, q = inexact(0.021, 1)
    run_sync(ctl, ctl.sync, "")
    state = track(ctl, clock, 1.0)
    press(ctl, ctl.resync, "")
    track(ctl, clock, 10.0, state=state)
    assert not player.eased and not any("made exact" in line for line in lines()), \
        (player.eased, lines())
    print("inexact sync: made exact on more of the stream (21 ms put right, on the sound "
          "or the picture; a stream that moved 68 ms since, once the looks agree); left "
          "alone when never clear, while the stream keeps moving, or while a new sync runs")


# ------------------------------------------------- pause with the stream

def watch(ctl, clock, seconds, events=(), state=None, spawn=None):
    """Run watch_step for `seconds` of simulated time, wide searches and
    prefetches in place (or through `spawn`); `events` are (after, fn)
    pairs. Returns the watcher state, to go on from."""
    state = state if state is not None else ctl.watch_state()
    ctl._spawn = spawn or (lambda fn, *a: fn(*a))
    start = clock.now
    todo = sorted(events, key=lambda e: e[0])
    while clock.now - start < seconds:
        while todo and clock.now - start >= todo[0][0]:
            todo.pop(0)[1]()
        clock.now += ctl.watch_step(state)
    for _, fn in todo:
        fn()
    return state


def lines(q):
    return [e[2] for e in drain(q) if e[0] == "watch"]


def watching(rule="balanced"):
    """A synced film with the watcher on, watched for 2 s."""
    ctl, stream, player, clock, q = make()
    ctl.watch_enabled, ctl.watch_rule = True, rule
    run_sync(ctl, ctl.sync, "")
    state = watch(ctl, clock, 2.0)
    assert state["mode"] == "playing" and player.playing
    return ctl, stream, player, clock, q, state


def in_sync(player, stream, off=0.0):
    return player.playing and abs(player.pos() - (stream.pos() + off)) < 1e-6


def test_watch_waits_for_a_sync():
    ctl, stream, player, clock, q = make()
    player.anchor, player.playing = (0.0, clock()), True     # played, never synced
    state = watch(ctl, clock, 2.0)
    stream.pause()
    watch(ctl, clock, 3.0, state=state)
    assert player.playing, "the watcher paused a film no sync had lined up"
    assert lines(q) == [controller.WATCH_LINES["needsync"]]
    stream.play()
    run_sync(ctl, ctl.sync, "")
    watch(ctl, clock, 1.0, state=state)
    assert state["mode"] == "playing" and lines(q)[-1] == "Hearing the film"
    print("watcher: waits for a sync, then hears the film")


def test_watch_pauses_and_resumes():
    ctl, stream, player, clock, q, state = watching()
    drain(q)
    paused_at = {}

    def stop():
        stream.pause()
        paused_at["t"] = clock.now
    watch(ctl, clock, 1.0, [(0.0, stop)], state=state)
    got = drain(q)
    assert not player.playing, "the film played on after the stream paused"
    assert not [e for e in got if e[0] == "swap"], \
        "the stream's window came forward before the pause had lasted"
    assert [e[2] for e in got if e[0] == "watch"] == ["Stream paused"]
    took = player.anchor[1] - paused_at["t"]
    assert took <= 0.35, f"balanced paused {took:.2f} s after the stream did"
    watch(ctl, clock, 10.0, state=state)           # the streamer is away a while
    assert not player.playing
    shown = [e for e in drain(q) if e[0] == "swap"]
    assert shown == [("swap", True, "pause with the stream: the film's sound stopped")], shown
    back = {}

    def resume():
        stream.play()
        back["t"] = clock.now
    watch(ctl, clock, 1.0, [(0.0, resume)], state=state)
    got = drain(q)
    assert in_sync(player, stream), "the film did not play on from where the stream is"
    assert ("swap", False, "pause with the stream: the stream resumed") in got
    resumed = [e[1] for e in got if e[0] == "synced"]
    assert resumed and resumed[0]["source"] == "resume"
    came = player.anchor[1] - back["t"]
    assert came <= 0.45, f"the resume took {came:.2f} s: two looks 0.3 s apart should do"
    print(f"watcher: paused {took:.1f} s after the stream, played on in place "
          f"{came:.1f} s after its return")


def test_watch_listens_for_silence_while_the_film_settles():
    """A resume's seek and trim keep the player correcting for seconds. The
    stream is listened to throughout for silence, against the line the film
    is heading for: a stream that stops dead just after a resume pauses the
    film as fast as at any other time. Nothing else is judged until the
    film is on its line - not talk hiding the film, not drift."""
    ctl, stream, player, clock, q, state = watching()
    player.settle = 5.0                          # every sync_seek: 5 s of corrections
    watch(ctl, clock, 3.0, [(0.0, stream.pause)], state=state)
    assert not player.playing
    watch(ctl, clock, 1.0, [(0.0, stream.play)], state=state)
    assert in_sync(player, stream) and player.settling(), "the film did not resume"
    stopped = {}

    def stop_again():
        stream.pause()
        stopped["t"] = clock.now
    watch(ctl, clock, 1.5, [(0.0, stop_again)], state=state)
    assert not player.playing, \
        "the film played on through a stop that began while it was still settling"
    took = player.anchor[1] - stopped["t"]
    assert took <= 0.35, f"paused {took:.2f} s after a stop that began while settling"
    # the stream plays on while the film settles, the film hidden under
    # talk and looking 0.3 s off: no pause and no correction until settled
    watch(ctl, clock, 1.0, [(0.0, stream.play)], state=state)
    assert in_sync(player, stream) and player.settling()
    seeks = len(player.seeks)
    stream.audible, stream.talk_ncc = False, 0.05
    watch(ctl, clock, 1.5, state=state)
    stream.audible = True
    stream.anchor = (stream.anchor[0] + 0.3, stream.anchor[1])
    watch(ctl, clock, 1.5, state=state)
    assert player.playing and player.settling() and len(player.seeks) == seeks \
        and not player.nudges, "the watcher moved or paused a film that was still settling"
    print(f"watcher: listens for silence while the film settles - paused {took:.1f} s after "
          f"a stop that began mid-correction; talk and drift wait until it is on its line")


def test_watch_shows_the_stream_only_for_a_pause_that_lasts():
    # a pause over within WATCH_SWAP_HOLD - a voice hiding the film for a
    # second, a stall - leaves the windows as they are: live, each one
    # flashed the browser forward and back
    hold = controller.WATCH_SWAP_HOLD
    ctl, stream, player, clock, q, state = watching()
    drain(q)
    watch(ctl, clock, 1.5, [(0.0, stream.pause), (1.0, stream.play)], state=state)
    got = drain(q)
    assert in_sync(player, stream), "the film did not play on after a 1 s stop"
    assert [e[1]["source"] for e in got if e[0] == "synced"] == ["resume"], got
    assert [e[1] for e in got if e[0] == "swap"] == [False], \
        "a 1 s pause brought the stream's window forward"
    watch(ctl, clock, hold + 1.0, state=state)     # ...and none comes later
    assert not [e for e in drain(q) if e[0] == "swap"]
    # one that lasts brings it forward once, WATCH_SWAP_HOLD after the pause
    stream.pause()
    watch(ctl, clock, 0.5, state=state)
    assert not player.playing
    paused = player.anchor[1]
    assert not [e for e in drain(q) if e[0] == "swap"]
    shown_at = None
    while clock.now - paused < hold + 1.0 and shown_at is None:
        watch(ctl, clock, 0.1, state=state)
        if [e for e in drain(q) if e[0] == "swap" and e[1] is True]:
            shown_at = clock.now - paused
    assert shown_at is not None and hold <= shown_at <= hold + 0.3, shown_at
    watch(ctl, clock, 5.0, state=state)
    assert not [e for e in drain(q) if e[0] == "swap"], "sent for the stream's window twice"
    # played by hand before it is due: the pause is over, nothing is sent
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 1.0, state=state)
    assert not player.playing
    drain(q)
    player.anchor, player.playing = (player.pos(), clock()), True   # Play pressed
    watch(ctl, clock, hold + 1.0, state=state)
    assert state["mode"] == "override"
    assert not [e for e in drain(q) if e[0] == "swap" and e[1] is True], \
        "the stream's window came forward over a film the user had played"
    print(f"watcher: a 1 s pause leaves the windows alone; one that lasts shows the "
          f"stream {shown_at:.1f} s in, once; not after a hand on Play")


def test_watch_holds_against_a_voice():
    # a streamer talking through his pause, his voice resembling the film
    # as though it played on: on the 2026-11-04 live test looks like these
    # (ncc 0.40 and more, two agreeing 0.3 s apart) played the film through
    # 77 s of his stops. They do not stand clear of the look's other
    # alignments, as the film's own sound does, and no longer count
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 1.0, state=state)
    assert not player.playing
    drain(q)
    stream.voice_ncc = 0.5
    watch(ctl, clock, 10.0, state=state)
    assert not player.playing, "the film played on a voice over the paused stream"
    assert not [e for e in drain(q) if e[0] == "synced"]
    stream.voice_ncc = None
    back = {}

    def resume():
        stream.play()
        back["t"] = clock.now
    watch(ctl, clock, 1.0, [(0.0, resume)], state=state)
    assert in_sync(player, stream), "the stream's real return was missed"
    came = player.anchor[1] - back["t"]
    assert came <= 0.45, f"the resume took {came:.2f} s"
    # the same voice standing clear, as only the film does, still counts:
    # the gate is clearness, not the voice
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 1.0, state=state)
    stream.voice_ncc, stream.voice_clear = 0.5, 0.5
    watch(ctl, clock, 3.0, state=state)
    assert player.playing
    print("watcher: a voice over a paused stream that only correlates with the film "
          "plays nothing; the stream's return still plays it in 0.3 s")


def test_watch_notices_a_stop_through_a_voice():
    # the streamer stops and talks, and now and then a look passes for the
    # film (ncc 0.5) without standing clear. Each used to restart the count
    # toward a pause, so a stop through talk was noticed late, or here never;
    # such looks now count neither way
    ctl, stream, player, clock, q, state = watching()
    stream.voice_ncc, stream.voice_clear, stream.voice_every = 0.5, 0.1, 2
    stopped = {}

    def stop():
        stream.pause()
        stopped["t"] = clock.now
    watch(ctl, clock, 3.0, [(0.0, stop)], state=state)
    assert not player.playing, "a stop through the streamer's voice was never noticed"
    took = player.anchor[1] - stopped["t"]
    assert took <= 0.8, f"noticed {took:.2f} s after the stop"
    # the film heard only modestly clear (0.2) still counts as heard
    ctl, stream, player, clock, q, state = watching()
    stream.film_clear = 0.2
    watch(ctl, clock, 5.0, state=state)
    assert player.playing, "film standing 0.2 clear was taken for a stop"
    print(f"watcher: a stop through a voice that passes for the film now and then "
          f"noticed in {took:.1f} s; film heard 0.2 clear plays on")


def test_watch_follows_a_resume_past_the_first_look():
    # the stream comes back just short of the far edge of the look back
    # where it stopped: one look hears it there, and by the next one 0.3 s
    # on it has moved past that look's reach. The second look is taken
    # where the first says the stream has got to, so it is not left to a
    # wide search seconds later
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 3.0, state=state)
    assert not player.playing
    back = {}

    def resume():
        stream.anchor = (state["pp"] + 0.95, clock())
        stream.play()
        back["t"] = clock.now
    watch(ctl, clock, 1.0, [(0.0, resume)], state=state)
    assert in_sync(player, stream), "a resume past the first look's reach was lost"
    came = player.anchor[1] - back["t"]
    assert came <= 0.45, f"the resume took {came:.2f} s"
    print(f"watcher: a stream back just past where the first look reaches played "
          f"on in {came:.1f} s")


def test_watch_finds_a_return_near_where_it_would_be():
    # Twitch rejoins live after an ad a second or so from where the stream
    # would be had it played on. Looks there reached 0.4 s either side, so
    # such a return waited seconds for a wide search - or worse: on the PC's
    # live test (2026-11-05) the stream came back 1.13 s behind, where the
    # film's own sound repeats itself 1.13 s on, and a look found only the
    # repeat, standing clear, and played the film 1.1 s off. After a longer
    # pause, the look there reaches 3 s either side now: the real spot is in
    # the look, and it wins
    for off, repeat in ((1.13, None), (1.13, (1.13, 0.45)), (2.5, None)):
        ctl, stream, player, clock, q, state = watching()
        stream.pause()                                   # the ad
        watch(ctl, clock, 38.0, state=state)
        assert not player.playing
        back = {}

        def rejoin():
            played_on = stream.pos() + (clock.now - stream.paused_since)
            stream.anchor = (played_on - off, clock())
            stream.play()
            stream.repeat = repeat
            back["t"] = clock.now
        watch(ctl, clock, 1.0, [(0.0, rejoin)], state=state)
        case = f"{off} s back, repeat {repeat}"
        assert player.playing, f"{case}: the stream's return was missed"
        assert in_sync(player, stream), \
            f"{case}: the film plays {player.pos() - stream.pos():+.2f} s off the stream"
        came = player.anchor[1] - back["t"]
        assert came <= 0.45, f"{case}: the resume took {came:.2f} s"
    print(f"watcher: a stream back 1.13 or 2.5 s from where it would have got to plays "
          f"from there in {came:.1f} s, also where the film repeats itself at that lag")


def test_watch_finds_a_return_just_before_the_stop():
    # the streamer pauses a couple of seconds, goes back a second and a half
    # and plays on: the look back where it stopped reaches 2.6 s behind it,
    # so the stream is found there at once, not seconds later by a wide search
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 2.0, state=state)
    assert not player.playing
    back = {}

    def resume():
        stream.anchor = (state["pp"] - 1.5, clock())
        stream.play()
        back["t"] = clock.now
    watch(ctl, clock, 1.0, [(0.0, resume)], state=state)
    assert in_sync(player, stream), "a stream back 1.5 s before where it stopped was lost"
    came = player.anchor[1] - back["t"]
    assert came <= 0.45, f"the resume took {came:.2f} s"
    print(f"watcher: a stream back 1.5 s before where it stopped plays on in {came:.1f} s")


def test_watch_resumes_near_the_films_start():
    # a stop 2 s into the film: a look reaching 2.6 s back would reach before
    # the film's start, which film_presence answers as quiet, so only a wide
    # search seconds later found the return. Looks stop at the film's start
    ctl, stream, player, clock, q = make()
    stream.anchor = (0.5, clock())
    ctl.watch_enabled = True
    run_sync(ctl, ctl.sync, "")
    state = watch(ctl, clock, 1.5)
    assert state["mode"] == "playing" and player.playing
    stream.pause()
    watch(ctl, clock, 10.0, state=state)
    assert not player.playing
    stopped = state["pp"]
    back = {}

    def resume():
        stream.play()
        back["t"] = clock.now
    watch(ctl, clock, 3.0, [(0.0, resume)], state=state)
    assert in_sync(player, stream), "a stream back 2 s into the film was not followed"
    came = player.anchor[1] - back["t"]
    assert came <= 0.45, f"the resume took {came:.2f} s"
    print(f"watcher: a stop {stopped:.1f} s into the film plays on in {came:.1f} s")


def test_watch_starts_from_the_sync():
    # a film that lands 3 s behind its sync (a slow first seek did, live):
    # the watcher's own looks have not heard it yet, so it pauses - and it
    # knows from the sync where the stream would be by now, so it finds it
    # there at once rather than waiting seconds for a wide search
    ctl, stream, player, clock, q = make()
    ctl.watch_enabled = True
    run_sync(ctl, ctl.sync, "")
    player.anchor = (player.pos() - 3.0, clock())
    drain(q)
    watch(ctl, clock, 3.0)
    got = drain(q)
    assert in_sync(player, stream), "the misplaced film never caught up with the stream"
    resumed = [e[1] for e in got if e[0] == "synced"]
    assert resumed and resumed[-1]["source"] == "resume"
    took = [e[1] for e in got if e[0] == "swap"]
    assert took == [False], took     # over too soon to show the stream for
    print("watcher: a film 3 s behind its sync pauses once and is found where the "
          "sync says the stream is by now, within a second")


def test_watch_leaves_a_quiet_film_alone():
    ctl, stream, player, clock, q, state = watching()
    stream.quiet = True
    stream.pause()
    watch(ctl, clock, 5.0, state=state)
    assert player.playing, "a quiet stretch of film was taken for a pause"
    assert "Film is quiet here" in lines(q)
    print("watcher: the film's own quiet decides nothing")


def test_watch_rules_under_talk_over():
    # talk-over hides the film from every look while the stream plays on,
    # and nothing else tells a stop from it: each rule pauses once "gone" is
    # as likely as it asks. The false pause recovers onto the stream - which
    # played on meanwhile - once the film is heard again
    want = {"instant": (0.3, 0.6), "fast": (0.6, 1.0), "balanced": (1.2, 2.0), "steady": (2.0, 3.0)}
    took = {}
    for rule, (least, most) in want.items():
        ctl, stream, player, clock, q, state = watching(rule)
        stream.audible, stream.talk_ncc = False, 0.2
        start = clock.now
        watch(ctl, clock, 4.0, state=state)
        assert not player.playing, f"{rule} never paused"
        took[rule] = player.anchor[1] - start
        assert least <= took[rule] <= most, f"{rule} paused after {took[rule]:.1f} s"
        stream.audible = True
        watch(ctl, clock, 1.0, state=state)
        assert in_sync(player, stream), f"{rule}: the false pause did not catch up"
    # looks half as often: the same evidence in the same time
    ctl, stream, player, clock, q, state = watching()
    tick, controller.WATCH_TICK = controller.WATCH_TICK, 0.2
    try:
        stream.audible, stream.talk_ncc = False, 0.2
        start = clock.now
        watch(ctl, clock, 4.0, state=state)
        slow = player.anchor[1] - start
    finally:
        controller.WATCH_TICK = tick
    assert abs(slow - took["balanced"]) <= 0.4, (slow, took)
    print("watcher rules: with the film hidden from every look, "
          + ", ".join(f"{r} pauses after {t:.1f} s" for r, t in took.items())
          + f" ({slow:.1f} s at five looks a second); a false pause catches up with the stream")


def test_watch_weighs_evidence():
    """watch_weigh: odds add up over looks, are held within bounds, and a
    minute of film heard is no more to undo than ten seconds of it."""
    weigh, odds = controller.watch_weigh, controller.WATCH_THERE
    for _ in range(600):
        odds = weigh(odds, 0.1, plain=1.3, gone=-0.2)
    assert odds[0] == controller.WATCH_ODDS_LEAST and odds[1] < 0.02, odds
    shut = [odds]
    for _ in range(80):
        shut.append(weigh(shut[-1], 0.1, plain=-1.0, gone=0.3))
    rise = [b[0] - a[0] for a, b in zip(shut, shut[1:])]
    assert all(r >= 0 for r in rise) and shut[-1][0] == controller.WATCH_ODDS_MOST, shut[-1]
    assert shut[10][1] > 0.9, "looks that miss the film did not make it hidden"
    # what the best correlation tells: at the film's place it speaks for the
    # film, elsewhere against it, and more so the higher it stands
    ev = controller.watch_evidence
    assert ev(0.5, True)[1] < ev(0.3, True)[1] < 0 < ev(0.3, False)[1] < ev(0.1, False)[1]
    print("watcher: evidence adds up look by look, bounded both ways")


def heard_by_wave(rule="balanced"):
    """watching(), on a stream whose waveform the film's looks hear."""
    ctl, stream, player, clock, q, state = watching(rule)
    stream.wave = 40.0
    watch(ctl, clock, 3.0, state=state)
    assert ctl._wave_known(state) and player.playing
    return ctl, stream, player, clock, q, state


def test_watch_goes_by_the_waveform():
    """Where the waveform hears the film in this stream, talk that hides the
    film from its spectrum decides nothing, a stop the streamer talks through
    is noticed in a few looks, and a return is placed by two looks of it,
    WATCH_WAVE_GAP apart - at one clear place, not at a loop's many."""
    ctl, stream, player, clock, q, state = heard_by_wave()
    stream.audible, stream.talk_ncc = False, 0.05
    watch(ctl, clock, 20.0, state=state)
    assert player.playing, "paused under talk the waveform heard the film through"
    took = {}
    for rule in ("instant", "fast", "balanced", "steady"):
        ctl, stream, player, clock, q, state = heard_by_wave(rule)
        stream.voice_ncc, stream.voice_clear = 0.2, 0.05        # talked through
        stop = clock.now
        watch(ctl, clock, 1.0, [(0.0, stream.pause)], state=state)
        assert not player.playing, f"{rule} played on through a stop"
        took[rule] = player.anchor[1] - stop
    assert took["instant"] <= took["fast"] <= took["balanced"] <= took["steady"] <= 0.41, took
    assert took["instant"] < took["steady"] and took["balanced"] >= 0.15, took
    # a voice, however like the film it sounds: nothing to the waveform's looks
    # beyond what the spectrum's own gates let by (test_watch_holds_against_a_voice)
    stream.voice_ncc = 0.5
    watch(ctl, clock, 10.0, state=state)
    assert not player.playing, "a voice played the film"
    stream.wave_next = 0.9 * stream.wave                        # back in a loop of music:
    stream.film_clear, stream.weak_until = 0.1, 99.0            # as good in several places
    watch(ctl, clock, 1.0, [(0.0, stream.play)], state=state)
    assert not player.playing, "played from one of several places as good"
    stream.wave_next, back = 5.0, clock.now
    watch(ctl, clock, 0.6, state=state)
    came = player.anchor[1] - back
    assert in_sync(player, stream) and came <= 0.25, f"the return took {came:.2f} s"
    assert ctl._wave_known(state), "a return the waveform heard cost it its word"
    print(f"watcher, by the waveform: 20 s of talk over the film ignored; a stop talked through "
          f"noticed in {took['balanced']:.1f} s, a return played in {came:.1f} s once it is "
          f"clear where")


def test_watch_follows_a_skip_by_the_waveform():
    """A streamer who skips ten seconds: the film pauses, and plays from
    there as soon as two looks of the waveform agree on it - not after the
    four seconds a wide search listens for. On and back alike; not on a look
    that stands no higher than a voice might."""
    took = []
    for skip in (10.0, -10.0, 25.0):
        ctl, stream, player, clock, q, state = heard_by_wave()
        stream.weak_until = 99.0                  # no wide search finds it
        jumped = clock.now
        stream.anchor = (stream.anchor[0] + skip, stream.anchor[1])
        watch(ctl, clock, 3.0, state=state)
        assert in_sync(player, stream), f"a skip of {skip:+.0f} s was not followed"
        took.append(player.anchor[1] - jumped)
        assert took[-1] <= 1.5, f"a skip of {skip:+.0f} s took {took[-1]:.1f} s"
    ctl, stream, player, clock, q, state = heard_by_wave()
    stream.weak_until, stream.wave, stream.film_clear = 99.0, controller.WATCH_SKIP_Z - 1.0, 0.1
    stream.anchor = (stream.anchor[0] + 10.0, stream.anchor[1])
    watch(ctl, clock, 3.0, state=state)
    assert not player.playing, "a faint look 10 s off moved the film there"
    # a held note, a bare loop: no waveform of its own to miss
    for own in ((9.0, 0.0, 5.0), (40.0, 0.0, 38.0)):
        ctl, stream, player, clock, q, state = heard_by_wave()
        stream.wave_heard, stream.film_clear, stream.own_wave = False, 0.1, own
        watch(ctl, clock, 20.0, state=state)
        assert player.playing and ctl._wave_known(state), "a held note was taken for a stop"
    # a stream that slips 45 ms under a voice: a low match there is the film's...
    ctl, stream, player, clock, q, state = heard_by_wave()
    stream.audible, stream.wave = False, 5.6
    slipped(stream, 0.045)
    watch(ctl, clock, 3.0, state=state)
    assert player.playing, "a slip under a voice was taken for a stop"
    # music made of samples repeats to the sample: a third of a second off the
    # film's place, a quarter as high as the film stands there, it is the loop
    ctl, stream, player, clock, q, state = heard_by_wave()
    stream.weak_until, stream.film_clear = 99.0, 0.1
    stream.wave = 0.25 * stream.wave
    stream.anchor = (stream.anchor[0] + 0.34, stream.anchor[1])
    seeks = len(player.seeks)
    watch(ctl, clock, 1.0, state=state)
    assert len(player.seeks) == seeks, "the film was moved onto a loop of its music"
    print("watcher: skips of +10, -10 and +25 s followed in "
          + ", ".join(f"{t:.1f}" for t in took) + " s by the waveform")


def test_watch_believes_the_waveform_only_while_it_hears():
    """The waveform's misses count only on a stream it hears. Another copy
    of the film - heard by its spectrum, clearly, and not by its waveform -
    pauses nothing and ends that; a pause on its word that was no stop ends
    it for WATCH_WAVE_DOUBT, twice as long the next time."""
    ctl, stream, player, clock, q, state = heard_by_wave()
    stream.wave_heard = False                     # the stream goes over to another copy
    watch(ctl, clock, 5.0, state=state)
    assert player.playing and not ctl._wave_known(state), "another copy was taken for a stop"
    stream.audible = False                        # talk hides it a moment: the slow evidence
    watch(ctl, clock, 0.8, state=state)
    assert player.playing, "a copy the waveform does not hear was paused on its word"
    stream.audible = stream.wave_heard = True     # back to the first copy
    watch(ctl, clock, 8.0, state=state)
    assert ctl._wave_known(state)
    # the film's own hiccup - its player froze for 2 s - is no mistake of the waveform's
    player.anchor = (player.pos() - 2.0, clock())
    watch(ctl, clock, 3.0, state=state)
    assert in_sync(player, stream) and state["wave_wrong"] == 0 and ctl._wave_known(state)
    for n in (1, 2):
        # the film's dialogue with other music: a cue neither hears
        stream.audible = stream.wave_heard = False
        watch(ctl, clock, 0.8, state=state)
        assert not player.playing
        stream.audible = stream.wave_heard = True
        watch(ctl, clock, 10.0, state=state)
        assert in_sync(player, stream) and state["wave_wrong"] == n
        assert not ctl._wave_known(state), "believed again at once after a pause that was no stop"
        doubt = controller.WATCH_WAVE_DOUBT * 2 ** (n - 1)
        watch(ctl, clock, doubt - 20.0, state=state)
        assert not ctl._wave_known(state)
        watch(ctl, clock, 20.0, state=state)
        assert ctl._wave_known(state), "never believed again"
    print("watcher: the waveform is believed only on a stream it hears - another copy pauses "
          "nothing, a pause of its that was no stop silences it for 2 minutes, then 4")


def test_watch_hears_empty_stretches():
    """A stretch of the stream far quieter than it carries the film has no
    film in it, whatever the correlations say - but not an underrun's gap,
    nor a film that is itself quiet there."""
    ctl, stream, player, clock, q, state = watching()
    P, A = controller.audio_matcher.Presence, controller.audio_matcher
    look, hop = np.zeros(9600, np.float32), A.HOP_S
    real, above = controller.film_levels, np.zeros(34)
    controller.film_levels = lambda path, samples, sr, at: above
    try:
        heard = P("heard", 0.0, 0.8, 0.0, 1.0, 0.5)
        for i in range(30):                       # the stream 6 dB louder than the file, +-3 dB
            above = 6.0 + 3.0 * np.sin(np.arange(34) + i)
            state["weighed"] = 10.0 + 0.1 * i
            assert ctl._watch_empty(state, heard, None, "f", look, 16000, 0.0, 10.1 + 0.1 * i) == 0.0
        ducked, gap, stop = above - 15.0, above.copy(), above.copy()
        gap[20:23] = -90.0                        # 90 ms of nothing: 3 whole frames
        stop[24:] = -30.0                         # 0.16 s of a quiet room, up to now
        state["weighed"] = 20.0
        for x, want in ((ducked, 0), (gap, 0), (stop, 6)):
            above = x
            got = ctl._watch_empty(state, heard, None, "f", look, 16000, 0.0, 20.1)
            assert abs(got - want * hop) < 1e-9, (got / hop, want)
        assert abs(state["empty"] - (20.1 + 24 * hop)) < 1e-9
    finally:
        controller.film_levels = real
    # before it pauses, the stretch is listened to alone: the film in it
    # says the stream was turned down
    kept, asked = A.film_presence, []
    state["place"] = 0.0 - 20.1                   # (the film's place is where it plays)
    try:
        for state_of, ncc, clear, want in (("heard", 0.7, 0.5, True), ("heard", 0.5, 0.1, False),
                                           ("missing", 0.1, 0.0, False)):
            def alone(path, samples, sr, at, **kw):
                asked.append((len(samples), round(at, 3)))
                return P(state_of, 0.0, ncc, 0.0, 1.0, clear)
            A.film_presence = alone
            got = ctl._watch_turned_down(state, "f", look, 16000, 0.0, 20.1,
                                         controller.WATCH_RULES["balanced"])
            assert got is want, (state_of, clear, got)
    finally:
        A.film_presence = kept
    assert asked[0] == (9600 - int(0.3 * 16000), 0.3), asked[0]
    # film_levels itself: a stream 10 dB under the file, silent from half way
    rng = np.random.default_rng(3)
    film = (0.1 * rng.standard_normal(20 * A.SR)).astype(np.float32)
    kept, A.film_block = A.film_block, lambda path, start: A._FilmBlock(0.0, film)
    try:
        i = 5 * A.SR
        x = film[i:i + 9600] * 10 ** -0.5
        x[4800:] *= 1e-3
        for samples in (x, np.stack([x, x], 1)):
            lv = controller.film_levels("f", samples, A.SR, 5.0)
            assert abs(np.median(lv[:14]) + 10.0) < 2.5 and lv[22:].max() < -60.0, lv
    finally:
        A.film_block = kept
    print("watcher: 0.1 s and more of a stream far quieter than the film would be counts as "
          "empty; ducking and a 90 ms gap do not")


def test_watch_obeys_play_by_hand():
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 1.0, state=state)
    assert not player.playing
    player.anchor, player.playing = (player.pos(), clock()), True   # Play pressed
    watch(ctl, clock, 3.0, state=state)
    assert player.playing, "the watcher paused a film the user had just played"
    assert state["mode"] == "override"
    assert controller.WATCH_LINES["override"] in lines(q)
    stream.play()
    run_sync(ctl, ctl.sync, "")                    # a sync lines it up: heard again
    watch(ctl, clock, 0.5, state=state)
    assert state["mode"] == "playing"
    stream.pause()
    watch(ctl, clock, 1.0, state=state)
    assert not player.playing, "following again once heard: it should pause"
    print("watcher: a hand on Play is obeyed until the film is heard again")


def test_watch_corrects_drift():
    ctl, stream, player, clock, q, state = watching()
    player.anchor = (player.pos() + 0.13, clock())             # 0.13 s ahead
    n = len(player.seeks)
    watch(ctl, clock, 8.0, state=state)
    assert len(player.seeks) == n + 1, "drift over 0.1 s was not corrected once"
    assert in_sync(player, stream)
    assert any("corrected -0.13 s drift" in m for m in statuses(q))
    slipped(stream, 0.06)                                      # and 60 ms: lips show it
    n = len(player.seeks)
    watch(ctl, clock, 4.0, state=state)
    assert len(player.seeks) == n, "moved on 4 s of sound"
    watch(ctl, clock, 4.0, state=state)
    assert len(player.seeks) == n + 1 and in_sync(player, stream)
    player.anchor = (player.pos() + 0.02, clock())             # about what looks are good to
    n = len(player.seeks)
    watch(ctl, clock, 12.0, state=state)
    assert len(player.seeks) == n, "20 ms was 'corrected' by looks"
    # heard, but not standing clear of other alignments - a voice that
    # passes for the film - moves nothing, however far off it says it is
    player.anchor = (player.pos() + 0.24, clock())
    stream.film_clear = 0.1
    n = len(player.seeks)
    watch(ctl, clock, 8.0, state=state)
    assert len(player.seeks) == n, "an unclear look moved the film"
    stream.film_clear = 0.5
    watch(ctl, clock, 8.0, state=state)
    assert len(player.seeks) == n + 1 and in_sync(player, stream)
    print("watcher: 0.13 s and 0.06 s of drift corrected, 0.02 s left alone, and drift "
          "only an unclear look reports left alone too")


def test_watch_judges_drift_by_the_centre():
    """A film with a centre channel of its own: drift is judged by the
    centre, where the dialogue lines up, not by the mix, whose music the
    stream's copy of the film can place elsewhere (on the 2026-11-12
    replay, judged by whichever sound answered, the film went onto the
    music and back again and again)."""
    ctl, stream, player, clock, q, state = watching()
    stream.centre, stream.mix_misses = (0.6, 0.5), 4      # a copy that sounds different:
    watch(ctl, clock, 85.0, state=state)                  # the centre comes to be heard
    assert ctl._centre_count["on"], ctl._centre_count
    stream.mix_misses, stream.mix_lag = 0, 0.25           # the mix answers, 0.25 s off
    n = len(player.seeks)
    watch(ctl, clock, 6.0, state=state)
    assert len(player.seeks) == n and in_sync(player, stream), \
        "the mix's music moved the film off the dialogue"
    player.anchor = (player.pos() + 0.13, clock())        # real drift: the centre hears it
    watch(ctl, clock, 8.0, state=state)
    assert len(player.seeks) == n + 1 and in_sync(player, stream), \
        "drift the centre heard was not corrected to it"
    stream.centre = (0.2, 0.5)                            # the centre doesn't hear the film
    player.anchor = (player.pos() + 0.13, clock())
    n = len(player.seeks)
    watch(ctl, clock, 8.0, state=state)
    assert len(player.seeks) == n, "a look whose centre missed the film moved it"
    assert state["mode"] == "playing"
    stream.centre = None                                  # a stretch whose centre is silent
    watch(ctl, clock, 8.0, state=state)
    assert len(player.seeks) == n, "with no centre to judge by, the mix's music moved the film"
    print("watcher: drift judged by the film's centre - the mix's music 0.25 s off moves "
          "nothing, 0.13 s the centre hears is corrected, a look the centre misses counts "
          "neither way, nor does one from a stretch with no centre")


def test_watch_listens_to_the_centre_once_the_copies_differ():
    """A film with a centre channel of its own is heard by its mix alone,
    as a stereo film is, until its centre has matched the stream clearly
    better than its mix on enough looks - the stream's copy sounds
    different, its music elsewhere - and from then on by the better of the
    two, for as long as the film is open. A copy that matches never gets
    there. Looks for a stopped stream's return hear the mix alone either way,
    and so does the look that ends a Play by hand."""
    def stretch_where_the_mix_misses(ctl, stream, player, clock, state):
        stream.mix_misses = 1             # the mix misses every look, the centre hears it
        watch(ctl, clock, 3.0, state=state)
        paused = not player.playing
        stream.mix_misses = 0
        watch(ctl, clock, 4.0, state=state)  # (a paused film plays again on the mix)
        return paused

    ctl, stream, player, clock, q, state = watching()      # a copy that matches
    stream.centre = (0.6, 0.5)
    watch(ctl, clock, 100.0, state=state)
    assert not ctl._centre_count["on"] and player.playing
    assert stretch_where_the_mix_misses(ctl, stream, player, clock, state), \
        "a copy that matched was heard by its centre"
    assert stream.wide_centre and not any(stream.wide_centre), stream.wide_centre
    stream.mix_lag = 0.25                                  # the mix 0.25 s off, the centre not:
    n = len(player.seeks)                                  # judged by the mix, as before
    watch(ctl, clock, 8.0, state=state)
    assert len(player.seeks) == n + 1 and in_sync(player, stream, 0.25), \
        "before its centre counts, a film's drift was not judged by its mix"

    ctl, stream, player, clock, q, state = watching()      # a copy that differs
    stream.centre, stream.mix_misses = (0.6, 0.5), 4
    watch(ctl, clock, 60.0, state=state)
    assert not ctl._centre_count["on"], "the centre was listened to before the count was in"
    watch(ctl, clock, 25.0, state=state)
    assert ctl._centre_count["on"] and player.playing, ctl._centre_count
    said = [m for m in controller.diagnostics.lines if "listening to it as well" in m]
    assert len(said) == 1, controller.diagnostics.lines
    assert not stretch_where_the_mix_misses(ctl, stream, player, clock, state), \
        "the centre heard the film, yet it paused"
    del stream.wide_centre[:]
    stream.pause()                                         # a stop: looks for its return
    watch(ctl, clock, 3.0, state=state)
    assert not player.playing
    stream.mix_misses = 1                                  # back, but only the centre hears it,
    stream.play()                                          # as the user plays the film in step
    player.anchor, player.playing = (stream.pos(), clock()), True
    watch(ctl, clock, 0.2, state=state)
    assert state["mode"] == "override", state["mode"]
    watch(ctl, clock, 2.0, state=state)
    assert state["mode"] == "override", "a look only the centre heard ended a Play by hand"
    stream.mix_misses = 0
    watch(ctl, clock, 1.0, state=state)
    assert state["mode"] == "playing"
    assert stream.wide_centre and not any(stream.wide_centre), stream.wide_centre
    ctl.load_file("film2.mkv")                             # another film (or this one again):
    assert ctl._centre_count is None                       # counted afresh
    stream.film = "film2.mkv"
    run_sync(ctl, ctl.sync, "")
    watch(ctl, clock, 1.0, state=state)
    assert ctl._centre_count["path"] == "film2.mkv" and not ctl._centre_count["on"]
    print("watcher: a film's centre is listened to once it beats the mix on enough looks "
          "(a copy that sounds different), never for a copy that matches nor before the "
          "count is in, and afresh for another film; a stopped stream's return and the end "
          "of a Play by hand are heard by the mix alone")


def test_wide_search_looks_in_the_centre_once_the_copies_differ():
    """A wide search looks for the stream in the film's mix, until the film
    is heard by its centre as well (the stream's copy has its music
    elsewhere): from then on in its centre alone. In the mix such a stream
    is found where the file has the music it carries, seconds from where it
    is, and the film would play from there (live, 2026-11-22: 9.2 s ahead)."""
    def lose_and_find(ctl, stream, player, clock, state):
        del stream.find_centre[:]
        stream.pause()
        watch(ctl, clock, 3.0, state=state)
        assert not player.playing
        stream.anchor = (stream.pos() + 20.0, clock())     # back 20 s on: past the close looks
        stream.play()
        watch(ctl, clock, 12.0, state=state)
        return list(stream.find_centre)

    ctl, stream, player, clock, q, state = watching()      # a copy that matches
    stream.centre = (0.6, 0.5)
    watch(ctl, clock, 100.0, state=state)
    assert not ctl._centre_count["on"]
    asked = lose_and_find(ctl, stream, player, clock, state)
    assert in_sync(player, stream) and asked and not any(asked), \
        f"a copy that matched was to be searched by its mix: {asked}"

    ctl, stream, player, clock, q, state = watching()      # a copy that differs
    stream.centre, stream.mix_misses = (0.6, 0.5), 4
    watch(ctl, clock, 85.0, state=state)
    assert ctl._centre_count["on"] and player.playing, ctl._centre_count
    stream.music_lag = 9.2                                 # its mix finds the music, 9.2 s on
    asked = lose_and_find(ctl, stream, player, clock, state)
    assert asked and all(asked), f"heard by its centre, yet searched by its mix: {asked}"
    assert in_sync(player, stream), \
        f"the film plays {player.pos() - stream.pos():+.1f} s from the stream, on its music"
    assert "found by a wide search" in controller.diagnostics.lines[-1], \
        controller.diagnostics.lines[-1]
    print(f"watcher: a wide search looks in the film's centre once the copies differ "
          f"({len(asked)} searches, the film back in step), in its mix until then")


def differing_copy():
    """A synced film, watched until it is heard by its centre as well (the
    stream's copy sounds different) and is on the stream's time:
    WATCH_LINE_SINCE after the sync."""
    ctl, stream, player, clock, q, state = watching()
    stream.centre, stream.mix_misses = (0.6, 0.5), 4
    watch(ctl, clock, 85.0, state=state)
    assert ctl._centre_count["on"] and player.playing, ctl._centre_count
    assert not ctl._on_line(clock.now), "on the stream's time 87 s after a sync"
    watch(ctl, clock, controller.WATCH_LINE_SINCE - 80.0, state=state)
    assert ctl._on_line(clock.now) and in_sync(player, stream)
    return ctl, stream, player, clock, q, state


def test_watch_holds_its_place_through_displaced_sound():
    """A copy that sounds different can carry a stretch of the film's sound
    a second or two from where the file has it, its picture on the film's
    own time (live, 2026-11-23: 2.0 s through 38:15-39:55 of one film, and
    the film played from there). A film that was on the stream's time holds
    its place: a search finds the sound that near, looks listen at that
    offset too, and the film plays on in step - without a pause."""
    ctl, stream, player, clock, q, state = differing_copy()
    seeks = len(player.seeks)
    stream.sound_lag = -2.0
    watch(ctl, clock, 20.0, state=state)
    assert player.playing and in_sync(player, stream) and len(player.seeks) == seeks, \
        f"the film left the stream for its sound: {player.pos() - stream.pos():+.2f} s"
    assert ctl._disp is not None and abs(ctl._disp["d"] + 2.0) < 1e-6, ctl._disp
    said = [m for m in controller.diagnostics.lines if "holding its place" in m]
    assert len(said) == 1 and "-2.00 s" in said[0], said
    assert not any(m.startswith("watch: paused") for m in controller.diagnostics.lines[-3:])
    # the stretch ends: heard at its own place again, the offset is forgotten
    stream.sound_lag = 0.0
    watch(ctl, clock, controller.WATCH_DISP_LAPSE + 3.0, state=state)
    assert in_sync(player, stream) and len(player.seeks) == seeks
    stream.sound_lag = -2.0                    # ...and found afresh in another such stretch
    watch(ctl, clock, 3.0, state=state)
    assert ctl._disp is not None and in_sync(player, stream)
    # a stop inside the stretch is still a stop, and its return is placed by
    # the stream, not by its sound: 3 s behind where it would be, not 5
    stream.silent = True
    stream.pause()
    watch(ctl, clock, 3.0, state=state)
    assert not player.playing, "a stop inside the stretch went unnoticed"
    stream.play()
    watch(ctl, clock, 8.0, state=state)
    assert in_sync(player, stream), \
        f"back from a stop, the film plays {player.pos() - stream.pos():+.2f} s from the stream"
    assert "its sound -2.00 s from the film's here" in controller.diagnostics.lines[-1], \
        controller.diagnostics.lines[-1]
    print("watcher: a film on the stream's time holds its place through a stretch whose sound "
          "sits 2 s off - no pause, no move; a stop inside it is noticed and its return placed "
          "by the stream")


def test_watch_follows_its_sound_once_off_the_streams_time():
    """Holding its place is for a film known to be on the stream's time:
    heard at its own place lately. Not heard there for WATCH_LINE_KEEP, it
    is found by its sound again, as before - a film that is itself a second
    or two off the stream (a streamer who skipped) must not hold that. And
    a copy that sounds like the file never holds at all."""
    ctl, stream, player, clock, q, state = differing_copy()
    stream.anchor = (stream.pos() + 1.5, clock())         # the stream skips 1.5 s on, for good
    watch(ctl, clock, controller.WATCH_LINE_KEEP - 5.0, state=state)
    assert player.playing and abs(player.pos() - stream.pos() + 1.5) < 1e-6, \
        "the skip was to be taken for displaced sound at first"
    watch(ctl, clock, 20.0, state=state)
    assert in_sync(player, stream), \
        f"still {player.pos() - stream.pos():+.2f} s off after the film was not heard at its place"
    # a copy that matches: no centre listened to, no holding - found by its sound at once
    ctl, stream, player, clock, q, state = watching()
    stream.centre = (0.6, 0.5)
    watch(ctl, clock, 60.0, state=state)
    assert not ctl._centre_count["on"]
    stream.anchor = (stream.pos() + 1.5, clock())
    watch(ctl, clock, 10.0, state=state)
    assert in_sync(player, stream) and ctl._disp is None, \
        f"{player.pos() - stream.pos():+.2f} s off, disp {ctl._disp}"
    print(f"watcher: a film not heard at its own place for {controller.WATCH_LINE_KEEP:.0f} s "
          f"follows its sound again; a copy that matches follows it at once")


def test_watch_places_a_return_no_stopped_stream_could_make():
    """With no offset known, a paused film whose sound comes back where no
    stream that merely stopped can be - ahead of where it would be had it
    played on - is played from where the stream is by its own time."""
    ctl, stream, player, clock, q, state = differing_copy()
    stream.audible = False                    # talk hides the film: looks and searches hear nothing
    watch(ctl, clock, 4.0, state=state)
    assert not player.playing and ctl._disp is None
    stream.audible, stream.sound_lag = True, 1.5
    watch(ctl, clock, 8.0, state=state)
    assert in_sync(player, stream), \
        f"the film plays {player.pos() - stream.pos():+.2f} s from the stream, on its sound"
    assert "its sound +1.50 s from the film's here" in controller.diagnostics.lines[-1], \
        controller.diagnostics.lines[-1]
    # behind by no more than the time since it was heard: a stream that stopped. Followed
    ctl, stream, player, clock, q, state = differing_copy()
    stream.pause()
    watch(ctl, clock, 3.0, state=state)
    stream.play()
    watch(ctl, clock, 6.0, state=state)
    assert in_sync(player, stream) and ctl._disp is None
    print("watcher: a return ahead of where the stream would be is placed on the film's own "
          "time; one behind by no more than the pause is followed")


def test_auto_mode_leaves_displaced_sound_alone():
    """Auto mode moves the film onto the sound it finds a little way off.
    For a film Pause with the stream has on the stream's time, in a copy
    that sounds different, that sound is displaced, not drift: left alone,
    and remembered for the watcher's looks. Moved onto it, the film left
    the stream (live, 2026-11-22: -1.9 s at film 38:18, a 41 s pause after)."""
    ctl, stream, player, clock, q, state = differing_copy()
    seeks = len(player.seeks)
    stream.sound_lag = -2.0
    clock.now += ctl.auto_step(new_state())
    assert len(player.seeks) == seeks and in_sync(player, stream), \
        f"auto mode moved the film {player.pos() - stream.pos():+.2f} s, onto displaced sound"
    assert ctl._disp is not None and abs(ctl._disp["d"] + 2.0) < 1e-6, ctl._disp
    watch(ctl, clock, 5.0, state=state)       # ...and the watcher holds by it, no search needed
    assert player.playing and in_sync(player, stream) and len(player.seeks) == seeks
    # a copy that matches, heard by its mix alone: found 2 s off, the film is 2 s off. Moved
    ctl, stream, player, clock, q, state = watching()
    stream.centre = (0.6, 0.5)
    watch(ctl, clock, 60.0, state=state)
    stream.sound_lag = -2.0
    clock.now += ctl.auto_step(new_state())
    assert abs(player.pos() - stream.pos() + 2.0) < 0.01 and ctl._disp is None, \
        f"{player.pos() - stream.pos():+.2f} s"
    # ...and so is a copy that differs with the watcher switched off
    ctl, stream, player, clock, q, state = differing_copy()
    ctl.watch_enabled = False
    stream.sound_lag = -2.0
    clock.now += ctl.auto_step(new_state())
    assert abs(player.pos() - stream.pos() + 2.0) < 0.01, f"{player.pos() - stream.pos():+.2f} s"
    print("auto mode: displaced sound in a copy that differs is left alone while the watcher "
          "has the film on the stream's time; otherwise corrected as ever")


def followed_its_sound(why, since=0):
    """Whether the log says, from line `since` on, that the film's time on
    the stream started afresh for `why`."""
    return any(f"the film follows its sound ({why})" in m
               for m in controller.diagnostics.lines[since:])


def test_watch_does_not_hold_a_film_put_where_its_sound_is():
    """The hold is for a film that came to its place along the stream's own
    time. One put where its sound is may stand on displaced sound - and,
    held, takes the stream itself for the displaced sound once that sound
    moves on (live, 2026-11-23: back from a 6 s stop at 54:29 of one film,
    where the stream's copy has its sound 2 s ahead for a few seconds, the
    film played from that sound and then held the place, 1.9 s ahead and
    still held 18 s on). After a return that follows its sound the film is
    not held for WATCH_LINE_SINCE: it is found by its sound, as before the
    hold."""
    ctl, stream, player, clock, q, state = differing_copy()
    log = controller.diagnostics.lines
    stream.pause()                               # a real stop...
    watch(ctl, clock, 6.0, state=state)
    assert not player.playing
    stream.sound_lag = 2.0                       # ...back with its sound 2 s ahead for a while
    stream.play()
    n = len(log)
    watch(ctl, clock, 6.0, state=state)
    assert player.playing and abs(player.pos() - stream.pos() - 2.0) < 1e-6, \
        "back from a real stop only its sound says where the stream is"
    assert followed_its_sound("a return", n) and not ctl._on_line(clock.now), log[n:]
    n = len(log)
    stream.sound_lag = 0.0                       # the sound is where the stream is again
    watch(ctl, clock, 8.0, state=state)
    assert in_sync(player, stream), \
        f"8 s after its sound moved on the film plays {player.pos() - stream.pos():+.2f} s off"
    assert not any("holding its place" in m or "from the film's here" in m for m in log[n:]), \
        log[n:]
    # a displaced stretch met meanwhile is followed, as before the hold...
    watch(ctl, clock, controller.WATCH_LINE_KEEP, state=state)
    assert not ctl._on_line(clock.now), "held again a minute after it followed its sound"
    stream.sound_lag = -1.5
    watch(ctl, clock, 10.0, state=state)
    assert player.playing and abs(player.pos() - stream.pos() + 1.5) < 1e-6, \
        f"{player.pos() - stream.pos():+.2f} s"
    stream.sound_lag = 0.0
    watch(ctl, clock, 10.0, state=state)
    assert in_sync(player, stream)
    # ...and WATCH_LINE_SINCE after the last such return the film holds its place again
    watch(ctl, clock, controller.WATCH_LINE_SINCE, state=state)
    assert ctl._on_line(clock.now)
    seeks = len(player.seeks)
    stream.sound_lag = -2.0
    watch(ctl, clock, 20.0, state=state)
    assert in_sync(player, stream) and len(player.seeks) == seeks, \
        f"{player.pos() - stream.pos():+.2f} s"
    print(f"watcher: a film back from a stop on displaced sound is not held there - in step "
          f"8 s after the sound moved on; held again {controller.WATCH_LINE_SINCE:.0f} s after "
          f"it last followed its sound")


def test_watch_takes_a_stop_inside_a_wide_search_for_a_stop():
    """How far behind a stopped stream can be is measured to the end of the
    recording it is found in: the stop can lie inside a wide search's 4 s.
    Measured to its start, a 2.6 s stop found so read as sound no stopped
    stream could make, and the film played from where the stream would be
    had it never stopped - ahead by the stop (a replay of the 2026-11-23
    recording, three returns in a row from 38:48)."""
    ctl, stream, player, clock, q, state = differing_copy()
    stream.mix_misses = 1                        # the mix hears nothing here: no near look will do
    watch(ctl, clock, 5.0, state=state)
    assert player.playing and ctl._on_line(clock.now)
    stream.silent = True
    stream.pause()
    watch(ctl, clock, 2.6, state=state)
    assert not player.playing
    stream.play()
    watch(ctl, clock, 8.0, state=state)
    last = controller.diagnostics.lines[-1]
    assert "found by a wide search" in last, last
    assert in_sync(player, stream), \
        f"back from a 2.6 s stop the film plays {player.pos() - stream.pos():+.2f} s off: {last}"
    assert "from the film's here" not in last and ctl._disp is None, (last, ctl._disp)
    # a look's 0.6 s holds no such stop: sound that far behind is displaced
    # there, and the film is placed by the stream's own time
    ctl, stream, player, clock, q, state = differing_copy()
    now = clock()
    state["heard"], state["stop_t0"] = (stream.pos(now), now), now + 0.1
    t0 = now + 0.7
    where = stream.pos(t0) - 2.6
    at, note, kept = ctl._watch_place(state, where, t0, controller.WATCH_LOOK)
    assert abs(at - stream.pos(t0)) < 1e-9 and kept and "-2.60 s" in note, (at - where, note)
    print("watcher: a stream 2.6 s behind in a wide search's 4 s stopped inside them - the film "
          "plays from its sound; that far behind in a look's 0.6 s, the sound is displaced")


def test_a_move_onto_its_sound_starts_the_films_time_afresh():
    """Auto mode, a sync and a hand on Play put the film where its sound is
    (or where the user wants it), as a return that follows its sound does:
    the film is not held to that place until WATCH_LINE_SINCE on. A trim
    along its own time - auto mode, within WATCH_DISP_TOL - leaves it on
    the stream's time."""
    tol = controller.WATCH_DISP_TOL
    ctl, stream, player, clock, q, state = differing_copy()
    player.anchor = (player.pos() + 0.3, clock())             # 0.3 s of drift
    ctl.auto_step(new_state())
    assert in_sync(player, stream) and ctl._on_line(clock.now) and not followed_its_sound("auto mode")
    stream.anchor = (stream.pos() + 5.0, clock())             # the streamer skips 5 s on
    ctl.auto_step(new_state())
    assert in_sync(player, stream) and not ctl._on_line(clock.now)
    assert followed_its_sound("auto mode"), controller.diagnostics.lines[-3:]
    watch(ctl, clock, controller.WATCH_LINE_KEEP, state=state)
    stream.sound_lag = -2.0                      # ...so sound 2 s off is drift again: corrected
    ctl.auto_step(new_state())
    assert abs(player.pos() - stream.pos() + 2.0) < 0.01 and ctl._disp is None, \
        f"{player.pos() - stream.pos():+.2f} s"

    # a sync while the watcher has the film paused
    ctl, stream, player, clock, q, state = differing_copy()
    stream.pause()
    watch(ctl, clock, 3.0, state=state)
    assert not player.playing
    stream.play()
    run_sync(ctl, ctl.sync, "")
    watch(ctl, clock, 1.0, state=state)
    assert in_sync(player, stream) and state["mode"] == "playing"
    assert followed_its_sound("a sync") and not ctl._on_line(clock.now)
    watch(ctl, clock, controller.WATCH_LINE_SINCE - 10.0, state=state)
    assert not ctl._on_line(clock.now)
    watch(ctl, clock, 12.0, state=state)
    assert ctl._on_line(clock.now), "not on the stream's time 3 minutes after a sync"

    # Play pressed while the stream is stopped
    ctl, stream, player, clock, q, state = differing_copy()
    stream.pause()
    watch(ctl, clock, 3.0, state=state)
    assert not player.playing
    player.anchor, player.playing = (player.pos(), clock()), True
    watch(ctl, clock, 1.0, state=state)
    assert state["mode"] == "override" and followed_its_sound("played by hand")
    assert not ctl._on_line(clock.now) and ctl._line_since is None
    print(f"watcher: the film's time on the stream starts afresh at an auto correction over "
          f"{tol} s, a sync and a hand on Play - not at a trim of 0.3 s")


def test_watch_finds_a_far_jump():
    ctl, stream, player, clock, q, state = watching()
    windows = []
    hear = controller.audio_matcher.find_match_audio

    def find(path, feats, lo=None, hi=None, progress=None, **kw):
        windows.append((lo, hi))
        return hear(path, feats, lo, hi, progress, **kw)
    controller.audio_matcher.find_match_audio = find
    stream.pause()
    watch(ctl, clock, 8.0, state=state)      # a search waits for 4 s heard since the stop
    assert not player.playing and windows, "no wide search while paused"
    pp = state["pp"]
    lo, hi = windows[0]
    assert lo == pp - controller.WATCH_FAR_BACK and hi >= pp + controller.WATCH_FAR_AHEAD
    stream.anchor = (stream.pos() + 900.0, clock())            # the streamer jumped
    stream.play()
    watch(ctl, clock, 40.0, state=state)
    assert in_sync(player, stream), "a stream 900 s away was never found"
    assert (None, None) in windows, "the whole film was never searched"
    print(f"watcher: a 900 s jump found by a whole-film search after "
          f"{len(windows)} wide searches")


def test_watch_whole_film_search_leaves_the_near_ones_going():
    # a whole-film search can take a minute (the film's sound decoded afresh),
    # and the wide searches near where the stream stopped waited for it: after
    # an ad of 30 s or more, a stream back beyond the close looks' reach went
    # unfound all that time. It runs apart from them now, one at a time
    ctl, stream, player, clock, q, state = watching()
    held = []

    def spawn(fn, *a):
        if getattr(fn, "__func__", None) is controller.SyncController._watch_far and a[3] is None:
            held.append(a)               # the whole film, still decoding: never lands
        else:
            fn(*a)
    stream.pause()                       # an ad
    watch(ctl, clock, 40.0, state=state, spawn=spawn)
    assert not player.playing and held, "no whole-film search in 40 s paused"
    back = {}

    def rejoin():
        played_on = stream.pos() + (clock.now - stream.paused_since)
        stream.anchor = (played_on - 10.0, clock())      # beyond the close looks' reach
        stream.play()
        back["t"] = clock.now
    watch(ctl, clock, 8.0, [(0.0, rejoin)], state=state, spawn=spawn)
    assert in_sync(player, stream), \
        "a stream back 10 s off was left waiting on the whole-film search"
    came = player.anchor[1] - back["t"]
    assert came <= 6.0, f"found {came:.1f} s after it came back"
    assert len(held) == 1, f"{len(held)} whole-film searches at once"
    print(f"watcher: with a whole-film search still running, a stream back 10 s off "
          f"was found by a near one in {came:.1f} s")


def test_watch_pause_holds_against_old_sound():
    # the recordings a paused watcher takes still hold, for a few seconds,
    # the film from before the stream stopped: a wide search over them
    # "found" the stream there and played the film while the stream stayed
    # paused (seen end to end on real audio, at 1.3 s and again at 3 s)
    ctl, stream, player, clock, q, state = watching()
    stream.echo = True
    stream.pause()
    watch(ctl, clock, 1.0, state=state)
    assert not player.playing
    n = len(player.seeks)
    watch(ctl, clock, 8.0, state=state)
    assert not player.playing and len(player.seeks) == n, \
        f"played the film {len(player.seeks) - n} times on sound from before the pause"
    stream.play()
    watch(ctl, clock, 1.0, state=state)
    assert in_sync(player, stream)
    print("watcher: a paused stream stays paused - sound from before the stop is not "
          "taken for its return")


def test_watch_pause_holds_when_the_stream_stops_inside_it():
    # the film is paused though the stream plays on (its copy sounds
    # different here, and neither the looks nor the wide searches hear the
    # film). Then the stream really stops: the next wide search's recording
    # holds the film up to that stop - all of it heard after the pause the
    # watcher knows of - and matched it there, so the film played while the
    # stream stood still (live on 2026-11-20, 2.5 s before the stream did)
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 1.0, state=state)
    assert not player.playing
    stream.audible = False
    stream.play()
    watch(ctl, clock, 6.0, state=state)
    assert not player.playing, "the film's sound was to stay unheard here"
    n = len(player.seeks)
    stream.audible, stream.echo, stream.silent = True, True, True
    stream.pause()
    watch(ctl, clock, 8.0, state=state)
    assert not player.playing and len(player.seeks) == n, \
        f"played the film {len(player.seeks) - n} times on sound from before the stop"
    stream.play()
    watch(ctl, clock, 6.0, state=state)
    assert in_sync(player, stream)
    print("watcher: a stream that stops while the film is already paused stays paused - "
          "a recording that ends in silence is not searched")


def test_watch_keeps_its_pause_across_a_weak_resync():
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 2.0, state=state)
    assert not player.playing
    worker = press(ctl, ctl.resync, "")            # claimed now; the watcher ticks meanwhile
    watch(ctl, clock, 1.0, state=state)
    assert state["mode"] == "paused", "the watcher dropped its pause while a sync ran"
    worker()                                       # the stream is paused: weak, not applied
    assert any("NOT applied" in m for m in statuses(q))
    watch(ctl, clock, 2.0, state=state)
    assert not player.playing and state["mode"] == "paused"
    stream.play()
    watch(ctl, clock, 0.5, state=state)
    assert in_sync(player, stream), "the pause was not the watcher's to lift any more"
    print("watcher: its pause survives a weak Resync, and lifts with the stream")


def test_watch_lets_go_for_another_film():
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 2.0, state=state)
    ctl.load_file("other.mkv")
    ctl.video_path = "other.mkv"
    stream.play()
    watch(ctl, clock, 3.0, state=state)
    assert not player.playing and state["mode"] == "idle", \
        "the watcher 'resumed' a film it never paused"
    print("watcher: lets its pause go when another film is opened")


def test_watch_stands_aside():
    ctl, stream, player, clock, q, state = watching()
    ctl.session = session.ViewerSession("ws://x", "CODE", "film.mkv", player, q)
    stream.pause()
    watch(ctl, clock, 2.0, state=state)
    assert player.playing and state["mode"] == "idle"
    assert controller.WATCH_LINES["party"] in lines(q)
    ctl.session = None
    ctl.watch_enabled = False
    watch(ctl, clock, 2.0, state=state)
    assert player.playing, "the switch was off"
    assert lines(q)[-1] == ""
    print("watcher: stands aside for a watch party, and does nothing switched off")


def test_watch_settings_saved():
    import json
    import tempfile
    from pathlib import Path
    real = controller.CONFIG_PATH
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "cfg.json"
        controller.CONFIG_PATH = path
        try:
            ctl, *_ = make()
            ctl.watch_enabled, ctl.watch_rule = False, "steady"
            ctl.save_config({})
            cfg = json.loads(path.read_text(encoding="utf-8"))
            assert cfg["pause_with_stream"] is False and cfg["pause_rule"] == "steady"
            assert "auto_follow" not in cfg
            ctl2, *_ = make()
            ctl2.load_config()
            assert ctl2.watch_enabled is False and ctl2.watch_rule == "steady"
            for old, on in (({"auto_follow": False}, False), ({"auto_follow": True}, True),
                            ({}, True), ({"pause_rule": "bogus"}, True)):
                path.write_text(json.dumps(old), encoding="utf-8")
                ctl3, *_ = make()
                ctl3.load_config()
                assert ctl3.watch_enabled is on and ctl3.watch_rule == "balanced", old
        finally:
            controller.CONFIG_PATH = real
    print("watcher settings: saved and read back; Follow off carries over as off")


def test_watch_failures_reported():
    ctl, stream, player, clock, q, state = watching()
    controller.diagnostics = Log()

    def gone(*a, **k):
        raise controller.matcher.MatchError("Could not decode audio from the file.")
    controller.audio_matcher.film_presence = gone
    for _ in range(5):
        try:
            clock.now += ctl.watch_step(state)
        except Exception as e:
            clock.now += ctl._watch_failed(state, e)
    assert controller.WATCH_LINES["error"] in lines(q)
    assert len(controller.diagnostics.blocks) == 1, "want one traceback per run"
    assert player.playing, "an unreadable film was taken for a pause"
    print("watcher: an unreadable film is reported once and said on its line")


# ----------------------------------------------------------- keeping step

def track(ctl, clock, seconds, events=(), state=None):
    """Run track_step for `seconds` of simulated time; `events` are (after,
    fn) pairs. Returns the tracker state, to go on from."""
    state = state if state is not None else ctl.track_state()
    start = clock.now
    todo = sorted(events, key=lambda e: e[0])
    while clock.now - start < seconds:
        while todo and clock.now - start >= todo[0][0]:
            todo.pop(0)[1]()
        clock.now += ctl.track_step(state)
    for _, fn in todo:
        fn()
    return state


def tracking(ext=False):
    """A synced film the tracker has listened to for 5 s, the watcher off."""
    ctl, stream, player, clock, q = make()
    ctl.watch_enabled, ctl.auto_enabled = False, True
    if ext:
        ctl.external = player
    run_sync(ctl, ctl.sync, "")
    state = track(ctl, clock, 5.0)
    assert not player.eased and player.playing
    return ctl, stream, player, clock, q, state


def slipped(stream, by):
    """The stream's sound falls `by` s later from now on."""
    stream.anchor = (stream.pos() - by, stream.clock())


def off(player, stream, by=0.0):
    return (player.pos() - (stream.pos() + by)) * 1000


def test_tracker_keeps_the_film_in_step():
    """The stream's sound slips tens of ms at a time (measured on real
    streams); auto mode and the watcher leave anything under 0.1 s. The
    tracker eases the film after it - by trims alone, once each."""
    ctl, stream, player, clock, q, state = tracking()
    seeks = len(player.seeks)
    for by in (0.045, -0.03, 0.06):
        n = len(player.eased)
        at = clock.now
        slipped(stream, by)
        while len(player.eased) == n and clock.now - at < 20:
            track(ctl, clock, 0.4, state=state)
        took = clock.now - at
        assert took < 4.0, f"a {by * 1000:+.0f} ms slip was followed after {took:.1f} s"
        assert abs(off(player, stream)) < 1e-3, off(player, stream)
        track(ctl, clock, 15.0, state=state)
        assert len(player.eased) == n + 1, f"moved {len(player.eased) - n} times"
    assert len(player.seeks) == seeks, "the tracker used a seek"
    said = [m for m in controller.diagnostics.lines if "the stream's sound moved" in m]
    assert len(said) == 3 and "-45 ms" in said[0], said
    # a small error waits for more: 10 ms is put right only once 10 s agree
    ctl, stream, player, clock, q, state = tracking()
    slipped(stream, 0.010)
    track(ctl, clock, 6.0, state=state)
    assert not player.eased, "10 ms was moved on a few seconds of sound"
    track(ctl, clock, 6.0, state=state)
    assert len(player.eased) == 1 and abs(off(player, stream)) < 1e-3, player.eased
    slipped(stream, 0.005)                    # and 5 ms never
    track(ctl, clock, 40.0, state=state)
    assert len(player.eased) == 1, player.eased
    # sound that keeps moving is not chased (a browser catching up at 1.03x):
    # one move, once it has settled
    ctl, stream, player, clock, q, state = tracking()
    began = clock.now
    stream.slip = lambda t: 0.03 * min(max(t - began, 0.0), 4.0)
    track(ctl, clock, 4.0, state=state)
    assert not player.eased, f"chased a stream catching up: {player.eased}"
    track(ctl, clock, 12.0, state=state)
    assert len(player.eased) == 1 and abs(off(player, stream) - 120) < 1e-3, player.eased
    print("tracker: 30-60 ms slips followed within 4 s by one trim each; 10 ms put right "
          "after 10 s, 5 ms left; a stream catching up followed once, when it is done")


def test_tracker_leaves_what_is_not_its_own():
    # a nudge, a film lead, a picture lag: where the film belongs, not an error
    ctl, stream, player, clock, q, state = tracking()
    ctl.nudge(0.2)
    ctl.film_lead = 0.012
    ctl._shift(0.012)
    track(ctl, clock, 15.0, state=state)
    assert not player.eased and abs(off(player, stream, 0.212)) < 1e-3, player.eased
    slipped(stream, 0.05)                      # ...kept through a move
    track(ctl, clock, 6.0, state=state)
    assert len(player.eased) == 1 and abs(off(player, stream, 0.212)) < 1e-3
    # a step far over a slip's size may be a passage laid in elsewhere: 0.23 s
    # for 3 s moves nothing, and lasting, it is followed once
    ctl, stream, player, clock, q, state = tracking()
    began = clock.now
    stream.slip = lambda t: 0.23 if began <= t < began + 3.0 else 0.0
    track(ctl, clock, 15.0, state=state)
    assert not player.eased, player.eased
    slipped(stream, 0.23)
    track(ctl, clock, 12.0, state=state)
    assert len(player.eased) == 1 and abs(off(player, stream)) < 1e-3, player.eased

    def still(why, setup, **kw):
        ctl, stream, player, clock, q, state = tracking(**kw)
        slipped(stream, 0.045)
        undo = setup(ctl, stream, player, clock)
        track(ctl, clock, 10.0, state=state)
        assert not player.eased, f"the tracker moved a film {why}"
        return ctl, stream, player, clock, q, state, undo

    def party(ctl, *_):
        ctl.session = types.SimpleNamespace(stop_flag=threading.Event())
    still("a watch party has", party)
    still("that is paused", lambda c, s, p, k: p.pause())
    still("while a sync listens", lambda c, s, p, k: setattr(c, "_busy", True))
    still("no sync has lined up", lambda c, s, p, k: setattr(c, "_lined_up", None))
    still("whose own picture is being timed", lambda c, s, p, k: setattr(c, "_hold_still", True))
    still("that external VLC plays (45 ms is within its clock)", lambda *a: None, ext=True)
    ctl, stream, player, clock, q, state = tracking(ext=True)
    slipped(stream, 0.06)                      # ...60 ms is not, on more sound
    track(ctl, clock, 3.0, state=state)
    assert not player.eased
    track(ctl, clock, 3.0, state=state)
    assert len(player.eased) == 1 and abs(off(player, stream)) < 1e-3
    still("with nothing asking for it", lambda c, s, p, k: setattr(c, "auto_enabled", False))
    # ...but where a sync put it is made sure of, whatever is on: a skip of 0.7 s
    # in the end of its recording
    ctl, stream, player, clock, q = make()
    ctl.watch_enabled = ctl.auto_enabled = False
    clock.now += 20
    stream.before = (clock.now - 0.4, stream.anchor)
    stream.anchor = (stream.pos() + 0.7, clock.now)
    run_sync(ctl, ctl.sync, "")
    track(ctl, clock, 5.0)
    assert len(player.seeks) == 2 and abs(off(player, stream)) < 1e-3
    ctl, stream, player, clock, q, state, _ = still(
        "whose sound is known to be displaced",
        lambda c, s, p, k: setattr(c, "_disp", {"d": 1.9, "seen": k() + 60}))
    mac = controller.IS_MAC
    try:
        controller.IS_MAC = False              # the loopback hears the film itself there
        ctl, *_ = still("that sounds in the recording", lambda c, s, p, k: c.set_mute(False))
        ctl.set_mute(True)
    finally:
        controller.IS_MAC = mac
    # with the watcher on, only while that follows the stream
    for mode, moves in (("override", 0), ("paused", 0), ("playing", 1)):
        ctl, stream, player, clock, q, state = tracking()
        ctl.watch_enabled, ctl._watch_mode = True, mode
        slipped(stream, 0.045)
        track(ctl, clock, 8.0, state=state)
        assert len(player.eased) == moves, (mode, player.eased)
    # paused by hand while a look was judged: the epoch has moved on
    ctl, stream, player, clock, q, state = tracking()
    slipped(stream, 0.045)
    clocked = player.clock

    def pausing():
        c = clocked()
        player.pause()
        return c
    track(ctl, clock, 0.4, state=state)
    player.clock = pausing
    track(ctl, clock, 3.0, state=state)
    assert not player.eased and not player.playing, "Space was undone by the tracker"
    print("tracker: keeps nudges, leads and lags; leaves a passage 0.23 s out for 3 s, a paused "
          "or unsynced film, parties, a film timed, displaced or heard itself, and Space alone")


def test_nothing_chases_the_films_own_sound():
    """With the film's sound on, the loopback hears the film where the film
    is, a nudge or the speakers' delay off from where the stream is: each
    correction moved that sound along, and the film walked away, 60 ms every
    6 s, without end. Unmuted, nothing the watcher, the tracker or auto mode
    hears moves it; and external VLC can be unmuted in its own window."""
    mac = controller.IS_MAC
    for ext, mute, sounding, moves in ((False, False, None, 0), (True, True, True, 0), (True, False, None, 0),
                                       (True, False, False, 1), (False, True, None, 1)):
        controller.IS_MAC = False
        ctl, stream, player, clock, q, state = watching()
        if ext:
            ctl.external, player.sounding = player, lambda: sounding
        ctl.set_mute(mute)
        ctl.offset = 0.0
        slipped(stream, 0.08)                   # (or the film's own sound, 80 ms late)
        n, tracker = len(player.seeks) + len(player.eased), ctl.track_state()
        try:
            for _ in range(200):
                clock.now += ctl.watch_step(state)
                ctl.track_step(tracker)
        finally:
            controller.IS_MAC = mac
        made = len(player.seeks) + len(player.eased) - n
        assert (made > 0) == (moves > 0), (ext, mute, sounding, made)
        locked = [e[1]["locked"] for e in list(q.queue) if e[0] == "lock"]
        assert any(locked) == (moves > 0), "a film with its sound on was said to be in step"
    # auto mode, a film nudged by 0.3 s: what it matches is the film itself
    ctl, stream, player, clock, q = make()
    run_sync(ctl, ctl.sync, "")
    ctl.watch_enabled = False
    ctl.nudge(0.3)
    stream.anchor = (player.pos(), clock())     # (the loudest film the loopback hears)
    n = len(player.seeks)
    controller.IS_MAC = False
    try:
        ctl.set_mute(True)
        ctl.set_mute(False)
        ctl.auto_step(new_state())
        assert len(player.seeks) == n, "auto mode followed the film's own sound"
        ctl.set_mute(True)
        ctl.auto_step(new_state())
        assert len(player.seeks) == n + 1
    finally:
        controller.IS_MAC = mac
    print("unmuted film: not chased by the watcher, the tracker or auto mode, in either player")


def test_a_slip_leaves_nothing_behind():
    """A copy whose music sits 0.25 s elsewhere for a while, under dialogue
    that does not: while any of the sound is heard on the film's old line,
    nothing slipped. Following a cue between two lines of talk, the film goes
    back with the next, once; a stream that did slip is followed as ever."""
    A = controller.audio_matcher

    def two(stream, talks, music=0.25, conf=25.0):
        def measure(path, samples, sr, at, reach=0.25):
            true = stream.pos(samples.t0) - at
            heard = [(40.0, true - music)] + ([(conf, true)] if talks(samples.t0) else [])
            heard = [h for h in heard if abs(h[1]) <= reach]
            return A.Offset(max(heard)[1], max(heard)[0]) if heard else None
        A.measure_offset = measure
    # someone always talks within 4 s: the music moves nothing
    ctl, stream, player, clock, q, state = tracking()
    began = clock.now
    two(stream, lambda t: (t - began) % 4.0 < 1.5)
    track(ctl, clock, 60.0, state=state)
    assert not player.eased and abs(off(player, stream)) < 1e-3, player.eased
    # nobody does for 8 s: followed, taken back, and not followed so soon again
    ctl, stream, player, clock, q, state = tracking()
    began = clock.now
    two(stream, lambda t: (t - began) % 14.0 > 9.0)
    track(ctl, clock, 9.0, state=state)
    assert abs(off(player, stream) + 250) < 1e-3, off(player, stream)
    track(ctl, clock, 3.5, state=state)
    assert abs(off(player, stream)) < 1e-3, off(player, stream)
    track(ctl, clock, 60.0, state=state)
    assert len(player.eased) == 2 and abs(off(player, stream)) < 1e-3, player.eased
    # what is left there is as faint as a loop's next beat: a slip after all
    ctl, stream, player, clock, q, state = tracking()
    two(stream, lambda t: True, conf=11.0)
    track(ctl, clock, 8.0, state=state)
    assert len(player.eased) == 1 and abs(off(player, stream) + 250) < 1e-3, player.eased
    print("tracker: music that sits 0.25 s elsewhere under dialogue in its place does not take "
          "the film along, or not for long")


def test_tracker_does_not_follow_a_beat():
    """One beat off its place the film's sound stands a fifth as high as at
    it: not a line to follow, nor - with the film itself standing higher
    further off - to start from."""
    ctl, stream, player, clock, q, state = tracking()
    A = controller.audio_matcher
    real = A.measure_offset

    def beat(path, samples, sr, at, reach=0.25):
        true = stream.pos(samples.t0) - at
        return (A.Offset(true, 50.0) if abs(true) <= reach else
                A.Offset((true + 0.2) % 0.4 - 0.2, 11.0))
    A.measure_offset = beat
    slipped(stream, 0.55)
    track(ctl, clock, 20.0, state=state)
    assert not player.eased and len(player.seeks) == 1, (player.eased, player.seeks)
    ctl._track_again(clock.now, True)           # nothing known yet of how high it should stand
    ctl._track_confirm = False
    track(ctl, clock, 20.0)
    assert not player.eased, player.eased
    # auto mode finds the film's sound elsewhere - a repeat, a second stream -
    # while the tracker hears it where the film is: the film stays
    A.measure_offset = real
    ctl, stream, player, clock, q, state = tracking()
    stream.sound_lag, n = 1.3, len(player.seeks)
    listens = ctl._loopback()
    listens.on_capture = lambda: setattr(       # (the tracker goes on meanwhile)
        ctl, "_tracked", ctl._tracked[:2] + (clock.now + 3.5,) + ctl._tracked[3:])
    ctl.auto_step(new_state())
    assert len(player.seeks) == n, "auto mode moved a film the tracker hears in its place"
    listens.on_capture, ctl._tracked = None, None
    ctl.auto_step(new_state())
    assert len(player.seeks) == n + 1
    print("tracker: a drum loop's next beat is not followed, nor auto mode's find elsewhere "
          "while the film is heard in its place")


def test_tracker_and_the_film_windows_timing_take_turns():
    """The film window's own picture is timed over 8 s: the tracker makes the
    sync exact first, and moves nothing under the grab."""
    ctl, stream, player, clock, q = make()
    ctl.watch_enabled, ctl.auto_enabled = False, True
    saved = picture_fakes(ctl, clock, FakeFilm(), lambda t: player.pos() - (clock.now - t))
    grab, sleep = ctl.grab, controller.time.sleep
    state, held = ctl.track_state(), []

    def grabbing(rect, seconds, width):
        out = grab(rect, seconds, width)
        slipped(stream, 0.05)                 # the stream slips under the grab
        n = len(player.eased)
        track(ctl, clock, 6.0, state=state)
        held.append((ctl._hold_still, len(player.eased) == n))
        return out

    def meanwhile(dt):
        clock.now += ctl.track_step(state) if ctl._track_refine and not ctl._busy else dt
    grabbing.rects = grab.rects
    ctl.grab = grabbing
    controller.time.sleep = meanwhile
    stream.coarse, stream.unclear = 0.021, 1
    try:
        run_sync(ctl, ctl.sync, "")
        ctl.film_picture_rect = lambda: (0, 0, 640, 360)
        ctl._time_film_worker(ctl._gen)       # (as the sync would have started it)
        assert held and all(h == (True, True) for h in held), held
        assert abs(player.eased[0] + 0.021) < 1e-9, player.eased
        assert not ctl._hold_still
        track(ctl, clock, 6.0, state=state)
        assert abs(off(player, stream, ctl.placement_offset())) < 1e-3
    finally:
        restore_picture_fakes(saved)
        controller.time.sleep = sleep
    print("tracker: makes a sync exact before the film window is timed, and holds still while it is")


def test_tracker_waits_out_a_late_clock():
    """libvlc's reports can come 0.05-0.15 s late, a few in a row now and
    then: the player's clock then puts the film that far behind."""
    ctl, stream, player, clock, q, state = tracking()
    right, late = player.clock, [0.0]
    player.clock = lambda: (lambda c: c and (c[0] - late[0], c[1]))(right())
    for _ in range(3):
        track(ctl, clock, 6.0, state=state)
        late[0] = 0.065
        track(ctl, clock, 0.5, state=state)
        late[0] = 0.0
    track(ctl, clock, 3.0, state=state)
    assert not player.eased, f"moved by a late report: {player.eased}"
    slipped(stream, 0.045)
    track(ctl, clock, 4.0, state=state)
    assert len(player.eased) == 1 and abs(off(player, stream)) < 1e-3
    print("tracker: a player's clock 65 ms late for half a second moves nothing")


def test_tracker_follows_music_only_with_the_dialogue():
    """A copy that sounds different (_centre_on) has music elsewhere, cue by
    cue: a big step of its mix is followed only once its dialogue made it."""
    ctl, stream, player, clock, q, state = tracking()
    ctl._centre_count = {"path": ctl.video_path, "on": True}
    slipped(stream, 0.2)
    ctl._dialogue = (clock.now + 6.0, stream.pos() + 0.2 - clock.now)     # it did not move
    track(ctl, clock, 20.0, state=state)
    assert not player.eased, "followed the music off the dialogue"
    ctl._dialogue = (clock.now, stream.pos() - clock.now)
    track(ctl, clock, 2.0, state=state)
    assert len(player.eased) == 1 and abs(off(player, stream)) < 1e-3, player.eased
    print("tracker: in a copy that sounds different, a 0.2 s step waits for the dialogue")


def test_tracker_says_how_it_holds():
    ctl, stream, player, clock, q, state = tracking()
    locks = lambda: [e[1] for e in drain(q) if e[0] == "lock"]
    got = locks()
    assert got[-1]["locked"] and abs(got[-1]["error"]) < 1e-6 and got[-1]["at"] <= clock.now, got
    track(ctl, clock, 30.0, state=state)
    assert 8 <= len(locks()) <= 11, "one every 3 s was asked for"
    slipped(stream, 0.045)
    track(ctl, clock, 1.0, state=state)
    got = locks()
    assert not got[-1]["locked"] and abs(got[-1]["error"] - 0.045) < 1e-6, got
    track(ctl, clock, 5.0, state=state)
    assert locks()[-1]["locked"]
    player.pause()
    track(ctl, clock, 5.0, state=state)
    got = locks()
    assert len(got) == 1 and not got[0]["locked"] and got[0]["error"] is None, got
    print("tracker: says how far off the film is, every 3 s and at once when that changes")


def test_watcher_and_auto_mode_leave_the_film_to_the_tracker():
    ctl, stream, player, clock, q, state = tracking()
    slipped(stream, 0.15)
    track(ctl, clock, 1.0, state=state)
    n = len(player.seeks)
    ctl.auto_step(new_state())
    assert len(player.seeks) == n, "auto mode moved a film the tracker had in hand"
    clock.now += controller.TRACK_FRESH + 1         # ...which it has lost since
    ctl.auto_step(new_state())
    assert len(player.seeks) == n + 1 and abs(off(player, stream)) < 1e-3
    ctl, stream, player, clock, q, state = watching()
    ctl._tracked = (ctl.video_path, player, clock.now + 100)
    slipped(stream, 0.15)
    n = len(player.seeks)
    watch(ctl, clock, 8.0, state=state)
    assert len(player.seeks) == n, "the watcher moved a film the tracker had in hand"
    print("tracker: the watcher and auto mode leave it the errors it can measure")


def test_tracker_makes_a_resume_exact():
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 5.0, state=state)
    assert not player.playing
    stream.play()
    watch(ctl, clock, 1.5, state=state)
    assert player.playing and ctl._track_refine
    player.anchor = (player.pos() + 0.009, clock())       # a look of 0.6 s is only so good
    track(ctl, clock, 5.0)
    assert len(player.eased) == 1 and abs(off(player, stream)) < 1e-3, player.eased
    assert not ctl._track_refine
    print("tracker: a resume 9 ms out is made exact at once")


# ------------------------------------------------- decisions gone stale

def test_tracker_confirms_where_a_sync_put_the_film():
    """A skip or a stall inside a sync's recording (0.7 s, with no silence in
    it) leaves a trusted match that is wrong at the recording's end. What the
    stream plays next says so, whatever put the film there."""
    def broken(ctl, stream, clock, skip, ago):
        # the stream skipped (or stalled, skip < 0) `ago` s before now
        stream.before = (clock.now - ago, stream.anchor)
        stream.anchor = (stream.pos() + skip, clock.now)
    for skip in (0.7, -0.7, 2.4, 0.3):
        for ago in (0.4, 2.0):          # past the recording's last piece, and well inside it
            ctl, stream, player, clock, q = make()
            ctl.watch_enabled, ctl.auto_enabled = False, True
            clock.now += 20
            broken(ctl, stream, clock, skip, ago)
            run_sync(ctl, ctl.sync, "")
            if ago == 0.4:
                assert abs(off(player, stream) + skip * 1000) < 1e-3, off(player, stream)
            state = track(ctl, clock, 4.0)
            assert abs(off(player, stream)) < 1e-3, \
                f"a {skip:+.1f} s break {ago} s before the end: {off(player, stream):+.0f} ms off"
            seeks = len(player.seeks)
            assert seeks == (2 if ago == 0.4 and abs(skip) > controller.TRACK_REACH else 1)
            # ...and once is enough: later it is the watcher's and auto mode's again
            stream.anchor = (stream.pos() + 0.7, clock.now)
            track(ctl, clock, 10.0, state=state)
            assert len(player.seeks) == seeks
    # auto mode's own correction, onto the line of before a skip in its recording
    ctl, stream, player, clock, q = make()
    ctl.watch_enabled, ctl.auto_enabled = False, True
    run_sync(ctl, ctl.sync, "")
    state = track(ctl, clock, 5.0)
    stream.anchor = (stream.pos() + 5.0, clock.now)
    ctl._loopback().on_capture = lambda: (
        setattr(ctl._loopback(), "on_capture", None),
        setattr(stream, "before", (clock.now + 3.0, stream.anchor)),
        setattr(stream, "anchor", (stream.pos() + 0.7, clock.now)))
    ctl.auto_step(new_state())
    assert abs(off(player, stream) + 700) < 1e-3, off(player, stream)
    track(ctl, clock, 4.0, state=state)
    assert abs(off(player, stream)) < 1e-3, off(player, stream)
    # one stray result moves nothing, nor does a film paused meanwhile, nor a
    # copy whose sound is known to sit elsewhere
    ctl, stream, player, clock, q = make()
    ctl.watch_enabled, ctl.auto_enabled = False, True
    run_sync(ctl, ctl.sync, "")
    began = clock.now
    stream.slip = lambda t: 1.4 if t < began + 0.6 else 0.0
    track(ctl, clock, 6.0)
    assert len(player.seeks) == 1 and not player.eased, (player.seeks, player.eased)
    for known in (lambda c: setattr(c, "_centre_count", {"path": c.video_path, "on": True}),
                  lambda c: setattr(c, "_disp", {"d": 0.7, "seen": 1e9})):
        ctl, stream, player, clock, q = make()
        ctl.watch_enabled, ctl.auto_enabled = False, True
        clock.now += 20
        broken(ctl, stream, clock, 0.7, 0.4)
        run_sync(ctl, ctl.sync, "")
        known(ctl)
        track(ctl, clock, 8.0)
        assert len(player.seeks) == 1, "followed displaced sound"
    print("tracker: a skip or a stall of 0.3-2.4 s inside a sync's or a check's recording is put "
          "right from what comes after it, once; a stray result or displaced sound is not")


def test_watch_moves_nothing_on_a_displaced_passage():
    """Looks 0.1 s apart share most of their sound: three of them agreeing
    moved the film onto a passage 0.23 s out of place for 0.7 s in 8 of 12
    tries. (The tracker hears nothing here: the watcher's own drift.)"""
    for lasts, moves in ((0.7, 0), (3.0, 0), (60.0, 1)):
        ctl, stream, player, clock, q, state = watching()
        n, began = len(player.seeks), clock.now
        lag = lambda: 0.23 if clock.now < began + lasts else 0.0
        step = ctl.watch_step

        def look(st):
            stream.sound_lag = lag()
            return step(st)
        ctl.watch_step = look
        watch(ctl, clock, 12.0, state=state)
        assert len(player.seeks) - n == moves, \
            f"0.23 s out for {lasts} s moved the film {len(player.seeks) - n} times"
    print("watcher: a passage 0.23 s out of place for up to 3 s moves nothing; a lasting one "
          "is followed once")


def test_sync_goes_by_what_came_after_a_break():
    """Sync pressed within seconds of a stop or a jump: the recording begins
    before it, and used to put the film on the old line."""
    ctl, stream, player, clock, q = make()
    run_sync(ctl, ctl.sync, "")
    clock.now += 20
    stream.pause()                             # a silent stop of 5 s,
    clock.now += 5
    stream.play()
    stream.silences.append(clock.now)
    stream.before = (clock.now, (stream.pos() - 15.0, clock.now - 20.0))
    clock.now += 2.0                           # Sync pressed 2 s after it
    run_sync(ctl, ctl.sync, "")
    assert abs(off(player, stream)) < 1e-3, f"on the old line, {off(player, stream):+.0f} ms off"
    # a recording with 4 s after its break is used at once
    clock.now = stream.silences[-1] + 4.5
    heard = clock.now
    run_sync(ctl, ctl.sync, "")
    assert clock.now == heard and abs(off(player, stream)) < 1e-3
    # a jump makes no silence: the film is not where the match says any more
    for jump in (-30.0, 12.0):
        ctl, stream, player, clock, q = make()
        run_sync(ctl, ctl.sync, "")
        clock.now += 20
        stream.before = (clock.now, stream.anchor)
        stream.anchor = (stream.pos() + jump, clock.now)
        clock.now += 2.5
        run_sync(ctl, ctl.resync, "")
        assert abs(off(player, stream)) < 1e-3, f"jump {jump:+.0f}: {off(player, stream):+.0f} ms"
        assert any("the stream jumped" in m for m in controller.diagnostics.lines)
    # auto mode's recording reaching back past a stop the watcher followed
    ctl, stream, player, clock, q = make()
    ctl.watch_enabled = False
    run_sync(ctl, ctl.sync, "")
    clock.now += 20

    def stop_and_return():
        ctl._loopback().on_capture = None
        stream.before = (clock.now + 3.0, stream.anchor)
        stream.anchor = (stream.pos() + 1.0, clock.now + 3.0)     # stopped at +1, back at +3
        clock.now += 3.2
        ctl._unbroken = clock.now - 0.2
        player.sync_seek(stream.pos(), clock.now, 0.0)            # (the watcher's resume)
    ctl._loopback().on_capture = stop_and_return
    n = len(player.seeks) + 1
    ctl.auto_step(new_state())
    assert len(player.seeks) == n and abs(off(player, stream)) < 1e-3, \
        "auto mode put the film back where the stream was before it stopped"
    print("sync: pressed 2 s after a stop or a jump, it goes by what came after; auto mode "
          "too")


def test_a_films_own_silence_is_no_break():
    """A clean track is digitally silent between two lines, and so is its
    stream. Taken for a stop, each such silence began a sync's recording
    afresh: 15 s of waiting for what the first 6 s, heard already, will do."""
    ctl, stream, player, clock, q = make()
    clock.now += 20
    stream.silences = [clock.now - s for s in (5.0, 3.5, 1.2)]
    stream.film_silent = True
    pressed = clock.now
    run_sync(ctl, ctl.sync, "")
    assert clock.now == pressed and abs(off(player, stream)) < 1e-3, clock.now - pressed
    ctl.auto_step(new_state())
    assert clock.now - pressed < 5.0, "auto mode listened again and again"
    # the same silences where the film has sound are stops: heard afresh from the last on
    ctl, stream, player, clock, q = make()
    clock.now += 20
    stream.silences, pressed = [clock.now - 1.2], clock.now
    run_sync(ctl, ctl.sync, "")
    assert clock.now - pressed > 2.0 and abs(off(player, stream)) < 1e-3
    print("sync: silence the film has too is no break in the stream; silence it has not, is")


def test_nudge_made_while_a_sync_listens_is_kept():
    ctl, stream, player, clock, q = make()
    run_sync(ctl, ctl.sync, "")
    go = press(ctl, ctl.resync, "")
    ctl.nudge(0.08)
    ctl.picture_lags, ctl.stream_key = {"s": {"lag": 0.1}}, "s"
    ctl.set_line_up("picture")
    go()
    assert abs(off(player, stream, 0.08 - 0.1)) < 1e-3, \
        f"{off(player, stream):+.0f} ms, where +80 - 100 was asked for"
    print("sync: a nudge and a line-up chosen while it listened are kept")


def test_a_decision_is_dropped_once_the_film_has_moved():
    look = lambda: controller.audio_matcher.film_presence
    # Space while the look that corrects drift is judged: stays paused
    ctl, stream, player, clock, q, state = watching()
    slipped(stream, 0.2)
    real, n = look(), len(player.seeks)

    def judged(*a, **k):
        r = real(*a, **k)
        if len(state["drift"]) == controller.WATCH_DRIFT_LOOKS - 1:
            player.pause()
        return r
    controller.audio_matcher.film_presence = judged
    for _ in range(90):
        clock.now += ctl.watch_step(state)
        if not player.playing:
            break
    assert not player.playing and len(player.seeks) == n, "Space was undone by a drift correction"
    # ...and the look that would have paused it: the pause is the user's
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    real = look()

    def judged(*a, **k):
        r = real(*a, **k)
        if state["since"] is not None:         # (the look after the first miss)
            player.pause()
        return r
    controller.audio_matcher.film_presence = judged
    for _ in range(12):
        clock.now += ctl.watch_step(state)
    controller.audio_matcher.film_presence = real
    stream.play()
    watch(ctl, clock, 5.0, state=state)
    assert not player.playing, "a film paused by hand was played when the stream came back"
    # Play while a look that would resume it is judged: it is his now
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 4.0, state=state)
    stream.play()
    real = look()

    def judged(*a, **k):
        r = real(*a, **k)
        if state["cand"] is not None and not player.playing:
            player.moves += 1
            player.anchor, player.playing = (player.pos(), clock()), True
        return r
    controller.audio_matcher.film_presence = judged
    n = len(player.seeks)
    for _ in range(12):
        clock.now += ctl.watch_step(state)
        if player.playing:
            break
    assert player.playing and len(player.seeks) == n and state["mode"] == "paused"
    clock.now += ctl.watch_step(state)
    assert state["mode"] == "override"
    # the watcher pauses between auto mode's decision and its seek
    ctl, stream, player, clock, q = make()
    run_sync(ctl, ctl.sync, "")
    slipped(stream, 0.2)
    n = len(player.seeks)
    ctl._log = lambda *a, **k: player.pause()
    ctl.auto_step(new_state())
    assert not player.playing and len(player.seeks) == n, "auto mode played a paused film"
    print("stale decisions: Space, Play and the watcher's pause outlast a look or a check that "
          "was being judged")


def test_auto_mode_finds_a_stream_that_moved_far():
    ctl, stream, player, clock, q = make()
    ctl.watch_enabled, ctl.auto_enabled = False, True
    run_sync(ctl, ctl.sync, "")
    clock.now += 700
    drain(q)
    for jump, within in ((-90.0, 90), (3000.0, 200)):
        stream.anchor = (stream.pos() + jump, clock())
        state, began, n = new_state(), clock.now, len(player.seeks)
        while abs(off(player, stream)) > 1 and clock.now - began < 600:
            clock.now += ctl.auto_step(state)
        assert clock.now - began < within, \
            f"a {jump:+.0f} s jump: {off(player, stream) / 1000:+.0f} s off after " \
            f"{clock.now - began:.0f} s"
        assert len(player.seeks) == n + 1
        said = statuses(q)
        assert any("looking further" in s for s in said), said
    # a far match no second look confirms moves nothing
    stream.audible = False
    find = controller.audio_matcher.find_match_audio
    S, Z = 3 * controller.audio_matcher.SCORE_OK, 3 * controller.audio_matcher.Z_OK
    spots = iter(range(200, 4000, 111))

    def stray(path, feats, lo=None, hi=None, progress=None, **kw):
        if lo is not None and hi - lo < 1000:
            return lo, 0.0, 0.0
        return float(next(spots)), S, Z
    controller.audio_matcher.find_match_audio = stray
    state, n = new_state(), len(player.seeks)
    for _ in range(20):
        clock.now += ctl.auto_step(state)
    controller.audio_matcher.find_match_audio = find
    assert len(player.seeks) == n, "a stray match moved the film across itself"
    print("auto mode: a stream that skipped 90 s back or 50 min on is found again, and said to "
          "be looked for; one stray match moves nothing")


def test_wide_search_match_that_stands_still_is_refused():
    """A wide search that keeps matching one spot of the film while the clock
    runs on (a loop of music over a stopped stream) used to play the film
    from there each time."""
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 2.0, state=state)
    find = controller.audio_matcher.find_match_audio
    S, Z = 3 * controller.audio_matcher.SCORE_OK, 3 * controller.audio_matcher.Z_OK
    spot = stream.pos() + 30.0
    controller.audio_matcher.find_match_audio = lambda *a, **k: (spot, S, Z)
    n = len(player.seeks)
    watch(ctl, clock, 60.0, state=state)
    assert len(player.seeks) == n + 1, f"played from the same spot {len(player.seeks) - n} times"
    assert not player.playing
    # the stream itself, near there: it moves with the clock
    controller.audio_matcher.find_match_audio = find
    stream.anchor, stream.playing = (spot + 2.0, clock()), True
    stream.repeat = None
    state["pp"], state["heard"] = 5000.0, state["far_tried"]     # out of the close looks' reach
    watch(ctl, clock, 40.0, state=state)
    assert player.playing and abs(off(player, stream)) < 1e-3, (state["mode"], off(player, stream))
    print("watcher: a wide match that stands still while the clock runs is followed once; the "
          "stream itself, near there, is")


def test_where_a_recording_broke():
    """The real _silences and _longest_gap, which the fakes stand in for."""
    sr = 48000
    sound = (0.1 * np.random.default_rng(6).standard_normal(6 * sr)).astype(np.float32)

    def rec(*silent):
        x = sound.copy()
        for a, b in silent:
            x[int(a * sr):int(b * sr)] = 0.0
        return x

    def near(got, *want):
        assert len(got) == len(want) and all(
            abs(g - w) < 0.051 for a, b in zip(got, want) for g, w in zip(a, b)), (got, want)
    near(REAL_SILENCES(rec(), sr))
    near(REAL_SILENCES(rec((1.0, 1.5), (2.0, 2.4)), sr), (1.0, 1.5), (2.0, 2.4))
    assert REAL_SILENCES(rec((5.5, 6.0)), sr)[-1][1] == 6.0
    near(REAL_SILENCES(rec((3.0, 3.1)), sr))               # a 0.1 s gap is no stop
    assert REAL_LONGEST_GAP(rec(), sr) == 0.0
    assert abs(REAL_LONGEST_GAP(rec((1.0, 1.04), (2.0, 2.02)), sr) - 0.04) < 0.006
    stereo = np.stack([rec((1.0, 1.5)), rec((1.2, 1.5))], 1)
    near(REAL_SILENCES(stereo, sr), (1.2, 1.5))
    assert abs(REAL_LONGEST_GAP(stereo, sr) - 0.3) < 0.006
    print("a recording's silences and longest gap: found, in mono and stereo")


def test_line_thread_safety_and_epoch():
    """A3: concurrent _line mutations/reads never raise, and a displaced-sound
    search from an older _line_epoch is discarded after _line_break()."""
    ctl, stream, player, clock, q, state = differing_copy()
    errors = []

    def writer():
        try:
            for i in range(250):
                clock.now += ctl.watch_step(state)
                if i % 13 == 0:
                    ctl._note_displaced(-1.5, clock.now, "stress")
        except Exception as e:
            errors.append(e)

    def reader():
        try:
            for i in range(250):
                t = clock.now
                ctl._on_line(t)
                ctl._displaced(t)
                if i % 17 == 0:
                    ctl._line_break(t, "stress")
        except Exception as e:
            errors.append(e)

    t1, t2 = threading.Thread(target=writer), threading.Thread(target=reader)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert not errors, errors

    # Stale _watch_displaced from an older epoch must not write _disp
    ctl, stream, player, clock, q, state = differing_copy()
    epoch_before = ctl._line_epoch
    stream.sound_lag = -2.0
    ctl._line_break(clock.now, "test")
    ctl._watch_displaced(state, ctl._gen, "film.mkv",
                         player.pos() - ctl.placement_offset(), clock.now, epoch_before)
    assert ctl._disp is None, f"stale _watch_displaced set _disp: {ctl._disp}"
    print("A3: _line lock prevents concurrent races; stale _watch_displaced epoch ignored")


def test_displaced_offset_outlives_own_place_sound():
    """The offset the film's sound was found at is kept while the film is
    heard at its own place: in a stretch whose dialogue is in place and
    whose music is displaced, every line of dialogue would otherwise wipe
    it, and the next bar of music would pause the film again. It goes
    WATCH_DISP_LAPSE after it was last heard there, not before."""
    ctl, stream, player, clock, q, state = differing_copy()
    stream.sound_lag = -2.0
    watch(ctl, clock, 6.0, state=state)
    assert ctl._disp is not None, "expected displaced sound to be noted"
    d = ctl._disp["d"]
    stream.sound_lag = 0.0
    watch(ctl, clock, 4.0, state=state)
    assert player.playing and ctl._disp is not None and ctl._disp["d"] == d, ctl._disp
    stream.sound_lag = -2.0
    pauses = sum(1 for m in controller.diagnostics.lines if m.startswith("watch: paused"))
    watch(ctl, clock, 4.0, state=state)
    assert player.playing and in_sync(player, stream), "the hold did not carry over the dialogue"
    assert sum(1 for m in controller.diagnostics.lines if m.startswith("watch: paused")) == pauses
    print("the displaced-sound offset is kept through sound heard at the film's own place")


def test_auto_probe_uses_centre_when_latched():
    """A5: _auto_probe passes centre=False before _centre_on() latches and
    centre=True once latched."""
    ctl, stream, player, clock, q = make()
    run_sync(ctl, ctl.sync, "")
    stream.find_centre.clear()
    ctl._auto_probe("film.mkv", stream.pos() - 30, stream.pos() + 30)
    assert stream.find_centre == [False], stream.find_centre

    ctl, stream, player, clock, q, state = differing_copy()
    assert ctl._centre_on()
    stream.find_centre.clear()
    ctl._auto_probe("film.mkv", stream.pos() - 30, stream.pos() + 30)
    assert stream.find_centre == [True], stream.find_centre
    print("A5: _auto_probe respects _centre_on() latch")


def test_far_hit_invalidation():
    """A6: a slow wide search whose stream went silent before it returned is
    discarded; a manual Resync while paused invalidates an in-flight far_hit."""
    # 1. Slow _watch_far during which stream goes silent
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 1.5, state=state)
    assert not player.playing
    t0 = clock.now - controller.WATCH_FAR_LISTEN - 1.5   # > WATCH_FAR_TAIL old
    state["far_hit"] = (state["token"], stream.pos(), t0)
    stream.silent = True
    seeks = len(player.seeks)
    clock.now += ctl.watch_step(state)
    assert not player.playing and len(player.seeks) == seeks, \
        "stale slow far_hit resumed a now-silent stream"

    # 2. Manual Resync while paused invalidates pre-Resync far_hit
    ctl, stream, player, clock, q, state = watching()
    stream.pause()
    watch(ctl, clock, 1.5, state=state)
    assert not player.playing
    old_token = state["token"]
    state["far_hit"] = (old_token, stream.pos(), clock.now - controller.WATCH_FAR_LISTEN)
    worker = press(ctl, ctl.resync, "")
    clock.now += ctl.watch_step(state)   # sees _busy while paused -> bumps token, drops far_hit
    assert state["token"] > old_token and state["far_hit"] is None, state
    worker()
    assert not player.playing
    print("A6: stale slow far_hit rejected on silent tail; Resync invalidates far_hit")


def test_stale_workers_and_failed_switch():
    """A7: switching to Film B mid-sync, mid-auto, mid-watch, or mid-refine never
    moves Film B to Film A's timestamp; failed use_embedded() keeps external."""
    # 1. Film B loaded mid manual sync
    ctl, stream, player, clock, q = make()
    ctl._loopback().on_capture = lambda: ctl.load_file("film_b.mkv")
    run_sync(ctl, ctl.sync, "")
    assert ctl.video_path == "film_b.mkv" and not player.seeks, \
        f"stale sync sought Film B: {player.seeks}"

    # 2. Film B loaded mid auto_step
    ctl, stream, player, clock, q = make()
    run_sync(ctl, ctl.sync, "")
    player.anchor = (player.pos() - 1.5, clock())
    seeks = len(player.seeks)
    ctl._loopback().on_capture = lambda: ctl.load_file("film_b.mkv")
    ctl.auto_step(new_state())
    assert ctl.video_path == "film_b.mkv" and len(player.seeks) == seeks, \
        "stale auto_step sought Film B"

    # 3. Film B loaded mid watch_step capture
    ctl, stream, player, clock, q, state = watching()
    seeks = len(player.seeks)
    stream.pause()
    ctl._loopback().on_capture = lambda: ctl.load_file("film_b.mkv")
    ctl.watch_step(state)
    assert ctl.video_path == "film_b.mkv" and len(player.seeks) == seeks

    # 4. Film B loaded while the tracker makes a sync exact
    ctl, stream, player, clock, q = make()
    stream.coarse, stream.unclear = 0.021, 1
    ctl.watch_enabled = False
    run_sync(ctl, ctl.sync, "")
    st = track(ctl, clock, 0.4)
    ctl._loopback().on_capture = lambda: ctl.load_file("film_b.mkv")
    ctl.track_step(st)
    player.anchor, player.playing = (0.0, clock()), True
    ctl._loopback().on_capture = None
    track(ctl, clock, 10.0, state=st)
    assert ctl.video_path == "film_b.mkv" and not player.nudges and not player.eased, \
        f"the tracker moved Film B: {player.eased}"

    # 5. Failed use_embedded() keeps self.player on external
    ctl, stream, embedded, external, q = switchable()
    broken = BrokenFilmPlayer(clock)
    ctl.embedded = broken
    ctl.player = broken
    run_sync(ctl, ctl.use_external, False)
    run_sync(ctl, ctl.load_file, "broken.mkv")
    assert ctl.player is external
    try:
        ctl.use_embedded()
        raise AssertionError("use_embedded did not propagate VLCError")
    except controller.VLCError:
        pass
    assert ctl.player is external, "failed use_embedded switched away from external player"
    print("A7: film switch invalidates in-flight sync/auto/watch/refine; failed use_embedded keeps external")


def test_line_break_on_sync_and_byhand():
    """A8: manual sync while playing and pausing by hand both call _line_break()."""
    ctl, stream, player, clock, q, state = differing_copy()
    stream.sound_lag = -2.0
    watch(ctl, clock, 6.0, state=state)
    assert ctl._on_line(clock.now) and ctl._disp is not None
    stream.sound_lag = 0.0
    run_sync(ctl, ctl.sync, "")
    assert not ctl._on_line(clock.now) and ctl._disp is None, \
        "manual sync in playing mode did not break the line"

    ctl, stream, player, clock, q, state = differing_copy()
    stream.sound_lag = -2.0
    watch(ctl, clock, 6.0, state=state)
    assert ctl._on_line(clock.now) and ctl._disp is not None
    player.pause()
    watch(ctl, clock, 0.3, state=state)
    assert state["shown"] == "byhand" and not ctl._on_line(clock.now) and ctl._disp is None, \
        "pausing by hand did not break the line"
    print("A8: manual sync while playing and pausing by hand break the line")


def test_controller_hardening():
    """Medium/low controller fixes: reset_offset shift, silence-while-settling reset,
    close() stops external, strict load_config validation, _time_film_once clock jump
    guard, parse_time finiteness/sign checks, and session_running() stopping hosting."""
    import json
    import tempfile
    from pathlib import Path

    # 1. reset_offset shifts playback back by -old_offset
    ctl, stream, player, clock, q = make()
    run_sync(ctl, ctl.sync, "")
    ctl.nudge(0.25)
    assert abs(ctl.offset - 0.25) < 1e-9
    ctl.reset_offset()
    assert ctl.offset == 0.0 and abs(player.nudges[-1] + 0.25) < 1e-9, player.nudges

    # 2. Silence-while-settling no longer counts once sound returns
    ctl, stream, player, clock, q, state = watching()
    player.settle = 5.0
    stream.pause()
    watch(ctl, clock, 1.0, state=state)
    stream.play()
    watch(ctl, clock, 0.5, state=state)
    assert player.settling()
    stream.pause()
    clock.now += ctl.watch_step(state)   # 1 silent look while settling
    assert state["odds"][0] > controller.WATCH_THERE[0] + 1.0, state["odds"]
    stream.play()
    clock.now += ctl.watch_step(state)   # sound returns while still settling
    assert state["odds"] == controller.WATCH_THERE and state["since"] is None, state

    # 3. close() stops external player even when embedded is active
    ctl, stream, embedded, external, q = switchable()
    ext_stopped = [0]
    external.stop = lambda: ext_stopped.__setitem__(0, ext_stopped[0] + 1)
    assert ctl.player is embedded
    ctl.close()
    assert ext_stopped[0] == 1, ext_stopped

    # 4. load_config rejects bool/NaN/inf and non-string/unhashable fields
    saved_cfg = controller.CONFIG_PATH
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = Path(tmp) / "bad.json"
        controller.CONFIG_PATH = cfg_path
        try:
            cfg_path.write_text(json.dumps({
                "pause_rule": ["unhashable"],
                "audio_device": 12345,
                "video_path": 42,
                "stream_key": {"bad": 1},
                "line_up": ["picture"],
                "film_lead": True,
                "picture_lags": {
                    "bool_lag": {"lag": True},
                    "str_lag": {"lag": "0.1"},
                    "ok": {"lag": 0.12},
                },
                "auto_interval": True,
            }), encoding="utf-8")
            bad_ctl, *_ = make()
            bad_cfg = bad_ctl.load_config()
            assert bad_ctl.watch_rule == "balanced"
            assert bad_ctl.audio_device == ""
            assert bad_ctl.film_to_restore(bad_cfg) is None
            assert bad_ctl.stream_key == ""
            assert bad_ctl.line_up == "sound"
            assert bad_ctl.film_lead is None
            assert list(bad_ctl.picture_lags) == ["ok"], bad_ctl.picture_lags
            assert bad_ctl.auto_interval == 30
            # NaN / inf in JSON (Python json supports them unless filtered)
            cfg_path.write_text('{"film_lead": NaN, "picture_lags": {"x": {"lag": Infinity}}}',
                                encoding="utf-8")
            bad2, *_ = make()
            bad2.load_config()
            assert bad2.film_lead is None and bad2.picture_lags == {}
        finally:
            controller.CONFIG_PATH = saved_cfg

    # 5. _time_film_once rejects mid-grab player clock jump > 15 ms
    ctl, stream, player, clock, q = make()
    film = FakeFilm()
    saved_pf = picture_fakes(ctl, clock, film, lambda t: player.pos())
    try:
        run_sync(ctl, ctl.sync, "")
        ctl.film_picture_rect = lambda: (0, 0, 640, 360)
        real_grab = ctl.grab

        def jumping_grab(rect, seconds, width):
            res = real_grab(rect, seconds, width)
            player.anchor = (player.anchor[0] + 0.05, player.anchor[1])  # 50 ms jump
            return res

        ctl.grab = jumping_grab
        got = ctl._time_film_once(player, lambda: False, "film.mkv")
        assert got == {}, f"clock jump > 15 ms was accepted: {got}"
    finally:
        restore_picture_fakes(saved_pf)

    # 6. parse_time rejects NaN, inf, and negative components
    for bad in ("nan", "NaN", "inf", "-inf", "-10", "1:-30", "-1:00", "0:0:-1"):
        try:
            v = controller.parse_time(bad)
            raise AssertionError(f"parse_time({bad!r}) returned {v!r}")
        except ValueError:
            pass

    # 7. session_running() is a pure read-only predicate (does not tear down hosting);
    #    close() stops leftover hosting cleanly.
    ctl, *_ = make()
    stopped = [0]

    class FakeHosting:
        def stop(self):
            stopped[0] += 1

        def kill(self):
            pass

    ctl.hosting = FakeHosting()
    ctl.session = types.SimpleNamespace(stop_flag=threading.Event(), stop=lambda: None)
    ctl.session.stop_flag.set()
    assert ctl.session_running() is False
    assert stopped[0] == 0 and ctl.hosting is not None, (stopped, ctl.hosting)
    ctl.close()
    assert stopped[0] == 1 and ctl.hosting is None, (stopped, ctl.hosting)

    # 8. Manual Sync (_gen bump) during external VLC load must NOT abort/pause the load
    #    or skip set_mute, while a newer film load or switch back DOES abort it.
    ctl, stream, embedded, external, q = switchable()
    load_entered = threading.Event()
    load_release = threading.Event()
    muted_seen = []
    paused_seen = []

    class SlowExternal(FilmPlayer):
        def load(self, path):
            load_entered.set()
            load_release.wait(2.0)
            super().load(path)
            self.playing = True

        def pause(self):
            paused_seen.append(1)
            super().pause()

        def set_mute(self, m):
            muted_seen.append(m)

    slow_ext = SlowExternal(clock)
    ctl.external = slow_ext
    ctl.load_file("film.mkv")
    embedded.anchor = (12.0, clock())
    ctl.use_external(True)
    assert load_entered.wait(2.0), "external load thread did not start"
    # Simulate manual Sync incrementing _gen while external VLC is loading
    with ctl._lock:
        ctl._gen += 1
    load_release.set()
    deadline = time.monotonic() + 2.0
    while not muted_seen and time.monotonic() < deadline:
        time.sleep(0.01)
    assert slow_ext.films == ["film.mkv"], slow_ext.films
    assert muted_seen == [True] and not paused_seen, (muted_seen, paused_seen)
    print("controller hardening: reset_offset, settling reset, close external, config checks, "
          "clock-jump reject, parse_time, pure session_running, external _load_gen")

def test_sync_looks_further_than_its_hint():
    """A hint from another evening, a stream further off than a resync looks,
    a hint past the film's end: the whole film is searched before a sync gives
    up, and only a match that passes is taken from there."""
    ctl, stream, player, clock, q = make()
    asked = []
    real = controller.audio_matcher.find_match_audio

    def find(path, feats, lo=None, hi=None, progress=None, centre=False):
        asked.append((lo, hi))
        return real(path, feats, lo, hi, progress=progress, centre=centre)
    controller.audio_matcher.find_match_audio = find
    try:
        # the stream is at 10:00, the hint says 1:00:00
        run_sync(ctl, ctl.sync, "1:00:00")
        assert asked[-1] == (None, None), asked
        assert len(player.seeks) == 1 and abs(player.pos() - stream.pos()) < 0.05, player.seeks
        assert [e[1]["trusted"] for e in drain(q) if e[0] == "synced"] == [True]
        # nothing to hear: the whole film does not make a weak match good, and
        # a film with a place keeps it
        stream.audible = False
        where = player.pos() - clock.now
        run_sync(ctl, ctl.sync, "1:00:00")
        assert len(player.seeks) == 1 and abs(player.pos() - clock.now - where) < 1e-6
        assert [e[1]["applied"] for e in drain(q) if e[0] == "synced"] == [False]
        # found where the hint says: no whole-film search
        stream.audible = True
        asked.clear()
        run_sync(ctl, ctl.sync, "10:30")
        assert asked and all(lo is not None for lo, _hi in asked), asked

        def past_the_end(path, feats, lo=None, hi=None, progress=None, centre=False):
            if lo is not None:
                raise controller.matcher.MatchError("Search window is shorter than the recording.")
            return real(path, feats, lo, hi, progress=progress, centre=centre)
        controller.audio_matcher.find_match_audio = past_the_end
        drain(q)
        run_sync(ctl, ctl.sync, "9:00:00")
        said = drain(q)
        assert [e[1]["trusted"] for e in said if e[0] == "synced"] == [True], said
    finally:
        controller.audio_matcher.find_match_audio = real
    print("sync: a stale hint falls back to the whole film")


def test_sync_tries_the_films_other_soundtracks():
    """A sync that finds nothing listens to the film's other soundtracks - near
    the hint, then whole, the one already heard left out - and keeps the one the
    stream plays. If none is, it goes back to the first and does not go through
    them again at every press; nor at all once the film was found in one."""
    ctl, stream, player, clock, q = make()
    am = controller.audio_matcher
    saved = am.find_match_audio, am.soundtracks, am.is_heard
    real = saved[0]
    heard = []
    plays = [9]                      # the soundtrack the stream plays: none of them

    def find(path, feats, lo=None, hi=None, progress=None, centre=False):
        heard.append((am.soundtrack(path), lo is None))
        if am.soundtrack(path) != plays[0]:
            return 7.0, 0.2 * am.SCORE_OK, 0.6 * am.Z_OK
        return real(path, feats, lo, hi, progress=progress, centre=centre)
    am.find_match_audio, am.soundtracks, am.is_heard = find, lambda path: 3, lambda path, n: n == 0
    try:
        run_sync(ctl, ctl.sync, "9:00")
        others = [h for h in heard if h[0] is not None]
        assert others == [(1, False), (2, False), (1, True), (2, True)], heard
        assert am.soundtrack("film.mkv") is None
        heard.clear()
        run_sync(ctl, ctl.sync, "")
        assert {n for n, _ in heard} == {None}, heard       # not again so soon
        clock.now += controller.TRACKS_AGAIN
        plays[0] = 2
        drain(q)
        run_sync(ctl, ctl.sync, "")
        assert am.soundtrack("film.mkv") == 2, heard
        assert abs(player.pos() - stream.pos()) < 0.05
        assert [e[1]["trusted"] for e in drain(q) if e[0] == "synced"] == [True]
        plays[0] = 9
        clock.now += controller.TRACKS_AGAIN
        heard.clear()
        run_sync(ctl, ctl.sync, "")
        assert {n for n, _ in heard} == {2}, heard           # known: the stream is at fault
    finally:
        am.find_match_audio, am.soundtracks, am.is_heard = saved
        am.listen_to("film.mkv", None)
    print("sync: the film's other soundtracks are tried, the one that matches is kept")


def test_a_sync_can_be_stopped():
    """Stopped in the middle of a long search, a sync ends at the search's next
    step, leaves the film alone, and gives the buttons back."""
    ctl, stream, player, clock, q = make()
    am = controller.audio_matcher
    real, steps = am.find_match_audio, []
    assert not ctl.stop_sync()                    # nothing to stop

    def find(path, feats, lo=None, hi=None, progress=None, centre=False):
        for k in range(12):
            steps.append(k)
            progress(f"Listening through {k}")
            if k == 2:
                assert ctl.stop_sync()
        raise AssertionError("searched on after the stop")
    am.find_match_audio = find
    try:
        run_sync(ctl, ctl.sync, "")
    finally:
        am.find_match_audio = real
    said = drain(q)
    assert steps == [0, 1, 2, 3] and not player.seeks and not ctl.busy, steps
    assert said[-1] == ("busy_off",) and not any(e[0] == "synced" for e in said)
    assert "stopped" in [e[1] for e in said if e[0] == "status"][-1]
    run_sync(ctl, ctl.sync, "")                   # and the next one is as ever
    assert len(player.seeks) == 1
    print("sync: it can be stopped, and the film is left alone")


def test_the_film_is_told_from_the_stream_on_a_mac():
    """Unmuted, the film is in what is heard - except by the Mac's own recorder,
    which leaves StreamSync out."""
    ctl, *_ = make()
    cap = controller.audio_capture
    saved = controller.IS_MAC, cap.tap_supported
    try:
        ctl._film_muted = False
        for mac, tap, device, apart in ((False, False, "", False), (True, True, "", True),
                                        (True, True, cap.SYSTEM_AUDIO, True),
                                        (True, True, "BlackHole 2ch", False),
                                        (True, False, "", False)):
            controller.IS_MAC, cap.tap_supported = mac, lambda tap=tap: tap
            ctl.audio_device = device
            assert ctl._film_heard() is (not apart), (mac, tap, device)
        ctl._film_muted = True
        assert ctl._film_heard() is False
    finally:
        controller.IS_MAC, cap.tap_supported = saved
    print("unmuted film: heard by a loopback, BlackHole or a microphone, not by the Mac's recorder")


def test_the_watcher_waits_after_the_trackers_seek():
    """The tracker has put the film where part of the stream's sound is: for a
    while the waveform's silence is no stop (the two moved it to and fro)."""
    ctl, *_ = make()
    state = ctl.watch_state()
    state["wave"].extend([True] * 50)
    state["weighed"] = 500.0
    assert ctl._wave_known(state)
    ctl._wave_doubt = 500.0 + controller.WATCH_WAVE_DOUBT
    assert not ctl._wave_known(state)
    state["weighed"] = ctl._wave_doubt
    assert ctl._wave_known(state)
    print("watcher: gives the waveform's silence no weight just after the tracker moved the film")


def test_auto_mode_names_another_speed():
    """Auto mode that gives up on a stream at another speed says that, not
    that the film can't be read."""
    ctl, _stream, _player, _clock, q = make()
    state = new_state()
    for _ in range(controller.AUTO_FAIL_GIVEUP):
        ctl._auto_failed(state, controller.audio_matcher.OtherSpeed(25 / 23.976))
    said = [e[1] for e in drain(q) if e[0] == "auto_off"]
    assert len(said) == 1 and "another speed" in said[0] and "can't read" not in said[0], said
    print("auto mode: another speed is named as such")


def test_the_film_outlives_its_drive():
    """A film whose drive is away at one start stays the saved film; a damaged
    settings file is put aside and said, not written over in silence."""
    real = controller.CONFIG_PATH
    folder = Path(tempfile.mkdtemp())
    try:
        controller.CONFIG_PATH = folder / "settings.json"
        film = folder / "film.mkv"
        ctl, _stream, _player, _clock, _q = make()
        ctl.video_path = None
        controller.CONFIG_PATH.write_text(json.dumps({"video_path": str(film)}), encoding="utf-8")
        assert ctl.film_to_restore(ctl.load_config()) is None
        assert ctl.missing_film == str(film)
        ctl.save_config({})
        saved = json.loads(controller.CONFIG_PATH.read_text(encoding="utf-8"))
        assert saved["video_path"] == str(film), saved["video_path"]
        film.write_bytes(b"x")                      # the drive is back
        assert ctl.film_to_restore(ctl.load_config()) == str(film)
        assert ctl.missing_film is None
        ctl.missing_film = str(film)                # another film opened meanwhile
        ctl.video_path = "other.mkv"
        ctl.save_config({})
        saved = json.loads(controller.CONFIG_PATH.read_text(encoding="utf-8"))
        assert saved["video_path"] == "other.mkv"
        controller.CONFIG_PATH.write_text('{"video_path": "fil', encoding="utf-8")
        controller.diagnostics.lines.clear()
        assert ctl.load_config() == {}
        assert (folder / "settings.json.bad").read_text(encoding="utf-8") == '{"video_path": "fil'
        assert any("damaged" in line for line in controller.diagnostics.lines)
    finally:
        controller.CONFIG_PATH = real
        shutil.rmtree(folder, ignore_errors=True)
    print("settings: a film whose drive is away stays saved, a damaged file is kept")


def main():
    test_nudged_film_left_alone()
    test_drift_corrected()
    test_weak_resync_not_applied()
    test_weak_first_look_listens_longer()
    test_slow_film_start_says_why()
    test_auto_passes_timed_from_their_start()
    test_vanished_film_gives_up()
    test_give_up_needs_a_run()
    test_silent_capture_is_a_miss()
    test_viewer_nudge_goes_to_session()
    test_session_start_mid_listen_wins()
    test_sync_in_a_watch_party()
    test_session_teardown_does_not_block()
    test_fmt_time_carries()
    test_switch_back_loads_the_film()
    test_synced_events()
    test_failed_load_keeps_film()
    test_line_up_places_film()
    test_picture_settings_saved()
    test_external_vlc_handle_saved()
    test_measure_stream_picture()
    test_film_window_timed_after_sync()
    test_inexact_sync_made_exact_later()
    test_watch_waits_for_a_sync()
    test_watch_pauses_and_resumes()
    test_watch_shows_the_stream_only_for_a_pause_that_lasts()
    test_watch_holds_against_a_voice()
    test_watch_notices_a_stop_through_a_voice()
    test_watch_listens_for_silence_while_the_film_settles()
    test_watch_follows_a_resume_past_the_first_look()
    test_watch_finds_a_return_near_where_it_would_be()
    test_watch_finds_a_return_just_before_the_stop()
    test_watch_resumes_near_the_films_start()
    test_watch_starts_from_the_sync()
    test_watch_leaves_a_quiet_film_alone()
    test_watch_rules_under_talk_over()
    test_watch_weighs_evidence()
    test_watch_goes_by_the_waveform()
    test_watch_follows_a_skip_by_the_waveform()
    test_watch_believes_the_waveform_only_while_it_hears()
    test_watch_hears_empty_stretches()
    test_watch_obeys_play_by_hand()
    test_watch_corrects_drift()
    test_watch_judges_drift_by_the_centre()
    test_watch_listens_to_the_centre_once_the_copies_differ()
    test_wide_search_looks_in_the_centre_once_the_copies_differ()
    test_watch_holds_its_place_through_displaced_sound()
    test_watch_follows_its_sound_once_off_the_streams_time()
    test_watch_places_a_return_no_stopped_stream_could_make()
    test_auto_mode_leaves_displaced_sound_alone()
    test_watch_does_not_hold_a_film_put_where_its_sound_is()
    test_watch_takes_a_stop_inside_a_wide_search_for_a_stop()
    test_a_move_onto_its_sound_starts_the_films_time_afresh()
    test_watch_finds_a_far_jump()
    test_watch_whole_film_search_leaves_the_near_ones_going()
    test_watch_pause_holds_against_old_sound()
    test_watch_pause_holds_when_the_stream_stops_inside_it()
    test_wide_search_wants_unbroken_sound_at_the_end()
    test_watch_keeps_its_pause_across_a_weak_resync()
    test_watch_lets_go_for_another_film()
    test_watch_stands_aside()
    test_watch_settings_saved()
    test_watch_failures_reported()
    test_tracker_keeps_the_film_in_step()
    test_tracker_leaves_what_is_not_its_own()
    test_nothing_chases_the_films_own_sound()
    test_a_slip_leaves_nothing_behind()
    test_tracker_does_not_follow_a_beat()
    test_tracker_and_the_film_windows_timing_take_turns()
    test_tracker_waits_out_a_late_clock()
    test_tracker_follows_music_only_with_the_dialogue()
    test_tracker_says_how_it_holds()
    test_watcher_and_auto_mode_leave_the_film_to_the_tracker()
    test_tracker_makes_a_resume_exact()
    test_tracker_confirms_where_a_sync_put_the_film()
    test_watch_moves_nothing_on_a_displaced_passage()
    test_sync_goes_by_what_came_after_a_break()
    test_a_films_own_silence_is_no_break()
    test_nudge_made_while_a_sync_listens_is_kept()
    test_a_decision_is_dropped_once_the_film_has_moved()
    test_auto_mode_finds_a_stream_that_moved_far()
    test_wide_search_match_that_stands_still_is_refused()
    test_where_a_recording_broke()
    test_line_thread_safety_and_epoch()
    test_displaced_offset_outlives_own_place_sound()
    test_auto_probe_uses_centre_when_latched()
    test_far_hit_invalidation()
    test_stale_workers_and_failed_switch()
    test_line_break_on_sync_and_byhand()
    test_controller_hardening()
    test_sync_looks_further_than_its_hint()
    test_sync_tries_the_films_other_soundtracks()
    test_a_sync_can_be_stopped()
    test_the_film_is_told_from_the_stream_on_a_mac()
    test_the_watcher_waits_after_the_trackers_seek()
    test_auto_mode_names_another_speed()
    test_the_film_outlives_its_drive()
    print("CONTROLLER TEST PASSED")


if __name__ == "__main__":
    main()
