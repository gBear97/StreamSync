"""Hosted watch sessions: host engine, viewer engine, and the pure helpers
both are built from.

Wire protocol (JSON over a websocket relay - see relay_server.py):
everything transmitted is positions, UTC timestamps, and non-invertible
binary fingerprint words (see fingerprint.py). No audio, no video, no
content of any kind crosses the network. A voice word of 0 says the
microphone heard nothing there (quiet_words).

Timeline model: the host broadcasts state tuples (position, utc, playing),
at once when its film plays, pauses or jumps and on a heartbeat besides.
A viewer renders the host's timeline *delayed* by their personal stream
delay D - evaluating "where was the host D seconds ago" - which makes
pauses and seeks land exactly when the commentary about them arrives.

Precision: every timestamp here is a sample count or a player clock
reading converted onto the shared NTP clock - never "read the clock, then
start recording", which stamped each block with however long the device
took to open. Host voice fingerprints are cut on a fixed UTC grid, so the
viewer's copy of the host's voice timeline has no per-block rounding, and
both the stream delay and the file offset are aligned below the
fingerprint's 250 ms hop (fingerprint.fine_align).
"""

import base64
import collections
import email.utils
import json
import math
import queue
import ssl
import threading
import time
import traceback
from urllib.parse import urlsplit

import numpy as np

import audio_capture
import audio_matcher
import diagnostics
import fingerprint
import matcher
import netcerts
from ntpclock import SharedClock

FP_HOP = fingerprint.FP_HOP
STATE_INTERVAL = 2.0        # host heartbeat
STATE_CHECK = 0.1           # how often the host looks for a play, pause or jump
JUMP_TOLERANCE = 0.3        # a host position this far off its last state's line
# A host's nudge moves it less, a little at a time over seconds. The first of
# it goes out at once too, but then no more than one state a heartbeat: a
# viewer up to 2.0.11 starts its own correction over, with a seek, at each,
# and one state per 30 ms had it make 69 seeks in half an hour, not 29.
NUDGE_TOLERANCE = 0.03
FOLLOW_INTERVAL = 1.0       # a viewer's longest wait between follow passes
TIMELINE_STATES = 3000      # host states a viewer keeps: minutes of scrubbing
STAMP_AHEAD = 30.0          # a stamp further in the future than this is refused
# The host's stamps against this viewer's clock as they arrive: normally a
# little old. From the future, or this old, they mean the clocks disagree.
CLOCK_AHEAD, CLOCK_BEHIND = 0.2, 5.0
CLOCK_STEP = 2.0            # ...and once a delay is measured, further ahead than it was then
CLOCK_AGREE = 0.5           # three voice blocks in a row this close say how far
VIEWER_LINE_EVERY = 1.0     # the host is told of viewers no more often than this
VOICE_CHUNK = 4.0           # host voice words per message (seconds)
LISTEN_SECONDS = 4.0        # host loopback position check (listen mode)
LISTEN_NEAR = 30.0          # listen-mode search half-width once locked
MISSES_FOR_PAUSE = 2        # listen mode: misses in a row that mean paused
MEASURE_INTERVAL = 25.0     # viewer stream-delay measurement
MEASURE_SECONDS = 10.0
MEASURE_LOOKBACK = 90.0     # longest stream delay looked for
MEASURE_EARLY = 1.0         # a near-zero delay can align this far under 0
MEASURE_AGREE = 0.12        # delays this close are one delay, measured again
MEASURE_KEEP = 6            # the delay is the median of up to this many
# A delay counts only if it fits better, by this much bit error, than every
# delay further from it than MEASURE_NEAR (a fit is that wide). With the host's
# microphone quiet, 32 probes in 200 passed fingerprint.py's thresholds on the
# film's sound alone, each at a delay seconds out.
MEASURE_MARGIN = 0.04
MEASURE_NEAR = 0.75
# One measurement alone is used only for a viewer's first delay, and only if
# it stands this clear: in 3,400 probes with no right answer in them, the best
# stood 0.066 clear, and one in a thousand 0.043.
MEASURE_CLEAR = 0.08
MEASURE_WORDS = 8           # words of the host's voice a delay must rest on
OWN_FILM = 0.06             # a delay this close to the viewer's own film's is suspect
OWN_REAL = 0.04             # ...unless the host's words fit there better than the film's do
SAME_FILM = 0.42            # bit error under which two places in the film sound the same
FILM_IN_VOICE = 0.03        # bit error under chance that says the host's mic hears the film
# The host sends a voice block only once its whole span is recorded, and
# fingerprinting and the relay hop add a little more: the voice a probe
# ends on (and MEASURE_EARLY past it) has reached the viewer this long
# after the probe ends.
VOICE_SETTLE = VOICE_CHUNK + fingerprint.FP_WIN + 1.5
VERIFY_WINDOW = 45.0        # seconds fingerprinted per verification sample
DRIFT_TOLERANCE = 0.04      # a viewer's film this far off is put right
# The player runs the film a little fast or slow to make up an error under
# this, and seeks for a larger one (players.TRIM_MAX). Told to go somewhere
# else while it does so, it seeks: one host nudge cost each viewer ten seeks.
TRIM_REACH = 0.6
TRIM_LOOK = 8.0             # seconds ahead a viewer looks for where a host's trim ends
RECONNECT_FOR = 60.0        # keep retrying a dropped relay this long
FP_CHUNK_WORDS = 16384      # film fingerprint chunk size (32 KB each)
MAX_MSG = 512 * 1024        # largest single frame (matches relay_server.MAX_MSG)
# ...and the largest this end reads. A relay takes frames of up to MAX_MSG
# and writes some of them out again itself - a viewer's answer for the
# host, the session's details for a viewer - with every character outside
# ASCII as an escape, which can be three times the size. An end that read
# no more than MAX_MSG closed its own connection on such a frame (1009):
# any viewer could put the host off the relay with one message.
MAX_FRAME = 4 * MAX_MSG
MAX_FP_CHUNKS = 256         # matches relay_server.MAX_FP_CHUNKS
MAX_DEFAULT_DELAY = 300.0   # generous cap on host stream-delay hints (s)
MAX_VOICE_BLOCKS = 1000     # 240 s at 4 s/block is ~60 blocks
MAX_VOICE_WORDS = 1024      # words in one block; hosts send 16


def _b64(words):
    return base64.b64encode(fingerprint.words_to_bytes(words)).decode()


def _unb64(s):
    return fingerprint.words_from_bytes(base64.b64decode(s))


# --------------------------------------------------------------------------
# pure helpers (unit-tested without network or audio devices)
# --------------------------------------------------------------------------

def verify_media(host_words, path, duration=None):
    """Check a local file against the host's film fingerprint.

    Samples VERIFY_WINDOW-second stretches at 15% / 50% / 85% of the local
    file and aligns each against the host fingerprint. All samples must
    match below VERIFY_BER and agree on one constant offset.

    Returns (delta_seconds, worst_ber) where local_pos = host_pos + delta.
    Raises MatchError with a human explanation when verification fails.
    """
    local_dur, _ = audio_matcher.probe(path)
    if duration and abs(local_dur - duration) > 600:
        raise matcher.MatchError(
            f"Your file runs {local_dur/60:.0f} min, the host's runs "
            f"{duration/60:.0f} min - these look like different cuts.")

    deltas, bers = [], []
    for frac in (0.15, 0.50, 0.85):
        t = max(0.0, min(frac * local_dur, local_dur - VERIFY_WINDOW - 1))
        x = audio_matcher.decode_audio(path, t, VERIFY_WINDOW)
        host_t, ber, _median = fingerprint.fine_align(host_words, x,
                                                      audio_matcher.SR)
        if ber > fingerprint.VERIFY_BER:
            raise matcher.MatchError(
                "Verification failed: your file's audio doesn't match the "
                f"host's (bit error {ber:.2f} at {t/60:.0f} min in). "
                "Sync would be wrong, so it won't start.")
        deltas.append(t - host_t)
        bers.append(ber)
    if max(deltas) - min(deltas) > 1.0:
        raise matcher.MatchError(
            "Verification failed: your file matches in places but with "
            "inconsistent offsets - it's likely a different cut of the film.")
    return float(np.median(deltas)), float(max(bers))


class StateTimeline:
    """The host's play state over time; can answer 'where was the host at
    UTC time t' so viewers can render a delayed copy of the timeline."""

    def __init__(self):
        self.states = []          # list of dicts with pos/utc/playing, utc asc
        self.default_delay = 10.0
        self.lock = threading.Lock()

    def add(self, msg, now=None):
        """now (UTC): when the state came. One stamped far past it is
        refused: only the latest TIMELINE_STATES are kept, and as many from
        the future would leave nothing to follow at the present."""
        pos = float(msg["pos"])
        utc = float(msg["utc"])
        if not (math.isfinite(pos) and math.isfinite(utc)):
            raise ValueError("non-finite state position or timestamp")
        latest = math.inf if now is None else now + STAMP_AHEAD
        if utc > latest:
            raise ValueError("state from the future")
        raw_delay = msg.get("default_delay")
        if raw_delay is not None:
            delay = float(raw_delay)
            if not math.isfinite(delay):
                raise ValueError("non-finite default_delay")
            delay = max(0.0, min(delay, MAX_DEFAULT_DELAY))
        else:
            delay = None
        playing = bool(msg["playing"])
        with self.lock:
            if delay is not None:
                self.default_delay = delay
            if self.states and self.states[-1]["utc"] > latest:
                self.states = [s for s in self.states if s["utc"] <= latest]
            self.states.append({"pos": pos, "utc": utc, "playing": playing})
            self.states.sort(key=lambda s: s["utc"])
            del self.states[:-TIMELINE_STATES]

    def restart(self, now):
        """The clocks have been set right (ViewerSession._hear_clock): keep
        only the states the host stamped lately. Older ones may be stamped
        by a clock since put right, and a film followed along one of those
        would be as far out as that clock was."""
        with self.lock:
            self.states = [s for s in self.states
                           if now - 15.0 <= s["utc"] <= now + 1.0]

    def next_after(self, t):
        """UTC of the first state after t, or None: when the timeline next
        changes for a viewer standing at t."""
        with self.lock:
            for s in self.states:
                if s["utc"] > t:
                    return s["utc"]
            return None

    def at(self, t):
        """(position, playing) on the host timeline at UTC time t.

        Before the first state, a host then playing is taken to have been
        playing all along - from the film's start, if t is before that. The
        relay hands a new viewer the host's latest state only, and waiting
        for that one to come round left the film dark for a whole delay."""
        return self._at(t)[:2]

    def settled(self, t):
        """Where the film belongs at t to be in step with the host by the
        time the host's own film has settled.

        A host's nudge of a quarter of a second is made over five seconds,
        and arrives here as a run of small steps. This viewer is behind the
        host, so the steps to come are here already: heading for where they
        end, its film makes one correction beside the host's, rather than
        one after another behind it. They end with the first state that is
        no step: a nudge after that one is not this one's, nor yet due."""
        pos, playing, i = self._at(t)
        if not playing:
            return pos
        with self.lock:
            settled = pos
            for s in self.states[i + 1:]:
                there = s["pos"] + (t - s["utc"])
                if (not s["playing"] or s["utc"] > t + TRIM_LOOK
                        or abs(there - pos) > TRIM_REACH
                        or abs(there - settled) < NUDGE_TOLERANCE / 2):
                    break
                settled = there
            return settled

    def _at(self, t):
        """(position, playing, index of the state that says so)."""
        with self.lock:
            i = -1
            for s in self.states:
                if s["utc"] > t:
                    break
                i += 1
            if i < 0:
                if not self.states or not self.states[0]["playing"]:
                    return None, False, i
                i = 0
            s = self.states[i]
            if not s["playing"]:
                return s["pos"], False, i
            pos = s["pos"] + (t - s["utc"])
            return (pos, True, i) if pos >= 0.0 else (0.0, False, i)


def state_changed(last, now, by=JUMP_TOLERANCE):
    """True if the host state `now` is not what `last` predicts: the film
    played, paused or moved by more than `by` in between. Both are (pos,
    utc, playing); `last` is None before anything was sent."""
    if last is None:
        return True
    pos0, utc0, playing0 = last
    pos, utc, playing = now
    if playing != playing0:
        return True
    expected = pos0 + (utc - utc0 if playing0 else 0.0)
    return abs(pos - expected) > by


class VoiceBuffer:
    """Host voice fingerprints on the shared clock, assembled into a
    continuous word timeline for delay correlation."""

    def __init__(self):
        self.blocks = []          # (t0_utc, words)
        self.lock = threading.Lock()

    def add(self, t0, words, now=None):
        """now (UTC): when the block came. One stamped far past it is
        refused: the buffer runs back from its latest block, and a single
        one from the future emptied it, and every honest one after."""
        t0 = float(t0)
        if not math.isfinite(t0):
            raise ValueError("non-finite voice timestamp")
        if len(words) > MAX_VOICE_WORDS:
            raise ValueError("oversized voice block")
        latest = math.inf if now is None else now + STAMP_AHEAD
        if t0 > latest:
            raise ValueError("voice from the future")
        with self.lock:
            self.blocks = [b for b in self.blocks if b[0] <= latest]
            self.blocks.append((t0, words))
            self.blocks.sort(key=lambda b: b[0])
            cutoff = self.blocks[-1][0] - 240.0
            self.blocks = [b for b in self.blocks if b[0] >= cutoff]
            if len(self.blocks) > MAX_VOICE_BLOCKS:
                del self.blocks[:-MAX_VOICE_BLOCKS]

    def first_utc(self):
        """UTC the oldest block held starts at, or None while empty."""
        with self.lock:
            return self.blocks[0][0] if self.blocks else None

    def timeline(self, t_from, t_to):
        """(words, base_utc, coverage 0..1) for the requested span.

        The base snaps to the FP_HOP grid the host cuts its words on, so a
        block lands on exact word slots rather than rounded ones.
        """
        if not (math.isfinite(t_from) and math.isfinite(t_to)):
            return np.zeros(0, dtype=np.uint16), 0.0, 0.0
        base = math.floor(t_from / FP_HOP) * FP_HOP
        n = max(0, int(round((t_to - base) / FP_HOP)))
        words = np.zeros(n, dtype=np.uint16)
        filled = np.zeros(n, dtype=bool)
        with self.lock:
            blocks = list(self.blocks)
        for t0, w in blocks:
            i = int(round((t0 - base) / FP_HOP))
            lo, hi = max(i, 0), min(i + len(w), n)
            if lo < hi:
                words[lo:hi] = w[lo - i:hi - i]
                filled[lo:hi] = True
        cov = float(filled.mean()) if n else 0.0
        return words, base, cov


def quiet_words(words, samples, sr, levels):
    """`words` with 0 wherever the microphone heard next to nothing.

    0 is what digital silence has always fingerprinted to, and nothing else
    in practice does. A real microphone's silence is a hiss, whose words are
    noise - and noise, compared at hundreds of delays, fits the film's sound
    at one of them. Sent as 0 they fit nothing anywhere, in viewers of any
    version, and one that knows (measure_delay) leaves them out: with a host
    who talks half the time over the film as loud as they are, 46 probes in
    100 find the delay instead of 26, and with the film at -12 dB, 91 not 65.

    levels: a deque this keeps the last minutes' levels in. Quiet is within
    3 dB of the hiss and well under the loudest: a microphone turned low is
    judged against its own voice (at -52 dBFS, an absolute floor of -50 sent
    nine words in ten as silence), and a voice that never pauses stays near
    its own quietest moments. With nothing 3 dB over the quietest lately,
    it is all one hiss, if it is faint: even speech compressed hard varies
    by more (4 dB; white noise 0.3, a rumble 2.9)."""
    q = int(round(FP_HOP * sr))
    n = len(samples) // q
    rms = np.sqrt(np.mean(np.asarray(samples[:n * q], np.float64)
                          .reshape(n, q) ** 2, axis=1))
    # a word is cut from two half-second windows a hop apart: three hops
    level = np.array([rms[i:i + 3].max(initial=0.0) for i in range(len(words))])
    levels.extend(level)
    low, high = np.percentile(levels, (10, 98))
    quiet = (level < 1.4 * low) & (level < (0.003 if high < 1.4 * low else 0.4 * high))
    return np.where(quiet, 0, words).astype(np.uint16)


def _probe_words(samples, sr):
    """The recording's fingerprint, started at every 25 ms of a hop: a list
    of (seconds into it, words)."""
    step = FP_HOP / fingerprint.FINE_PHASES
    return [(i * step, fingerprint.fingerprint_samples(
                samples[int(round(i * step * sr)):], sr))
            for i in range(fingerprint.FINE_PHASES)]


def _fits(ref, probe):
    """How well a probe (_probe_words) fits `ref` at every place in it, 25 ms
    apart.

    Returns (places, fits): where in ref the probe starts, in seconds, and
    0.5 less the bit error there, 0 being chance. Only the words ref has a
    voice in count, and a fit resting on fewer of them counts for less: it
    is as likely as one of all the probe's words to come about by chance."""
    said = np.concatenate(([0], np.cumsum(ref != 0)))
    places, fits = [], []
    for start, words in probe:
        k = len(words)
        if len(ref) < k:
            continue
        there = np.lib.stride_tricks.sliding_window_view(ref, k)
        wrong = fingerprint._POPCOUNT[there ^ words].astype(np.float32)
        wrong = (wrong * (there != 0)).sum(axis=1)
        n = said[k:] - said[:-k]
        fit = (0.5 - wrong / (16.0 * np.maximum(n, 1))) * np.sqrt(n / k)
        places.append(np.arange(len(there)) * FP_HOP - start)
        fits.append(np.where(n >= MEASURE_WORDS, fit, 0.0))
    places, fits = np.concatenate(places), np.concatenate(fits)
    order = np.argsort(places)
    return places[order], fits[order]


class Delay(float):
    """A measured stream delay, in seconds. `clear`: no other place came
    near fitting as well, so that it can be used unsupported."""
    clear = False


def _best_delay(delays, fits):
    """The Delay that fits best, if it fits well and clearly better than
    any other, else None."""
    k = int(np.argmax(fits))
    best = float(fits[k])
    rival = float(fits[np.abs(delays - delays[k]) > MEASURE_NEAR].max(initial=0.0))
    if (best < 0.5 - fingerprint.DELAY_BER or best - rival < MEASURE_MARGIN
            or best - float(np.median(fits)) < fingerprint.DELAY_MARGIN):
        return None
    delay = float(delays[k])
    if 0 < k < len(fits) - 1:       # a parabola through it and its neighbours
        a, b, c = fits[k - 1], fits[k], fits[k + 1]
        bend = a - 2 * b + c
        if bend < -1e-9:
            delay += float(np.clip(0.5 * (a - c) / bend, -1, 1)
                           * (delays[k + 1] - delays[k]))
    delay = Delay(delay)
    delay.clear = best - rival >= MEASURE_CLEAR
    return delay


def _is_stream(fit, ref, place, probe, film):
    """Whether the `fit` of a probe to the host's words `ref`, at `place`
    seconds into them, is the stream's though the viewer's own film is there
    too: whether it is better than the probe's fit to the film itself. The
    viewer's film alone fits the film better than a microphone that hears it
    under a voice; a stream there has the voice as well.
    film: (words, start) as from ViewerSession._film_heard."""
    words, start = film
    if words is None:
        return False
    k = int(round((place - start) / FP_HOP))    # of ref, the film's first word here
    said = np.zeros(len(words), dtype=bool)     # the same words are counted for both
    lo, hi = max(0, -k), min(len(words), len(ref) - k)
    said[lo:hi] = ref[k + lo:k + hi] != 0
    places, fits = _fits(np.where(said, words, 0).astype(np.uint16), probe)
    return fit - fits[np.abs(places - start) <= 0.15].max(initial=0.0) > OWN_REAL


def measure_delay(voice_buf, samples, sr, probe_t0, own=None, film=(None, 0.0),
                  same=None, probe=None):
    """How far behind the live host is this viewer's stream?

    samples: loopback audio whose first sample was heard at probe_t0
    (shared-clock UTC). Aligned against the host's voice timeline below
    the fingerprint hop. Returns a Delay, or None when inconclusive.

    A probe heard D late holds host voice up to its own end minus D, and
    the alignment needs all of it inside the reference - so the reference
    runs past the probe's end. One that stopped 5 s after a 10 s probe
    began could only align streams 5 s or more behind. That tail arrives
    up to VOICE_SETTLE after the probe: callers ask at once, for a stream
    far enough behind not to need it, and again then.

    The look-back stops at the oldest voice held. A viewer who joined
    30 s ago holds no host voice from 90 s ago - the relay does not
    replay it - and scoring that as a dropout kept every viewer under
    the coverage gate for its first ~80 s. A stream further behind than
    the voice held can then only align by chance: another reason callers
    use a delay only once a second measurement agrees.

    own: the delay this viewer's own film shows at, if its sound is in the
    recording and the host's microphone hears the film too. The two align
    there whether the film is in the right place or not, so a fit there
    counts only if the host's voice is in it (_is_stream). Failing that the
    next best place is asked about - but not one where the host's film was
    at the scene the viewer's is at: that is the viewer's film again.
    film: that scene, from ViewerSession._film_heard. same: callable ->
    whether the host's film was at it a given delay ago too.
    probe: the samples' _probe_words, if known.
    """
    first = voice_buf.first_utc()
    if first is None:
        return None
    probe_end = probe_t0 + len(samples) / sr
    ref, base, cov = voice_buf.timeline(
        max(probe_t0 - MEASURE_LOOKBACK, first), probe_end + MEASURE_EARLY)
    probe_words = int(len(samples) / sr / FP_HOP)
    if cov < 0.8 or len(ref) < probe_words + 20:
        return None
    try:
        probe = probe or _probe_words(samples, sr)
    except matcher.MatchError:
        return None
    places, fits = _fits(ref, probe)
    delays = probe_t0 - base - places
    delay = _best_delay(delays, fits)
    if own is not None:
        there = float(fits[np.abs(delays - own) <= 0.15].max(initial=0.0))
        if ((delay is None or abs(delay - own) <= OWN_FILM)
                and not _is_stream(there, ref, probe_t0 - own - base, probe, film)):
            delay = _best_delay(delays, np.where(np.abs(delays - own) <= MEASURE_NEAR,
                                                 0.0, fits))
            if delay is not None:
                delay.clear = False     # one place did come near, if not the stream's
        if delay is not None and abs(delay - own) > MEASURE_NEAR and same(delay):
            return None
    if delay is None:
        return None
    # clock sync and device latency put a stream with next to no delay a
    # little either side of 0
    if not (-MEASURE_EARLY <= delay <= MEASURE_LOOKBACK):
        return None
    if delay < 0.0:
        clear, delay = delay.clear, Delay(0.0)
        delay.clear = clear
    return delay


class ListenTracker:
    """Listen-mode host position from a stream of matches and misses.

    Kept separate from the audio so the pause logic can be tested. The
    old version marked a pause by relabelling the last good anchor
    "paused" - at that anchor's own, old timestamp - which told every
    viewer the host had stopped where it was up to 14 s earlier: films
    jumped back and paused early, and any quiet passage did the same.
    Here a pause needs MISSES_FOR_PAUSE misses in a row, is placed where
    the audio actually stopped, and a resume is dated to when playback
    restarted rather than when it was noticed.
    """

    def __init__(self):
        self.anchor = None        # (pos, utc, playing) - what hosts send
        self.misses = 0
        self.first_miss_utc = None

    def predicted(self, utc):
        if self.anchor is None:
            return None
        pos, at, playing = self.anchor
        return pos + (utc - at if playing else 0.0)

    def hit(self, pos, utc):
        """The film was at `pos` when a recording starting at `utc` began."""
        if self.anchor is not None and not self.anchor[2]:
            paused_pos, paused_at, _ = self.anchor
            ran = pos - paused_pos
            # resumed from where it paused: date the restart, not the notice
            if -0.5 <= ran <= utc - paused_at:
                self.anchor = (paused_pos, utc - max(ran, 0.0), True)
                self.misses = 0
                return self.anchor
        self.anchor = (pos, utc, True)
        self.misses = 0
        return self.anchor

    def miss(self, utc, stopped_utc=None):
        """A recording starting at `utc` found no film. `stopped_utc` is
        when the audio went silent, if that could be seen."""
        self.misses += 1
        if self.misses == 1:
            self.first_miss_utc = utc
        if (self.anchor is None or not self.anchor[2]
                or self.misses < MISSES_FOR_PAUSE):
            return self.anchor
        when = stopped_utc if stopped_utc is not None else self.first_miss_utc
        when = max(when, self.anchor[1])
        self.anchor = (self.predicted(when), when, False)
        return self.anchor


def trailing_silence_start(samples, sr, min_run=1.0):
    """Offset (s) where a trailing run of digital silence of at least
    `min_run` begins, or None - how a paused player shows up on a
    BlackHole-style loopback that keeps delivering zeros."""
    blk = int(0.25 * sr)
    if blk <= 0 or len(samples) < blk:
        return None
    n = len(samples) // blk
    peaks = np.abs(samples[:n * blk].reshape(n, blk)).max(axis=1)
    quiet = peaks < audio_capture.SILENCE
    tail = samples[n * blk:]
    if tail.size and float(np.abs(tail).max()) >= audio_capture.SILENCE:
        return None
    need = max(1, int(round(min_run / 0.25)))
    run = 0
    for i in range(n - 1, -1, -1):
        if quiet[i]:
            run += 1
        else:
            break
    if run < need:
        return None
    return (n - run) * 0.25


def silence_start(samples, sr, min_run=1.0):
    """Alias for trailing_silence_start."""
    return trailing_silence_start(samples, sr, min_run=min_run)


# --------------------------------------------------------------------------
# websocket plumbing (sync client, one thread per direction)
# --------------------------------------------------------------------------

class Link:
    """Small wrapper over websockets.sync. Messages land in `inbox`, which
    outlives any one connection so a reconnect keeps the same reader."""

    def __init__(self, url, inbox):
        before = time.perf_counter()
        self.ws = _open(url)
        self.time = _dated(self.ws, before, time.perf_counter())
        self.inbox = inbox
        self.alive = True
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        try:
            for raw in self.ws:
                try:
                    msg = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if isinstance(msg, dict):
                    self.inbox.put(msg)
        except Exception:
            pass
        self.alive = False
        self.inbox.put({"type": "_closed", "link": id(self)})

    def send(self, obj):
        self.ws.send(json.dumps(obj))

    def close(self):
        self.alive = False
        try:
            self.ws.close()
        except Exception:
            pass


def _open(url):
    """The relay's websocket, verified against netcerts' roots for wss://.

    Left to itself, websockets verifies a wss:// relay with Python's
    default context, and in the shipped Mac app that context has no CA
    roots at all: every TLS relay, a Cloudflare tunnel's included, failed
    with CERTIFICATE_VERIFY_FAILED. ws:// gets no context, as before -
    websockets refuses one there.
    """
    from websockets.sync.client import connect

    # Entered by hand because this connection outlives any `with` block;
    # websockets 17.1 deprecates a bare connect() and older versions lack
    # its legacy=True alternative.
    if urlsplit(url).scheme != "wss":
        return connect(url, max_size=MAX_FRAME, open_timeout=10).__enter__()
    return netcerts.verified(
        lambda ctx: connect(url, max_size=MAX_FRAME, open_timeout=10,
                            ssl=ctx).__enter__())


def _dated(ws, before, after):
    """The time by the relay's answer to the websocket's opening, as
    (offset, uncertainty) for SharedClock.correct, or None.

    Every HTTP answer carries a Date, and a released relay's is no
    exception, so the relay need not know it is being asked. It is whole
    seconds, cut short: half a second is added, and given as the error."""
    try:
        when = email.utils.parsedate_to_datetime(
            ws.response.headers["Date"]).timestamp()
    except Exception:       # no Date, or none that reads as one
        return None
    return when + 0.5 - (before + after) / 2, 0.5 + (after - before) / 2


def _sync_clock(clock, say):
    """Set the shared clock by internet time. Returns False if none could be
    had: _relay_clock then sets it once there is a relay."""
    say("Syncing clock...")
    try:
        clock.sync()
        return True
    except OSError:
        return False


def _relay_clock(clock, link, say):
    """Set the clock by the relay's, where internet time cannot be had.

    A network that lets no UDP out on port 123 used to mean no party there
    at all. Good to half a second only, and that is enough: what matters is
    that the clock runs evenly, for a viewer measures its stream's delay
    against the same clock that it places its film by."""
    if link.time is None:
        raise RuntimeError(
            "Internet time cannot be reached - this network may block it (UDP "
            "port 123) - and the relay does not give the time either.")
    clock.correct(*link.time)
    say("Internet time cannot be reached - this network may block it (UDP "
        "port 123). Going by the relay's clock.")
    diagnostics.log("watch party: no internet time (UDP port 123); using the relay's clock, "
                    f"good to {link.time[1]:.1f} s")


# A free Cloudflare quick tunnel holds 200 connections at once - the host's
# and 199 viewers' (measured 2026-10-22) - and answers the next with 429.
# That once read "it answered HTTP 429, not as a relay".
TUNNEL_FULL = ("the party is full - a free Cloudflare tunnel takes about "
               "200 people at once (HTTP 429)")


def _why(exc):
    """What an attempt to open the relay's websocket ran into, in a few
    words for the user - or None when nothing went wrong but that nothing
    answered (refused, no such host, timed out), which "could not reach
    the relay" already says. Without this, a certificate that will never
    verify or an https:// address looked just like a relay that was down."""
    from websockets.exceptions import InvalidHandshake, InvalidStatus, InvalidURI

    if isinstance(exc, InvalidURI):
        return "not a ws:// or wss:// address"
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "its certificate did not verify"
    if isinstance(exc, ssl.SSLError):
        return "its TLS handshake failed"
    if isinstance(exc, InvalidStatus):
        code = exc.response.status_code
        if code in (502, 504):      # a tunnel or proxy with nothing behind it
            return f"it answered HTTP {code}; is the relay behind it running?"
        if code == 530:             # Cloudflare's, for a tunnel that stopped
            return f"it answered HTTP {code}; is its tunnel still running?"
        if code == 429:             # a quick tunnel's connections are all taken
            return TUNNEL_FULL
        return f"it answered HTTP {code}, not as a relay"
    if isinstance(exc, InvalidHandshake):
        return "it did not answer as a relay"
    return None


def _connect(url, inbox, hello, ok_types, stop, deadline):
    """Open a Link and send `hello`, retrying with backoff until a reply
    in ok_types arrives. Returns (link, reply); raises RuntimeError with
    the relay's reason if it refuses, or once out of time "could not
    reach the relay" and what the last attempt ran into (see _why) - or,
    if its tunnel was full, just that the party is full."""
    delay, last = 1.0, None
    while not stop.is_set():
        link, last, sent = None, None, False
        try:
            link = Link(url, inbox)
            if not stop.is_set():
                link.send(hello)
                sent = True
                wait_until = time.monotonic() + 10
                while time.monotonic() < wait_until and not stop.is_set():
                    try:
                        left = wait_until - time.monotonic()
                        msg = inbox.get(timeout=min(0.2, max(0.01, left)))
                    except queue.Empty:
                        continue
                    t = msg.get("type")
                    if t in ok_types:
                        return link, msg
                    if t == "error":
                        link.close()
                        raise RuntimeError(msg.get("reason") or "refused")
                    if t == "_closed" and msg.get("link") == id(link):
                        break
                    # anything else predates this connection; drop it
        except RuntimeError:
            raise
        except Exception as e:
            last = e
        if link is not None:
            if sent and stop.is_set() and hello.get("type") in ("create", "resume"):
                try:
                    link.send({"type": "end"})
                except Exception:
                    pass
            link.close()
        if stop.is_set() or time.monotonic() + delay > deadline:
            break
        stop.wait(delay)
        delay = min(delay * 2, 8.0)
    why = _why(last)
    if why == TUNNEL_FULL:
        raise RuntimeError(why)     # it was reached; there is no room
    raise RuntimeError("could not reach the relay"
                       + (f" - {why}" if why else ""))


# --------------------------------------------------------------------------
# host engine
# --------------------------------------------------------------------------

class HostSession:
    """Fingerprints the film, opens a room, then broadcasts position hints
    and voice fingerprints. Position comes from a player callback when the
    film plays inside StreamSync, or from loopback listening when it plays
    anywhere else on the host machine.
    """

    def __init__(self, relay_url, video_path, events, password=None,
                 position_source=None, mic_name=None, speaker_name=None,
                 default_delay=10.0, title=None):
        """events: queue receiving ("session", text) tuples for the UI.
        position_source: callable -> (pos_seconds, playing, perf_counter
        when that was true) - or the older (pos, playing) - or None to use
        loopback listening."""
        self.relay_url = relay_url
        self.video_path = video_path
        self.events = events
        self.password = password
        self.position_source = position_source
        self.mic_name = mic_name
        self.speaker_name = speaker_name
        self.default_delay = default_delay
        self.title = title or "session"
        self.clock = SharedClock()
        self.code = None
        self.token = None
        self.viewers = 0
        self.stop_flag = threading.Event()
        self.link = None
        self.inbox = queue.Queue()
        self.tracker = ListenTracker()
        self._levels = collections.deque(maxlen=1200)   # five minutes: quiet_words
        self._mon_lock = threading.Lock()
        self._monitors = []
        self.last_said = ""       # see _say

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        """User ended it: tell viewers now rather than after the relay's
        reconnect grace period."""
        self.stop_flag.set()
        link = self.link
        if link is not None:
            try:
                link.send({"type": "end"})
            except Exception:
                pass
            link.close()
        self._shutdown()

    def _left_while_connecting(self):
        """True if the user left while _connect was reaching the relay.
        stop() then said goodbye on the link before this one, or on none,
        and the relay - which lets a resume displace a stale host socket -
        has since given this one the room: end it here, or the room
        outlives the session. self.link is set before this is asked, so a
        Leave landing after it finds this link itself."""
        if not self.stop_flag.is_set():
            return False
        self._send({"type": "end"})
        link = self.link
        if link is not None:
            link.close()
        return True

    def _register_monitor(self, *args, **kwargs):
        with self._mon_lock:
            if self.stop_flag.is_set():
                return None
            mon = audio_capture.AudioMonitor(*args, **kwargs)
            self._monitors.append(mon)
            return mon

    def _shutdown(self):
        with self._mon_lock:
            self.stop_flag.set()
            monitors = list(self._monitors)
        self.clock.stop()
        link = self.link
        if link is not None:
            link.close()
        for m in monitors:
            m.stop()

    def _say(self, text):
        # Why a session ended, for the Watch party window: every way it
        # ends says so before the stop flag goes up, and the window reads
        # it from here once the flag is up, where the queue may not have
        # delivered it yet. A line from a loop still winding down after
        # the flag does not replace it.
        if not self.stop_flag.is_set():
            self.last_said = text
        self.events.put(("session", text))

    def _send(self, obj):
        try:
            self.link.send(obj)
        except Exception:
            pass     # a dropped link reconnects; the next beat goes out

    def _run(self):
        try:
            timed = _sync_clock(self.clock, self._say)
            self.clock.resync_every()
            if self.stop_flag.is_set():
                return
            self._say("Fingerprinting your file (one-way hashes only)...")
            words = fingerprint.fingerprint_file(self.video_path)
            duration, _ = audio_matcher.probe(self.video_path)
            if self.stop_flag.is_set():
                return

            self._say("Connecting to relay...")
            try:
                self.link, msg = _connect(
                    self.relay_url, self.inbox,
                    {"type": "create", "password": self.password,
                     "meta": {"title": self.title, "duration": duration}},
                    ("created",), self.stop_flag, time.monotonic() + 20)
            except RuntimeError:
                if self.stop_flag.is_set():
                    return
                raise
            self.code, self.token = msg["code"], msg.get("token")
            if self._left_while_connecting():
                return
            if not timed:
                _relay_clock(self.clock, self.link, self._say)
            self._say(f"Session live - code {self.code}. Waiting for viewers.")

            # publish the film fingerprint for verification (cached by relay)
            chunks = [words[i:i + FP_CHUNK_WORDS]
                      for i in range(0, len(words), FP_CHUNK_WORDS)]
            self.link.send({"type": "fp_meta", "ck": "fp_meta",
                            "chunks": len(chunks), "words": len(words),
                            "duration": duration, "title": self.title})
            for i, ch in enumerate(chunks):
                self.link.send({"type": "fp_chunk", "ck": f"fp_chunk_{i}",
                                "i": i, "data": _b64(ch)})

            threading.Thread(target=self._voice_loop, daemon=True).start()
            if self.position_source is None:
                threading.Thread(target=self._listen_loop, daemon=True).start()
            threading.Thread(target=self._state_loop, daemon=True).start()

            # What viewers do is said one line at a time, the latest: a single
            # viewer, sending verdicts as fast as it could, put 6,700 lines a
            # second into the window's queue.
            news, said_at = None, -math.inf
            while not self.stop_flag.is_set():
                due = said_at + VIEWER_LINE_EVERY - time.monotonic()
                if news is not None and due <= 0:
                    self._say(news)
                    news, said_at = None, time.monotonic()
                try:
                    msg = self.inbox.get(timeout=1.0 if news is None else max(0.01, due))
                except queue.Empty:
                    continue
                t = msg.get("type")
                if t == "viewers":
                    try:
                        self.viewers = int(msg.get("n", 0))
                    except (KeyError, TypeError, ValueError):
                        continue
                    news = (f"Session {self.code} - "
                            f"{self.viewers} viewer(s) connected.")
                elif t == "verified":
                    try:
                        ok = bool(msg.get("ok"))
                        viewers = msg.get("viewers", "?")
                    except (KeyError, TypeError, ValueError):
                        continue
                    news = (f"A viewer {'verified their copy' if ok else 'FAILED verification'}"
                            f" ({viewers} connected).")
                elif t == "_closed":
                    if self.stop_flag.is_set():
                        break
                    if self.link and msg.get("link") not in (None, id(self.link)):
                        continue         # an old connection's farewell
                    self._say("Relay connection lost - reconnecting...")
                    try:
                        self.link, _ = _connect(
                            self.relay_url, self.inbox,
                            {"type": "resume", "code": self.code,
                             "token": self.token},
                            ("resumed",), self.stop_flag,
                            time.monotonic() + RECONNECT_FOR)
                    except RuntimeError as e:
                        if self.stop_flag.is_set():
                            break
                        self._say(f"Relay connection lost ({e}). "
                                  "Session ended.")
                        break
                    if self._left_while_connecting():
                        break
                    self._say(f"Session {self.code} - reconnected.")
        except Exception as e:
            if not self.stop_flag.is_set():
                self._say(f"Host session error: {e}")
                traceback.print_exc()
        finally:
            # nothing keeps recording once the session is over - the old
            # threads ran (mic open) until the app quit
            self._shutdown()

    def _current_state(self):
        if self.position_source is not None:
            try:
                got = self.position_source()
            except Exception:
                return None
            pos, playing = got[0], got[1]
            if pos is None:
                return None
            at = self.clock.perf_to_utc(got[2]) if len(got) > 2 else self.clock.utc()
            return pos, at, playing
        return self.tracker.anchor

    def _state_loop(self):
        """The host's state to viewers: at once when the film plays, pauses,
        jumps or starts on a nudge, and every STATE_INTERVAL besides. Sent on
        the heartbeat alone, a pause reached viewers up to 2 s late - they
        played on past it, then stepped back - and a jump landed as late."""
        seq, last, sent_at, early_at = 0, None, None, -math.inf
        while not self.stop_flag.is_set():
            st = self._current_state()
            if st is not None and self.link is not None:
                now = time.monotonic()
                early = state_changed(last, st) or (
                    now - early_at >= STATE_INTERVAL
                    and state_changed(last, st, NUDGE_TOLERANCE))
                if early or now - sent_at >= STATE_INTERVAL:
                    if early:
                        early_at = now
                    pos, utc, playing = st
                    self._send({"type": "state", "ck": "state", "seq": seq,
                                "pos": pos, "utc": utc, "playing": playing,
                                "default_delay": self.default_delay})
                    seq += 1
                    last, sent_at = st, now
            self.stop_flag.wait(STATE_CHECK)

    def _voice_loop(self):
        """Voice words cut on the UTC grid (word k covers utc k*FP_HOP), so
        a viewer can lay every block onto one exact timeline."""
        mon = self._register_monitor("mic", self.mic_name, keep=30)
        if mon is None:
            return
        n = int(round(VOICE_CHUNK / FP_HOP))
        span = n * FP_HOP + fingerprint.FP_WIN
        k = None
        try:
            while not self.stop_flag.is_set():
                try:
                    if k is None or not mon.running():
                        if self.stop_flag.is_set():
                            break
                        was_running = mon.running()
                        mark = mon.mark()            # (re)open the device
                        if not was_running or mon.last_stamp() is None:
                            if not mon.wait_for(mark, 5.0):
                                raise RuntimeError("microphone delivered nothing")
                        if self.stop_flag.is_set():
                            break
                        now = self.clock.perf_to_utc(time.perf_counter())
                        k = math.ceil(now / FP_HOP) + 1
                    if self.stop_flag.is_set():
                        break
                    if not -span <= self.clock.utc() - k * FP_HOP <= 20.0:
                        k = None            # the clock was stepped: this word is long
                        continue            # past, or a long way off
                    start = mon.frame_at(self.clock.utc_to_perf(k * FP_HOP))
                    samples, sr, _, _ = mon.capture_span(
                        span, start=start, allow_silence=True, timeout=span + 5)
                    if self.stop_flag.is_set():
                        break
                    words = quiet_words(fingerprint.fingerprint_samples(samples, sr)[:n],
                                        samples, sr, self._levels)
                    self._send({"type": "voice", "t0": k * FP_HOP,
                                "data": _b64(words)})
                    k += n
                except matcher.MatchError:
                    k = None
                except Exception:
                    k = None
                    self.stop_flag.wait(2.0)
        finally:
            mon.stop()

    def _listen_loop(self):
        """Track the film's position by listening to the host machine:
        back-to-back recordings, so a pause is seen within one of them."""
        mon = self._register_monitor("loopback", self.speaker_name, keep=60)
        if mon is None:
            return
        try:
            if self.stop_flag.is_set():
                return
            start = mon.mark()
            need = int(round(LISTEN_SECONDS * mon.sr))
            tries = 0
            silent_from = None        # utc where trailing silence began, if any
            while not self.stop_flag.is_set():
                try:
                    samples, sr, t0, _ = mon.capture_span(
                        LISTEN_SECONDS, start=start, allow_silence=True)
                    start += need
                    utc_start = self.clock.perf_to_utc(t0)
                except RuntimeError:
                    if self.stop_flag.is_set():
                        break
                    # A stalled loopback (WASAPI sends nothing while nothing
                    # plays) or a dead device. The pause happened when the
                    # audio stopped, not when this wait gave up on it.
                    last = mon.last_stamp()
                    stopped = None if last is None else self.clock.perf_to_utc(last)
                    if silent_from is None:
                        silent_from = stopped
                    if self.stop_flag.is_set():
                        break
                    start = mon.mark()
                    self.tracker.miss(stopped or self.clock.utc(), stopped_utc=silent_from)
                    continue
                quiet = trailing_silence_start(samples, sr)
                all_silent = (samples.size == 0
                              or float(np.abs(samples).max()) < audio_capture.SILENCE)
                if quiet is None:
                    silent_from = None
                elif quiet > 0.0 or silent_from is None:
                    silent_from = utc_start + quiet
                if all_silent:
                    if silent_from is None:
                        silent_from = utc_start
                    self.tracker.miss(utc_start, stopped_utc=silent_from)
                    continue
                tries += 1
                guess = self.tracker.predicted(utc_start)
                wide = guess is None or (self.tracker.misses >= 3 and tries % 3 == 0)
                lo = None if wide else guess - LISTEN_NEAR
                hi = None if wide else guess + LISTEN_NEAR
                try:
                    feats = audio_matcher.prep_capture(samples, sr)
                    t, score, z = audio_matcher.find_match_audio(
                        self.video_path, feats, lo, hi)
                except matcher.MatchError:
                    t, score, z = None, 0.0, 0.0
                if t is not None and z >= audio_matcher.Z_OK and \
                        score >= audio_matcher.SCORE_OK:
                    self.tracker.hit(t, utc_start)
                else:
                    self.tracker.miss(utc_start, stopped_utc=silent_from)
        finally:
            mon.stop()


# --------------------------------------------------------------------------
# viewer engine
# --------------------------------------------------------------------------

class ViewerSession:
    """Joins a room, verifies the local file, then drives the player along
    the host's timeline delayed by this viewer's measured stream delay."""

    def __init__(self, relay_url, code, video_path, player, events,
                 password=None, speaker_name=None):
        self.relay_url = relay_url
        self.code = code
        self.video_path = video_path
        self.player = player
        self.events = events
        self.password = password
        self.speaker_name = speaker_name
        self.clock = SharedClock()
        self.timeline = StateTimeline()
        self.voice = VoiceBuffer()
        self.delta = 0.0          # local file pos = host pos + delta
        self.delay = None         # personal stream delay (None = use default)
        self.offset = 0.0         # the user's nudges: + moves the film ahead
        self._film_words = None   # the host's film fingerprint, once it has come
        self._measured = []       # the latest delays measured: _take_delay
        self._settled = False     # the last measurement bore the delay out
        self._arrivals = collections.deque(maxlen=3)    # see _hear_clock
        self._skew = 0.0          # the host's clock less this one, if they disagree
        self._usual = None        # how late its voice came when the delay was measured
        self._own = collections.deque(maxlen=600)   # a minute at least: _own_film
        self.verified = False
        self.stop_flag = threading.Event()
        self.link = None
        self.inbox = queue.Queue()
        self._fp_lock = threading.Lock()
        self._fp_chunks = {}
        self._fp_meta = None
        self._refused = None      # the relay's reason for turning us away
        self._mon_lock = threading.Lock()
        self._monitor = None
        self._wake = threading.Event()   # a host state came, or the session ended
        self.last_said = ""       # see _say

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        self.stop_flag.set()
        self._wake.set()
        link = self.link
        if link is not None:
            link.close()
        self._shutdown()

    def _left_while_connecting(self):
        """True if the user left while a join was reaching the relay: stop()
        closed the link before this one, or none, so close this one too.
        self.link is set before this is asked, so a Leave landing after
        it finds this link itself."""
        if not self.stop_flag.is_set():
            return False
        link = self.link
        if link is not None:
            link.close()
        return True

    def _shutdown(self):
        with self._mon_lock:
            self.stop_flag.set()
            mon = self._monitor
        self._wake.set()
        self.clock.stop()
        link = self.link
        if link is not None:
            link.close()
        with self._fp_lock:
            self._fp_chunks.clear()
        if mon is not None:
            mon.stop()

    def _say(self, text):
        if not self.stop_flag.is_set():
            self.last_said = text     # see HostSession._say
        self.events.put(("session", text))

    def effective_delay(self):
        return (self.delay if self.delay is not None
                else self.timeline.default_delay)

    def _host_time(self, perf):
        """The host's UTC at a perf_counter() reading."""
        return self.clock.perf_to_utc(perf) + self._skew

    def _hear_clock(self, utc):
        """Host voice recorded up to `utc`, by the host's clock, has arrived.

        A host whose network blocks internet time goes by the relay's clock,
        which in a party hosted through a tunnel is its own computer's, and
        can be minutes out. A little behind only adds to the delay measured
        here; ahead, there is none to measure. A block is sent as soon as it
        is recorded, so three in a row as far off settle it.

        Clocks can part company mid-party too: a Mac's perf_counter() stands
        still while it sleeps. A delay measured before that is still the
        stream's, and what has changed is only how the host's stamps read
        here, by as much as they now come sooner or later than they did when
        it was measured. An offset there from the start is in the delay
        already, and is left alone."""
        self._arrivals.append(utc - self.clock.utc())
        came = self._voice_came()
        if came is None:
            return
        self.clock.steady = True
        if self.delay is not None and self._usual is None:
            self._usual = came      # measured before its voice came evenly
            return
        usual, ahead = ((0.0, CLOCK_AHEAD) if self._usual is None
                        else (self._usual, CLOCK_STEP))
        moved = came - usual
        if not -CLOCK_BEHIND <= moved <= ahead:
            self._skew += moved
            self._measured.clear()
            self._settled = False
            self.timeline.restart(self._host_time(time.perf_counter()))
            diagnostics.log(f"watch party: the host's clock is {self._skew:+.1f} s off this one's")

    def _voice_came(self):
        """How long before the host stamped it the last voice came, less the
        skew allowed for: a little under 0. None unless three agree."""
        if len(self._arrivals) < 3 or max(self._arrivals) - min(self._arrivals) > CLOCK_AGREE:
            return None
        return max(self._arrivals) - self._skew

    def _take_delay(self, d):
        """Take in a measured delay. Returns whether the delay is settled:
        this one and another before it agree.

        One measurement alone moves nothing, however well it fitted: used
        as it came, one in the wrong place put the film seconds off, and a
        true change - the stream stalled, or skipped to live - was averaged
        in at 30% every 25 s. Two that agree are the delay, at once. Only
        the first may go in alone, if it is clear: the film stands on the
        host's guess till then, and under a host who seldom talks a second
        measurement can be minutes off. (Not before the clocks are known to
        agree, or the correction would be missing from it.)"""
        near = [x for x in self._measured if abs(x - d) <= MEASURE_AGREE] + [d]
        settled = len(near) >= 2
        self._measured = (near if settled else self._measured + [d])[-MEASURE_KEEP:]
        came = self._voice_came()
        if not settled and not (self.delay is None and getattr(d, "clear", False)
                                and came is not None):
            return False
        if came is not None:        # else a step is just coming in: not to be missed
            self._usual = came
        first = self.delay is None
        self.delay = float(np.median(near[-MEASURE_KEEP:]))
        self._say(f"Your stream delay: {self.delay:.2f}s "
                  f"({'measured' if first else 'updated'}).")
        return settled

    def _note_own_film(self, perf, host_pos):
        """Keep where the viewer's own film would be measured at `perf`, were
        its sound in a recording: the delay it is really playing at, nudges
        and all; None while that is changing, False while it is silent."""
        if host_pos is None or getattr(self.player, "_muted", None):
            place = False
        else:
            cur = self.player.clock() if self.player.heading(perf) is None else None
            place = (None if cur is None else self.effective_delay()
                     - (cur[0] + (perf - cur[1]) - host_pos - self.delta))
        self._own.append((perf, place))

    def _own_film(self, start, end):
        """The delay this viewer's own film shows at in a recording from
        `start` to `end` (perf_counter), False if it was silent throughout,
        None if it moved or stopped meanwhile. Of the recording's moment: a
        nudge since then put the film elsewhere."""
        seen = [place for perf, place in list(self._own)
                if start - 1.5 * FOLLOW_INTERVAL <= perf <= end]
        if all(place is False for place in seen):
            return False
        if any(place is None or place is False for place in seen) or \
                max(seen) - min(seen) > OWN_FILM:
            return None
        return float(np.median(seen))

    def _film_heard(self, at, delay, seconds):
        """(words, start): the film's words over `seconds` from where the
        host's was at `at` less `delay`, and how far into them that is, with
        a second to spare each side. (None, 0) unless it played on through."""
        since = at - delay
        a, playing = self.timeline.at(since)
        b, still = self.timeline.at(since + seconds)
        if not (playing and still) or abs(b - a - seconds) > 0.1:
            return None, 0.0
        first = int(a / FP_HOP) - 4
        last = int((a + seconds) / FP_HOP) + 5
        if first < 0 or last > len(self._film_words):
            return None, 0.0
        return self._film_words[first:last], a - first * FP_HOP

    def _same_scene(self, at, one, other, seconds):
        """Whether the host's film sounded the same over `seconds` from `at`
        less one delay as less the other: the host went back and played a
        scene again, or the film repeats itself. Second by second, for the
        going back can come in the middle."""
        a, b = [], []
        for s in range(int(seconds)):
            (p, x), (q, y) = (self.timeline.at(at + s - d) for d in (one, other))
            if x and y:
                p, q = (int(round(v / FP_HOP)) for v in (p, q))
                a.append(self._film_words[p:p + 4])
                b.append(self._film_words[q:q + 4])
        if len(a) < 3:
            return False
        a, b = np.concatenate(a), np.concatenate(b)
        n = min(len(a), len(b)) - 1
        return min(fingerprint.ber_at(a[1 + lag:n + lag], b[1:n])
                   for lag in (-1, 0, 1)) < SAME_FILM

    def _host_hears_film(self):
        """Whether the host's microphone picks up the host's film: whether
        the voice's words, over the whole look-back, fit the film's own at
        the place it was playing better than at places seconds away."""
        if self._film_words is None:
            return True
        now = self._host_time(time.perf_counter())
        words, base, _ = self.voice.timeline(now - MEASURE_LOOKBACK, now)
        second = int(round(1.0 / FP_HOP))
        at = np.full(len(words), -10 ** 6)      # the film's word at each of the voice's
        for i in range(0, len(words), second):
            pos, playing = self.timeline.at(base + i * FP_HOP)
            if playing:
                there = at[i:i + second]
                there[:] = int(round(pos / FP_HOP)) + np.arange(len(there))
        off = {}
        for lag in range(-8, 9):
            k = at + lag
            ok = (words != 0) & (k >= 0) & (k < len(self._film_words))
            if ok.sum() < 80:           # 20 s of voice: too little to rule it out
                return True
            off[lag] = fingerprint.ber_at(words[ok], self._film_words[k[ok]])
        chance = np.mean([v for lag, v in off.items() if abs(lag) >= 4])
        return bool(chance - min(off[lag] for lag in (-1, 0, 1)) > FILM_IN_VOICE)

    def _join(self, deadline):
        return _connect(self.relay_url, self.inbox,
                        {"type": "join", "code": self.code,
                         "password": self.password},
                        ("joined",), self.stop_flag, deadline)

    def _run(self):
        try:
            timed = _sync_clock(self.clock, self._say)
            self.clock.resync_every()
            if self.stop_flag.is_set():
                return
            self._say("Connecting to relay...")
            try:
                self.link, _ = self._join(time.monotonic() + 20)
            except RuntimeError as e:
                if not self.stop_flag.is_set():
                    self._say(f"Could not join: {e}")
                return
            if self._left_while_connecting():
                return
            if not timed:
                _relay_clock(self.clock, self.link, self._say)
            threading.Thread(target=self._recv_loop, daemon=True).start()

            # wait until the film fingerprint has fully arrived
            self._say("Waiting for session data...")
            deadline = time.monotonic() + 60
            host_words, host_duration = None, None
            while time.monotonic() < deadline and not self.stop_flag.is_set():
                with self._fp_lock:
                    meta = self._fp_meta
                    if meta is not None:
                        n_chunks = meta["chunks"]
                        if all(i in self._fp_chunks for i in range(n_chunks)):
                            chunks = [self._fp_chunks[i] for i in range(n_chunks)]
                            host_duration = meta.get("duration")
                            self._fp_chunks.clear()
                            host_words = self._film_words = np.concatenate(chunks)
                            break
                self.stop_flag.wait(0.3)
            if host_words is None:
                if self.stop_flag.is_set():
                    return    # the reason (refused, ended, ...) was already said
                raise RuntimeError("Session data never arrived - is the "
                                   "host still fingerprinting?")

            self._say("Verifying your copy against the host's hashes...")
            self.delta, ber = verify_media(host_words, self.video_path,
                                           host_duration)
            self.verified = True
            self._send({"type": "verified", "ok": True, "offset": self.delta})
            self._say(f"Verified (bit error {ber:.2f}, file offset "
                      f"{self.delta:+.2f}s). Following the session.")

            threading.Thread(target=self._measure_loop, daemon=True).start()
            self._follow_loop()
        except matcher.MatchError as e:
            self._send({"type": "verified", "ok": False})
            self._say(str(e))
        except Exception as e:
            if not self.stop_flag.is_set():
                self._say(f"Viewer session error: {e}")
                traceback.print_exc()
        finally:
            self._shutdown()

    def _send(self, obj):
        try:
            self.link.send(obj)
        except Exception:
            pass

    def _recv_loop(self):
        while not self.stop_flag.is_set():
            try:
                msg = self.inbox.get(timeout=1.0)
            except queue.Empty:
                continue
            t = msg.get("type")
            try:
                if t == "state":
                    self.timeline.add(msg, now=self.clock.utc() + self._skew)
                    self._wake.set()
                elif t == "voice":
                    words = _unb64(msg["data"])
                    self._hear_clock(float(msg["t0"]) + len(words) * FP_HOP
                                     + fingerprint.FP_WIN)
                    self.voice.add(msg["t0"], words,
                                   now=self.clock.utc() + self._skew)
                elif t == "fp_meta":
                    chunks = msg["chunks"]
                    if (isinstance(chunks, bool) or not isinstance(chunks, int)
                            or not (1 <= chunks <= MAX_FP_CHUNKS)):
                        raise ValueError("invalid fp_meta chunks")
                    # The film's length is only for telling a different cut
                    # apart (verify_media), and a host whose file gives none
                    # sends 0: a length that cannot be used is no length -
                    # not a reason to drop the header, without which the
                    # viewer waits a minute and then fails.
                    dur = msg.get("duration")
                    try:
                        dur = float(dur)
                        if isinstance(msg.get("duration"), bool) or not math.isfinite(dur) or dur <= 0:
                            dur = None
                    except (TypeError, ValueError, OverflowError):
                        dur = None
                    with self._fp_lock:
                        if not self.verified:
                            self._fp_meta = dict(msg, chunks=chunks, duration=dur)
                            self._fp_chunks = {
                                k: v for k, v in self._fp_chunks.items()
                                if 0 <= k < chunks
                            }
                elif t == "fp_chunk":
                    idx = msg["i"]
                    if (isinstance(idx, bool) or not isinstance(idx, int)
                            or not (0 <= idx < MAX_FP_CHUNKS)):
                        raise ValueError("invalid fp_chunk index")
                    data = _unb64(msg["data"])
                    with self._fp_lock:
                        if not self.verified:
                            if self._fp_meta is None or idx < self._fp_meta["chunks"]:
                                self._fp_chunks[idx] = data
                elif t == "host_away":
                    self._say("The host's connection dropped - waiting for "
                              "them to come back...")
                elif t == "host_back":
                    self._say("The host is back. Following the session.")
                elif t == "ended":
                    self._say("The host ended the session.")
                    self.stop_flag.set()
                    self._wake.set()
                elif t == "_closed":
                    if self.stop_flag.is_set():
                        break
                    if self.link and msg.get("link") not in (None, id(self.link)):
                        continue
                    self._say("Relay connection lost - reconnecting...")
                    try:
                        self.link, _ = self._join(time.monotonic() + RECONNECT_FOR)
                        if self._left_while_connecting():
                            break
                        self._say("Reconnected. Following the session.")
                    except RuntimeError as e:
                        if not self.stop_flag.is_set():
                            self._say(f"Relay connection lost ({e}).")
                            self.stop_flag.set()
                            self._wake.set()
            except (KeyError, TypeError, ValueError):
                pass    # a malformed message is not worth the session

    def _follow_loop(self):
        was_playing = None
        paused_host = None    # the host position the paused film was put at
        trouble = None        # what stopped the player following, said once
        while not self.stop_flag.is_set():
            perf = time.perf_counter()
            t_view = self._host_time(perf) - self.effective_delay()
            host_pos, playing = self.timeline.at(t_view)
            if host_pos is not None:
                # Where the player's clock belongs. The film window shows a
                # frame a little after its clock gets there, and other syncs
                # run the clock that far ahead (controller.film_lead). Not
                # here: the host sends where its own player's clock is, and
                # its window is as late.
                target = host_pos + self.delta + self.offset
                try:
                    if playing:
                        settled = self.timeline.settled(t_view) - host_pos + target
                        if was_playing is not True or self._out_of_step(target, settled, perf):
                            # where the film belongs at `perf`; the player
                            # carries it forward from there
                            self.player.sync_seek(settled, perf, 0.0)
                        was_playing, paused_host = True, None
                    else:
                        # A host who jumps while paused moves the paused
                        # film too, not only once they play again. It is
                        # the host's position that is watched: this
                        # viewer's own nudges move `target`, and the
                        # player has made those already. pause_at starts
                        # a film that has never played first: libvlc
                        # ignores a seek until then, and a viewer who
                        # joined a paused host sat at 0:00.
                        if (was_playing is not False or paused_host is None
                                or abs(host_pos - paused_host) > DRIFT_TOLERANCE):
                            self.player.pause_at(target)
                            paused_host = host_pos
                        was_playing = False
                except Exception as e:
                    # Said once, and tried again on the next pass. Passed
                    # over in silence, a film that would not start left
                    # the viewer saying "Following the session" while it
                    # stood still for the rest of the party.
                    why = str(e) or type(e).__name__
                    if why != trouble:
                        trouble = why
                        self._say(f"Could not follow the host: {why}")
                        diagnostics.log(f"watch party: could not follow the host: {why}")
                else:
                    if trouble is not None:
                        trouble = None
                        self._say("Following the session again.")
                        diagnostics.log("watch party: following the host again")
            self._note_own_film(perf, host_pos if playing else None)
            # A host state arriving cuts the wait short: it may be due
            # sooner than anything the wait was worked out from. Cleared
            # after, which loses nothing - the next pass reads the timeline.
            self._wake.wait(self._follow_wait())
            self._wake.clear()

    def _out_of_step(self, target, settled, perf):
        """Whether to correct the playing film: it belongs at `target` at
        `perf`, or at `settled` if the host's film is on its way there.

        Not while the player is still making a correction that ends within
        TRIM_REACH of either. The next pass after it ends looks again."""
        going = self.player.heading(perf)
        if going is not None:
            return min(abs(going - target), abs(going - settled)) > TRIM_REACH
        cur = self.player.clock()
        if cur is None:         # stopped, or not measurable yet
            return True
        here = cur[0] + (perf - cur[1])
        return min(abs(here - target), abs(here - settled)) > DRIFT_TOLERANCE

    def _follow_wait(self):
        """Seconds to the next follow pass: when this viewer's delayed
        timeline reaches the host's next state, if that comes first. A
        pause or a jump is applied as it reaches the viewer, not up to a
        second late."""
        t_view = self._host_time(time.perf_counter()) - self.effective_delay()
        nxt = self.timeline.next_after(t_view)
        if nxt is None:
            return FOLLOW_INTERVAL
        return min(FOLLOW_INTERVAL, max(0.01, nxt - t_view))

    def _measure(self, samples, sr, t0, probe=None):
        """The delay a recording measures at, or None. probe: its words, if
        they have been worked out."""
        at, seconds = self._host_time(t0), len(samples) / sr
        own = self._own_film(t0, t0 + seconds)
        if own is False or not self._host_hears_film():
            return measure_delay(self.voice, samples, sr, at, probe=probe)
        if own is None or self._film_words is None:
            return None             # there is no telling its sound from the stream's
        return measure_delay(self.voice, samples, sr, at, own=own, probe=probe,
                             film=self._film_heard(at, own, seconds),
                             same=lambda d: self._same_scene(at, own, d, seconds))

    def _borne_out(self, mon, d, frame, n):
        """Whether the sound just before a probe of `n` frames from `frame`,
        which the monitor still holds, measures at the probe's new delay
        `d` too. A stream that stalled or skipped a while before the probe
        is then followed at once, not ten seconds later by the next."""
        try:
            samples, sr, t0, start = mon.capture_span(MEASURE_SECONDS, start=frame - n)
        except RuntimeError:            # silence, or a gap: the stall itself
            return False
        if start != frame - n:          # some of it is gone, the rest is the probe's own
            return False
        before = self._measure(samples, sr, t0)
        return (before is not None and abs(before - d) <= MEASURE_AGREE
                and self._take_delay(before))

    def _measure_loop(self):
        with self._mon_lock:
            if self.stop_flag.is_set():
                return
            self._monitor = mon = audio_capture.AudioMonitor(
                "loopback", self.speaker_name, keep=30)
        follow = None       # where the next probe starts, if not from now
        try:
            while not self.stop_flag.is_set():
                start, follow = follow, None
                began = time.perf_counter()
                pause = MEASURE_INTERVAL - MEASURE_SECONDS - VOICE_SETTLE
                try:
                    if start is None:
                        if self.stop_flag.is_set():
                            break
                        start = mon.mark()
                    if self.stop_flag.is_set():
                        break
                    samples, sr, t0, frame = mon.capture_span(
                        MEASURE_SECONDS, start=start)
                    # The host is still recording the voice this probe ends
                    # on. A stream five seconds behind or more does not hold
                    # that yet, and is measured now; one that finds nothing
                    # asks again once it has come.
                    probe = _probe_words(samples, sr)
                    d = self._measure(samples, sr, t0, probe)
                    if d is not None:
                        pause += VOICE_SETTLE
                    else:
                        if self.stop_flag.wait(VOICE_SETTLE):
                            break
                        d = self._measure(samples, sr, t0, probe)
                    if d is not None:
                        self._settled = self._take_delay(d) or (
                            self.delay is not None
                            and self._borne_out(mon, d, frame, len(samples)))
                    if not self._settled:
                        # In doubt - none measured yet, the last one stands
                        # alone, or the clocks have parted (_hear_clock): go
                        # straight on from where this probe ended. Settled,
                        # every MEASURE_INTERVAL is often enough.
                        follow = frame + len(samples)
                except (RuntimeError, matcher.MatchError):
                    # Silence, the stream muted; or a gap, the stream stalled,
                    # and where it is now is worth knowing at once. A device
                    # that will not open is not tried again so soon.
                    if time.perf_counter() - began >= MEASURE_SECONDS:
                        pause = 0.0
                except Exception:
                    pass
                if follow is None:
                    self.stop_flag.wait(max(0.0, pause))
        finally:
            mon.stop()
