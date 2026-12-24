"""Audio-based matching: find where captured stream audio occurs in a file.

The system-audio capture contains the film's soundtrack with the streamer's
commentary mixed on top. Log band-energy features plus normalized
cross-correlation still peak at the right offset as long as the film audio
is audible under the voice - correlation only needs a fraction of the
spectrum to line up.

When the commentary is loud, most of the capture is voice and the film
survives mainly in the gaps between words and sentences - where a
streamer's sidechain ducking has also let the film back up. Two views of
the capture look for those gaps, and the search adds up their evidence:

  1. voice-activity weighting: every capture frame is weighted by how
     quiet it is next to the capture's quieter frames, and the whole
     capture is compared with a weighted normalized correlation
     (_corr_scores) - one smooth curve that keeps slow structure;
  2. short sub-segments: the capture is cut into 128 ms pieces, each is
     correlated on its own (centered and normalized locally on both
     sides), and at every lag the best half of them are averaged
     (_segment_scores) - a sharp curve that picks up whatever gaps line
     up at that lag, however loud the rest of the capture is.

Each curve is standardized over the search window, the weighted one
counts VOICE_MIX times, and the sum, standardized again, is the score
curve: how many sigmas a lag stands above the search as a whole.

Before the features, the waveform itself: both sounds are flattened in
32 ms frames (_whiten) and cross-correlated to the sample. Where the
stream carries the very recording the file has, that finds it under
almost any voice, and proves it (locate); measure_offset and refine_match
read the offset from it to a few microseconds. Where it finds nothing -
another mix or release of the film, time-stretched or pitch-shifted sound -
the features decide alone.
"""

import collections
import math
import os
import subprocess
import threading
import time

import numpy as np
import imageio_ffmpeg

from matcher import MatchError, probe, soundtracks, _creationflags

SR = 16000            # analysis sample rate for file audio
WIN_S = 0.064         # STFT window
HOP_S = 0.016         # feature frame step -> 16 ms timing resolution
N_BANDS = 26
F_LO, F_HI = 80.0, 7200.0
CHUNK_S = 900.0       # decode long windows in chunks this big
OVERLAP_S = 20.0      # chunks overlap by at least this (see find_match_audio)

# Decoded chunks kept (see _file_sound): as many as a whole-film search of
# a LONG_FILM_S film cuts, so the weak-match retries over it reuse the first
# look's decode. The search visits its chunks in order, so a cache even one
# chunk short misses on every one of them. A 900 s chunk is 56,247 frames x
# 26 bands of float16, 2.9 MB, and its waveform as bytes, 14.6 MB: a 2 h
# film takes 160 MB, and 17 chunks, 300 MB at most, cover films up to 4 h 9 m.
LONG_FILM_S = 4 * 3600.0
CACHE_CHUNKS = 1 + math.ceil((LONG_FILM_S - CHUNK_S) / (CHUNK_S - OVERLAP_S))

# Voice-activity weights (see voice_weights).
VOICE_REF_PCT = 20.0  # the capture's quietest fifth sets the reference level
VOICE_POW = 2.0       # weight = (reference power / frame power) ** VOICE_POW
VOICE_LEAK_HOPS = 2   # a frame counts as at least VOICE_LEAK x as loud as
VOICE_LEAK = 0.3      # the loudest frame within this many hops of it
SILENT_DB = 70.0      # frames this far under the loudest one carry nothing
W_VAR_FLOOR = 1e-3    # guards the variance of a (digitally) silent stretch of file

# Sub-segments (see _segment_scores).
SEG_FRAMES = 8        # 128 ms pieces of the capture ...
SEG_STEP = 4          # ... starting every 64 ms

VOICE_MIX = 2.0       # weight of the voice-weighted curve in the sum

SHAPE_FLOOR = 0.3     # of a frame's mean magnitude (see _search_shape)
SHAPE_SILENT = 1e-5   # a frame whose mean magnitude is far under this is silence

RUNNER_EXCL = 32      # hops (0.5 s) around the best peak that are its own

# Gates used by callers to decide whether a peak is trustworthy, both in
# sigmas of the combined score curve:
#   z      how far the best peak stands above the search as a whole;
#   score  how far it stands above the best competing peak more than
#          0.5 s away (in this search or another chunk of it) - a clear
#          winner, not one of two look-alikes.
# Set on generated streams: 240 recordings (stereo, nearly mono and mono
# films; a voice 6-24 dB over the film, ducking, room noise, quiet scenes)
# searched for by the features alone. 71% of the 6 s looks, 87% of the 12 s
# and 92% of the 18 s ones were trusted, all of them right. Searched in
# another film, 1 of 650 was (2 at z 7 and score 1), at a line of speech
# much like its own; in a window of the same film without the moment, 12 of
# 119 (16), where the film's music comes back.
# A place the waveform proves passes these gates too (_proven).
Z_OK = 8.0
SCORE_OK = 1.5


# Which of a file's soundtracks is listened to: {path: 0, 1, ...}. Left to
# itself ffmpeg takes the one with the most channels, then the file's default,
# and on a copy with a dub first that is not what the stream plays: 28 of 50
# recordings matched there and one was trusted in the wrong place, against 49
# with the right track. A sync that finds nothing tries the others
# (controller._other_soundtrack) and keeps the one that matches, for all that
# is heard of the film from then on.
_track = {}


def soundtrack(path):
    """The soundtrack of `path` listened to, or None: ffmpeg's own pick."""
    return _track.get(path)


def listen_to(path, n):
    """Listen to soundtrack n (0, 1, ...) of `path`; None for ffmpeg's pick.
    What was decoded of another stays cached under its own name (_stamp)."""
    if n is None:
        _track.pop(path, None)
    else:
        _track[path] = int(n)


def _mapped(n):
    return () if n is None else ("-map", f"0:a:{n}")


def is_heard(path, n):
    """Whether soundtrack n is the one listened to now, so that it need not be
    searched again: ffmpeg does not say which it picks, but the same sound is
    the same samples. Two seconds are compared, where there is any."""
    now, middle = _track.get(path), probe(path)[0] / 2
    for t in (middle, middle / 2, middle * 1.5):
        x, y = (_decode(path, t, 2.0, SR, DTS_CORE_ONLY, k) for k in (now, n))
        if x.any() or y.any():
            return np.array_equal(x, y)
    return False


def _stamp(path):
    """What cached sound of a file holds good for: this version of the file,
    and the soundtrack listened to."""
    try:
        return os.path.getmtime(path), _track.get(path)
    except OSError:
        return None, _track.get(path)


def decode_audio(path, t0, dur, sr=SR, track=None):
    """Mono float32 PCM of [t0, t0+dur] on the player timeline, of soundtrack
    `track` - by itself ffmpeg's own pick, whatever is listened to: a watch
    party compares two copies of a film by that one, on both sides. What is
    listened to is soundtrack(path).

    The player timeline starts at 0 however the container is stamped: an
    .m2ts can begin at 600 s and an MP4 at a few seconds. ffmpeg's input
    -ss is already relative to the container start, so t0 goes in as-is -
    adding the start time here once shifted every match by exactly that
    much, and sent 600-s-start files looking past their own end.

    aresample pins the samples to their timestamps, so an audio track that
    starts late (or has a gap) is padded with silence rather than slid
    earlier - a slide would shift the match by the same amount.

    A DTS-HD track is decoded from its core alone (see DTS_CORE_ONLY). A
    DTS stream with no core - DTS Express - gives nothing that way, so an
    empty result is decoded again in full.
    """
    x = _decode(path, t0, dur, sr, DTS_CORE_ONLY, track)
    if x.size < sr:
        x = _decode(path, t0, dur, sr, (), track)
    if x.size < sr:
        raise MatchError("Could not decode audio from the file in that range.")
    return x


# A DTS-HD soundtrack - most Blu-ray remuxes have one - is a lossy DTS
# core with a lossless (MA) or high-resolution (HRA) extension on top.
# The matcher hears a 16 kHz mono mix, which the core gives just as well,
# and skipping the extension decodes several times faster. The option
# belongs to ffmpeg's DTS decoder; every other decoder leaves it unused.
DTS_CORE_ONLY = ("-core_only", "1")
DECODE_TIMEOUT = 180.0


def _decode(path, t0, dur, sr, decoder_opts, track=None):
    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-nostats",
           *decoder_opts, "-ss", f"{max(t0, 0.0):.6f}", "-i", path,
           *_mapped(track), "-t", f"{dur:.6f}", "-vn", "-sn", "-ac", "1", "-ar", str(sr),
           "-af", "aresample=async=1:first_pts=0", "-f", "f32le", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=DECODE_TIMEOUT,
                             creationflags=_creationflags())
    except subprocess.TimeoutExpired:
        raise MatchError("ffmpeg timed out decoding audio from the file.")
    raw = out.stdout
    return np.frombuffer(raw[:len(raw) // 4 * 4], dtype=np.float32)


# The film's centre channel, for Pause with the stream (film_presence). A
# 5.1 or 7.1 track keeps the dialogue in its centre (FC) and the music and
# effects mostly in the others - and those are what differs between two
# releases of a film. On the 2026-11-12 VOD replay (Following, a Blu-ray's
# 5.1 track against the stream's own copy) the dialogue lined up but the
# music sat up to 10 s elsewhere, cue by cue, so looks at the mix did not
# hear the film (ncc under 0.30) on nearly a third of them while it played
# on. The centre carries the part both share.
#
# One ffmpeg run gives both: the mix through the conversion -ac 1 asks for
# (aformat to mono takes swresample's default downmix, the one -ac 1 uses:
# sample for sample the same as decode_audio), and the centre through pan.
# Each branch resamples on its own: one aresample ahead of asplit is
# negotiated down to mono for both, and the "centre" comes out as the mix.
# -af rather than -filter_complex, so ffmpeg picks the audio track it picks
# for decode_audio.
_MIX_AND_CENTRE = (
    "asplit[m][c];"
    "[m]aresample=async=1:first_pts=0,"
    "aformat=sample_fmts=flt:sample_rates={sr}:channel_layouts=mono[m1];"
    "[c]pan=mono|c0=FC,aresample=async=1:first_pts=0,"
    "aformat=sample_fmts=flt:sample_rates={sr}:channel_layouts=mono[c1];"
    "[m1][c1]join=inputs=2:channel_layout=stereo")
CENTRE_SILENT = 1e-4   # a centre whose samples never pass this is no centre at all (an
                       # empty channel of a lossy track decodes to dither around 2e-5)


def decode_presence(path, t0, dur, sr=SR):
    """(mix, centre): float32 PCM of [t0, t0+dur] on the player timeline -
    the mono mix exactly as decode_audio gives it, and the track's centre
    channel on its own, or None where the track has no centre of its own:
    stereo or quad (pan's FC is digital silence there), mono (ffmpeg's mono
    is its centre, the mix itself), or a stretch whose centre is silent.
    The DTS core-only first try and its fallback are decode_audio's; a
    track the two-way decode can't give at all is decoded as before, the
    mix alone (MatchError only if that fails too)."""
    x = _decode_both(path, t0, dur, sr, DTS_CORE_ONLY)
    if len(x) < sr:
        x = _decode_both(path, t0, dur, sr, ())
    if len(x) < sr:
        return decode_audio(path, t0, dur, sr, track=soundtrack(path)), None
    mix, centre = np.ascontiguousarray(x[:, 0]), np.ascontiguousarray(x[:, 1])
    if (float(np.abs(centre).max(initial=0.0)) <= CENTRE_SILENT
            or np.array_equal(centre, mix)):
        centre = None
    return mix, centre


def _decode_both(path, t0, dur, sr, decoder_opts):
    """(frames, 2) float32: the mix, then the centre."""
    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-nostats",
           *decoder_opts, "-ss", f"{max(t0, 0.0):.6f}", "-i", path,
           *_mapped(_track.get(path)), "-t", f"{dur:.6f}", "-vn", "-sn", "-af", _MIX_AND_CENTRE.format(sr=sr),
           "-f", "f32le", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=DECODE_TIMEOUT,
                             creationflags=_creationflags())
    except subprocess.TimeoutExpired:
        raise MatchError("ffmpeg timed out decoding audio from the file.")
    raw = out.stdout
    x = np.frombuffer(raw[:len(raw) // 4 * 4], dtype=np.float32)
    return x[:x.size // 2 * 2].reshape(-1, 2)


def _band_mags(x, sr):
    """(T, N_BANDS) mean STFT magnitude per band, one row per HOP_S."""
    win = int(round(WIN_S * sr))
    hop = int(round(HOP_S * sr))
    nfft = 1 << (win - 1).bit_length()
    if x.size < win + hop:
        raise MatchError("Audio clip too short to analyze.")
    frames = np.lib.stride_tricks.sliding_window_view(x, win)[::hop]
    w = np.hanning(win).astype(np.float32)
    edges = np.geomspace(F_LO, F_HI, N_BANDS + 1)
    freqs = np.fft.rfftfreq(nfft, 1.0 / sr)
    idx = np.searchsorted(freqs, edges)

    out = []
    for i0 in range(0, len(frames), 4096):  # chunked to bound FFT memory
        mag = np.abs(np.fft.rfft(frames[i0:i0 + 4096] * w, n=nfft, axis=1))
        out.append(np.stack(
            [mag[:, idx[b]:max(idx[b + 1], idx[b] + 1)].mean(axis=1)
             for b in range(N_BANDS)], axis=1).astype(np.float32))
    return np.concatenate(out, axis=0)


def _shape(bm):
    """Log band energies with each frame's own mean across bands removed.

    What is left is the spectrum's shape, not its loudness. A streamer's
    sidechain ducking and bus compression move the whole film up and down
    together many times a second - on the real-audio benchmark
    (bench_audio.py) this took correct, trusted matches from 42% to 61-65%
    of trials with no false accepts, and flattened the broad hills in the
    score curve that made correct peaks look weak.
    """
    X = np.log1p(bm)
    X -= X.mean(axis=1, keepdims=True)
    return X


def _search_shape(bm):
    """_shape for a search across the film, the same at any level.

    log1p of a raw magnitude is a logarithm only where the sound is loud:
    in a quiet scene, or a recording at low volume, it is a straight line,
    so the same moment looked different in the file and in the recording.
    Here each frame is taken against its own mean first, and SHAPE_FLOOR
    of that mean is where the logarithm stops telling levels apart.
    On 120 generated streams (a voice 6-24 dB over the film, half of them
    in its quiet scenes) 74% of 6 s looks passed z 7 and score 1 in the
    right place, against 62% with _shape, and in scenes 20-40 dB down in
    a loud film 98%, against 88%. Raising both sides to a common median
    level instead (log1p(30 * m / median)) gave 70% and 98%.
    The looks (film_presence) keep _shape: their limits were set on it.
    """
    X = np.log(bm / (bm.mean(axis=1, keepdims=True) + SHAPE_SILENT) + SHAPE_FLOOR)
    X -= X.mean(axis=1, keepdims=True)
    return X


def features(x, sr):
    """(T, N_BANDS) z-scored log band energies, one row per HOP_S seconds."""
    X = _search_shape(_band_mags(x, sr))
    X -= X.mean(axis=0, keepdims=True)          # level-invariant
    X /= (X.std(axis=0, keepdims=True) + 1e-6)
    return X


def _mono(x):
    """A recording as one channel: the mean of a stereo one's two."""
    x = np.asarray(x, dtype=np.float32)
    return x.mean(axis=1) if x.ndim == 2 else x


def resample(x, sr_in, sr_out=SR):
    """Band-limited resample by FFT truncation - exact for a few seconds
    of audio, and numpy-only."""
    x = np.asarray(x, dtype=np.float32)
    if sr_in == sr_out or x.size == 0:
        return x
    n_out = int(round(x.size * sr_out / sr_in))
    spec = np.fft.rfft(x.astype(np.float64))
    keep = n_out // 2 + 1
    if keep <= spec.size:
        spec = spec[:keep]
    else:
        spec = np.concatenate([spec, np.zeros(keep - spec.size, spec.dtype)])
    return (np.fft.irfft(spec, n_out) * (n_out / x.size)).astype(np.float32)


# ----------------------------------------- the waveform itself, to the sample
#
# The features below find a recording in the film by the shape of its sound
# in 16 ms steps. Where the stream carries the very recording the file has,
# the waveform says far more. On a hard set of generated streams (voice 6 to 24 dB
# over the film, ducking, room noise, other EQ and width, 64 to 128 kb/s
# codecs) the best 2 s of a 6 s recording stood 11 sigmas or more over a
# 240 s window in 98% of 80 captures (median 52); recordings without the
# film never passed 6.2 in 16.

# >>> the whitened matched filter: the same block wherever it is used; change all or none
WHITE_N = 512                   # 32 ms frames, half overlapped
WHITE_BAND = (60.0, 7500.0)     # Hz
WHITE_FLOOR = 1e-3              # of the sound's rms bin: digital silence stays silent


def _whiten(x):
    """x (float32, 16 kHz) with a flat spectrum in every 32 ms frame; same length."""
    x = np.asarray(x, np.float32)
    n, h = WHITE_N, WHITE_N // 2
    w = np.sin(np.pi * (np.arange(n, dtype=np.float32) + 0.5) / n).astype(np.float32)
    f = np.fft.rfftfreq(n, 1.0 / SR)
    band = ((f >= WHITE_BAND[0]) & (f <= WHITE_BAND[1])).astype(np.float32)
    k = -(-x.size // h) + 1
    p = np.zeros((k + 1) * h, np.float32)
    p[h:h + x.size] = x
    y = np.zeros_like(p)
    fr = np.lib.stride_tricks.sliding_window_view(p, n)[::h]
    for i in range(0, k, 2048):                  # bounded memory on a long stretch
        F = np.fft.rfft(fr[i:i + 2048] * w, axis=1)
        a = np.abs(F)
        F *= band / (a + WHITE_FLOOR * float(np.sqrt(np.mean(a * a))) + 1e-12)
        z = np.fft.irfft(F, n, axis=1).astype(np.float32) * w
        m = len(z)
        y[i * h:(i + m) * h] += z[:, :h].reshape(-1)
        y[(i + 1) * h:(i + 1 + m) * h] += z[:, h:].reshape(-1)
    return y[h:h + x.size]


def _matched(c, ref):
    """Whitened recording c at every place in the whitened film ref: correlation in
    sigmas of what an unrelated sound gives (sqrt(2 B T) for a band B over T s)."""
    L, T = c.size, ref.size - c.size + 1
    N = 1 << int(np.ceil(np.log2(ref.size)))
    if N < ref.size:
        N *= 2
    r = np.fft.irfft(np.fft.rfft(ref, N) * np.conj(np.fft.rfft(c, N)), N)[:T]
    e = np.concatenate([[0.0], np.cumsum(ref.astype(np.float64) ** 2)])
    e = e[L:] - e[:-L]
    # (the mean too: most of the film's stretch can be digital silence)
    e = np.maximum(e, 0.25 * max(float(np.median(e)), float(np.mean(e))))
    b = 2.0 * (WHITE_BAND[1] - WHITE_BAND[0]) / SR
    z = r / np.sqrt(float(np.dot(c, c)) * e + 1e-12) * np.sqrt(L * b)
    # A sound with few live frequencies (a held note, a codec's empty side signal) has
    # less to average over than B T says: its own background shows by how much
    return (z / max(1.0, 1.4826 * float(np.median(np.abs(z))))).astype(np.float32)


def _peak(z, k=None):
    """(lag in samples to a fraction of one, height) of z's best peak (near k). A place
    half way between two samples shows only 2/3 of its height at either: the curve is
    band-limited, so it is read between the samples by a windowed sinc."""
    k = int(np.argmax(z)) if k is None else int(k)
    if k < 8 or k > z.size - 9:
        return float(k), float(z[k])
    at = np.arange(-8, 9)
    d = np.linspace(-1.0, 1.0, 41)
    s = np.sinc(d[:, None] - at) * np.cos(np.pi * np.clip((d[:, None] - at) / 18.0, -.5, .5)) ** 2
    v = s @ z[k - 8:k + 9]
    j = int(np.argmax(v))
    e = 0.0
    if 0 < j < 40:
        a, b, c = v[j - 1], v[j], v[j + 1]
        q = a - 2 * b + c
        e = 0.5 * (a - c) / q if abs(q) > 1e-12 else 0.0
    return k + d[j] + e * 0.05, float(v[j])
# <<< the whitened matched filter


def _whole(x):
    """A recording (16 kHz) whitened, for _matched. A cut into a sound is a
    click, and whitened a loud one: the cuts at its two ends once lined up
    with a film's sound setting in out of digital silence, at up to 14
    sigmas with nothing shared (5 without them). So the 16 ms (to 32) beside
    each cut are left out, at the ends and where a stall left silence."""
    h = WHITE_N // 2
    k = -(-x.size // h)
    loud = np.abs(np.pad(x, (0, k * h - x.size))).reshape(k, h).max(axis=1, initial=0.0)
    sound = np.zeros(k + 2, bool)
    sound[1:-1] = loud > 1e-5 * float(loud.max(initial=0.0))
    keep = np.repeat(sound[1:-1] & sound[:-2] & sound[2:], h)[:x.size]
    w = _whiten(x) * keep
    w[-h:] = 0.0
    return w


def _packed(w):
    """(w as int16 at its own full scale, what one step is worth)."""
    step = max(float(np.abs(w).max(initial=0.0)), 1e-9) / 32767.0
    return np.rint(w / step).astype(np.int16), step


PIECE = 4096            # samples (0.256 s) of recording judged at a time: short enough to
                        # place a slip and to stand 0.1% of speed difference, long enough
                        # for clear film to reach 6 sigmas on its own
# A piece's evidence for a lag, in nats: the likelihood of its z against
# chance, for film sound of any strength between these two (in sigmas of one
# piece). Below the first a piece says next to nothing for or against; above
# the second it grows only linearly, so no single piece decides.
PIECE_LO, PIECE_HI = 1.5, 6.0
PIECE_CHANCE = 1.0      # nats: what choosing the best strength is worth by chance
STEP_COST = 13.5        # nats against a step from one lag to another: one step a minute,
                        # to any of 4000 places
SKEW_FINE = 1.0         # nats for one sample more or less per piece (under 250 ppm: two
SKEW_FAR = 4.0          # sound cards' clocks), and up to SKEW_MAX (24 against 23.976 fps)
SKEW_MAX = 1.1e-3

WHITE_POWER = 2.5e-3    # of any whitened sound without silence in it (to 3.3e-3); and a
WHITE_LIVE = 3e-4       # stretch under this is mostly silence


def _full(own, L):
    """The energy of L whitened samples, as what they must be weighed by: if
    part of them is silence, chance has the less to average over, and stands
    as high as if the rest were sound too."""
    return np.maximum(own, L * WHITE_POWER)


def _matched_rows(c, ref, ground=slice(None)):
    """_matched for many pairs at once, row by row (and see _full); the
    background a peak is measured against is that of the lags `ground`."""
    L, T = c.shape[1], ref.shape[1] - c.shape[1] + 1
    n = ref.shape[1]
    r = np.fft.irfft(np.fft.rfft(ref, n, axis=1) * np.conj(np.fft.rfft(c, n, axis=1)),
                     n, axis=1)[:, :T]
    e = np.zeros((len(ref), n + 1))
    np.cumsum(ref.astype(np.float64) ** 2, axis=1, out=e[:, 1:])
    e = e[:, L:] - e[:, :-L]
    e = np.maximum(e, 0.25 * np.maximum(np.median(e, axis=1, keepdims=True),
                                        e.mean(axis=1, keepdims=True)))
    b = 2.0 * (WHITE_BAND[1] - WHITE_BAND[0]) / SR
    own = _full((c.astype(np.float64) ** 2).sum(axis=1, keepdims=True), L)
    z = r * (math.sqrt(L * b) / np.sqrt(own * e + 1e-12)).astype(np.float32)
    return z / np.maximum(1.0, 1.4826 * np.median(np.abs(z[:, ground]), axis=1, keepdims=True))


class _Sound:
    """A whitened recording (_whole) in pieces of PIECE samples that end
    where it ends (silence makes up the first), and which of them have sound."""

    __slots__ = ("rows", "live", "pad")

    def __init__(self, white):
        self.pad = -white.size % PIECE
        self.rows = np.concatenate([np.zeros(self.pad, np.float32), white]).reshape(-1, PIECE)
        self.live = _live(self.rows)

    def after(self, k):
        """The pieces from k on alone."""
        part = object.__new__(_Sound)
        part.rows, part.live, part.pad = self.rows[k:], self.live[k:], 0 if k else self.pad
        return part


def _live(rows):
    return (rows.astype(np.float64) ** 2).mean(axis=1) > WHITE_LIVE


def _rows_z(rec, film, reach):
    """Every piece of the recording against the film at every lag within
    +/-reach samples, in sigmas. `film` starts `reach` before the first."""
    ref = np.lib.stride_tricks.sliding_window_view(film, PIECE + 2 * reach)[::PIECE]
    return _matched_rows(rec.rows, ref[:len(rec.rows)])


def _nats(z):
    """A piece's evidence for each lag (see PIECE_LO)."""
    a = np.clip(z, PIECE_LO, PIECE_HI)
    return a * z - 0.5 * a * a - PIECE_CHANCE


def _slide_max(v, r):
    """The highest of v within r places either side, everywhere."""
    p = np.pad(v, r, constant_values=-np.inf)
    w, k = 2 * r + 1, 1
    while 2 * k <= w:
        p[:p.size - k] = np.maximum(p[:p.size - k], p[k:])
        k *= 2
    return np.maximum(p[:v.size], p[w - k:w - k + v.size])


_FAR = int(math.ceil(PIECE * SKEW_MAX))     # samples a lag may slide in one piece


def _follow(z):
    """The likeliest course of the lag through the pieces: row k is the
    evidence for each lag at piece k, by the best course that leads there -
    the same lag, one sliding slowly (another clock, another frame rate), or
    a step to anywhere (a stall, a browser's catch-up)."""
    V = _nats(z)
    for k in range(1, len(V)):
        v = V[k - 1]
        V[k] += np.maximum(np.maximum(v, _slide_max(v, 1) - SKEW_FINE),
                           np.maximum(_slide_max(v, _FAR) - SKEW_FAR, v.max() - STEP_COST))
    return V


def _course(V, k, lag):
    """The lags at pieces 0..k of the best course that ends at `lag`."""
    lags = [lag]
    for j in range(k - 1, -1, -1):
        v = V[j]
        lo = max(0, lag - _FAR)
        near = v[lo:lag + _FAR + 1] - SKEW_FAR
        i = lag - lo
        near[max(0, i - 1):i + 2] += SKEW_FAR - SKEW_FINE
        near[i] += SKEW_FINE
        g, i = int(np.argmax(v)), int(np.argmax(near))
        lag = g if v[g] - STEP_COST > near[i] else lo + i
        lags.append(lag)
    return np.array(lags[::-1])


REFINE_SEARCH = 0.25   # s either side of the matcher's answer searched
REFINE_MIN = 2.0       # s of recording it takes


def refine_match(samples, sr, path, t, search=REFINE_SEARCH):
    """The film time of samples[0] to a fraction of a millisecond, near t.

    find_match_audio's features work in 16 ms steps, and an answer of
    theirs can be 10 ms out - half a film frame, too coarse to line a
    picture up by. measure_offset sets it right from the waveform.

    What counts is where the stream is now, so the answer is for the END of
    the recording: samples[0]'s film time had the whole of it lain on the
    line its last seconds lie on. If the stream stalled or skipped while it
    was being recorded, the answer is on the later side of that, and may be
    further than `search` from t. None where the sound is not clear enough
    to say, and the caller keeps t; None too where the recording's end is
    nowhere near the rest of it, and t is then out of date."""
    if len(samples) < REFINE_MIN * sr:
        return None
    found = measure_offset(path, samples, sr, t, search)
    return None if found is None else t + found.shift


def voice_weights(bm):
    """Per-frame weights (0..1) for a capture's band magnitudes (T, B).

    Commentary is loud and intermittent: while the streamer talks the
    frame is mostly voice (and sidechain ducking pushes the film further
    down), in the gaps between words and sentences the film is back on its
    own. So a frame's weight is the capture's quiet reference level - the
    VOICE_REF_PCT-th percentile of frame power - over the frame's own
    power, raised to VOICE_POW and capped at 1: the quietest frames count
    fully, a frame 10 dB louder than them counts 1%. A quiet frame right
    next to a loud one is judged by VOICE_LEAK of its neighbour's power
    too: the analysis windows overlap, and the codec smears a word's edges
    into the gap. Without commentary the weights just lean toward the
    quieter frames of the film, which match about as well. Frames
    SILENT_DB under the loudest one (dropouts, digital silence) carry no
    film and get weight 0.
    """
    P = (bm.astype(np.float64) ** 2).sum(axis=1)
    top = float(P.max()) if P.size else 0.0
    if top <= 0.0:
        return np.ones(len(P))
    live = P > top * 10.0 ** (-SILENT_DB / 10.0)
    if live.sum() < 8:
        return np.ones(len(P))
    k = VOICE_LEAK_HOPS
    near = np.lib.stride_tricks.sliding_window_view(
        np.pad(P, k, mode="edge"), 2 * k + 1).max(axis=1)
    P = np.maximum(P, VOICE_LEAK * near)
    ref = np.percentile(P[live], VOICE_REF_PCT)
    w = np.minimum(1.0, (ref / np.maximum(P, 1e-30)) ** VOICE_POW)
    w[~live] = 0.0
    return w


class CaptureFeatures:
    """prep_capture's result, each part made when first asked for: a look
    (film_presence) and a search want different ones.

    weights   (L,) per frame (voice_weights);
    feats     (L, N_BANDS) for a look: _shape's features, z-scored per band
              under the weights;
    search()  the same for a search: _search_shape's;
    sound     the recording they were made from, mono at SR (None from a
              caller without it);
    wave()    that sound whitened (_whole), or None."""

    __slots__ = ("weights", "sound", "_bands", "_feats", "_search", "_wave")

    def __init__(self, bands, weights, sound=None):
        self.weights = weights
        self.sound = sound
        self._bands = bands
        self._feats = self._search = self._wave = None

    @property
    def feats(self):
        if self._feats is None:
            self._feats = _weighted_z(_shape(self._bands), self.weights)
        return self._feats

    def search(self):
        if self._search is None:
            self._search = _weighted_z(_search_shape(self._bands), self.weights)
        return self._search

    def wave(self):
        if self._wave is None and self.sound is not None:
            self._wave = _whole(self.sound)
        return self._wave

    @property
    def shape(self):
        return self._bands.shape

    def __len__(self):
        return len(self._bands)


def _weighted_z(X, w):
    """Features X (L, B) z-scored per band under the frame weights w."""
    X = X.astype(np.float64)
    sw = float(w.sum())
    X -= (w[:, None] * X).sum(axis=0) / sw
    X /= np.sqrt((w[:, None] * X * X).sum(axis=0) / sw) + 1e-6
    return X


def prep_capture(samples, sr):
    """A loopback recording (any sample rate, mono or stereo) made ready to be
    looked for: its CaptureFeatures.

    Resampled to the rate the file is decoded at first, so both sides go
    through identical FFT sizes and band edges: at 48 kHz the lowest bands
    covered different bins than at 16 kHz, a small mismatch in exactly the
    bands a film's score lives in.
    """
    sound = resample(_mono(samples), sr, SR)
    bm = _band_mags(sound, SR)
    return CaptureFeatures(bm, voice_weights(bm), sound)


class _FileSound:
    """A stretch of the film's sound as a search needs it: its features
    (features(), in half precision: z-scores need no more) and its waveform,
    whitened, at a byte a sample. Each is made when first asked for.

    The decoded samples wait here in full only while they are the search's
    one stretch: most syncs are settled by the waveform and never want the
    features. In a longer search (`many`) the features are made at once and
    the samples kept as bytes too (_squeezed): there the features go first,
    and the waveform is asked about a few places, not whitened throughout."""

    __slots__ = ("size", "_pcm", "_bytes", "_feats", "_white", "_lock")

    def __init__(self, pcm, many=False):
        self.size = pcm.size
        self._pcm, self._bytes, self._feats, self._white = pcm, None, None, None
        self._lock = threading.Lock()
        if many:
            self._bytes = _squeezed(pcm)
            self.feats()
            self._pcm = None

    def feats(self):
        with self._lock:
            if self._feats is None:
                self._feats = features(self._pcm, SR).astype(np.float16)
                if self._white is not None:
                    self._pcm = None
            return self._feats

    def white(self):
        """All of it whitened, one step being 1 / WHITE_BYTE."""
        with self._lock:
            if self._white is None:
                pcm = self._pcm if self._pcm is not None else _loosened(self._bytes, 0, self.size)
                self._white = np.clip(np.rint(_whiten(pcm) * WHITE_BYTE), -127, 127).astype(np.int8)
                self._bytes = None
                if self._feats is not None:
                    self._pcm = None
            return self._white

    def cut(self, lo, n):
        """n samples of it whitened from sample lo on, zeros past its ends."""
        if self._white is not None or self._bytes is None:
            return _cut(self.white(), lo, n).astype(np.float32) / WHITE_BYTE
        a, b = max(0, lo - WHITE_N), min(self.size, lo + n + WHITE_N)
        if b <= a:
            return np.zeros(n, np.float32)
        return _cut(_whiten(_loosened(self._bytes, a, b)), lo - a, n)


SQUEEZE = 256           # samples kept at a scale of their own


def _squeezed(x):
    """x at a byte a sample: the steps from each sample to the next, which
    evens out a spectrum that falls off with frequency, every SQUEEZE of
    them at their own full scale. What that costs lies some 40 dB under the
    sound around it: on 40 hard streams a whitened peak kept 98% of its
    height or more (93% on a film of bare tones)."""
    step = np.zeros(-(-x.size // SQUEEZE) * SQUEEZE, np.float32)
    step[:x.size] = np.diff(x, prepend=np.float32(0.0))
    step = step.reshape(-1, SQUEEZE)
    scale = np.maximum(np.abs(step).max(axis=1, keepdims=True), 1e-12) / 127.0
    return np.rint(step / scale).astype(np.int8), scale


def _loosened(squeezed, a, b):
    """Samples a to b of what _squeezed kept (but for a constant)."""
    step, scale = squeezed
    i, j = a // SQUEEZE, -(-b // SQUEEZE)
    x = np.cumsum((step[i:j] * scale[i:j]).reshape(-1), dtype=np.float64)
    return x[a - i * SQUEEZE:b - i * SQUEEZE].astype(np.float32)


_cache = collections.OrderedDict()
_cache_lock = threading.Lock()


def _file_sound(path, seg0, seg1, centre=False, progress=None, many=False):
    """The _FileSound of the file over [seg0, seg1], cached: of its mix, or
    with `centre` of its centre channel alone (decode_presence) - the mix
    all the same where the track has no centre of its own or the centre is
    silent throughout.

    A weak match is retried with a longer recording over the same window,
    and decoding is most of a search's cost - a whole film takes tens of
    seconds - so the second and third look reuse the first one's decode.
    """
    key = (path, _stamp(path), round(seg0, 3), round(seg1, 3)) + (("centre",) if centre else ())
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    if progress is not None:
        progress(f"Listening through {int(seg0) // 60}:{int(seg0) % 60:02d}"
                 f" - {int(seg1) // 60}:{int(seg1) % 60:02d}...")
    if centre:
        mix, cen = decode_presence(path, seg0, seg1 - seg0)
        sound = _FileSound(mix if cen is None else cen, many)
    else:
        sound = _FileSound(decode_audio(path, seg0, seg1 - seg0, track=soundtrack(path)), many)
    with _cache_lock:
        _cache[key] = sound
        while len(_cache) > CACHE_CHUNKS:
            _cache.popitem(last=False)
    return sound


def _corr_scores(W, C, w=None):
    """Weighted normalized correlation of capture C (L,B) at every lag
    inside W (T,B), with per-frame capture weights w (L,) (default: all 1).

    score(i) = sum_t w_t <C_t, W_i+t - m_i> /
               sqrt(sum_t w_t |W_i+t - m_i|^2 * sum_t w_t |C_t|^2)
    where m_i is the w-weighted per-band mean of the candidate stretch.
    Each candidate stretch is centered on its own mean before it is
    compared: W is z-scored over the whole search window, so a quiet scene
    sits far below that window's mean, and left uncentered that offset
    inflates the denominator and crushes the score of the right answer.
    C is already w-centered, so the numerator needs no change: a constant
    offset in W correlates with it to exactly zero. With all weights 1
    this is the plain local-centered NCC.
    """
    T, B = W.shape
    L = C.shape[0]
    if T < L + 4:
        raise MatchError("Search window is shorter than the recording.")
    w = np.ones(L) if w is None else np.asarray(w, dtype=np.float64)
    sw = float(w.sum())
    W = W.astype(np.float64)
    n = 1 << int(np.ceil(np.log2(T + L)))
    FW = np.fft.rfft(W, n, axis=0)                               # (n/2+1, B)
    FC = np.fft.rfft((C * w[:, None])[::-1], n, axis=0)
    num = np.fft.irfft((FW * FC).sum(axis=1), n)[L - 1:T]
    Fw = np.fft.rfft(w[::-1], n)
    s1 = np.fft.irfft(FW * Fw[:, None], n, axis=0)[L - 1:T]      # sum_t w W
    del FW
    s2 = np.fft.irfft(np.fft.rfft((W * W).sum(axis=1), n) * Fw, n)[L - 1:T]
    var = s2 - (s1 * s1).sum(axis=1) / sw
    var = np.maximum(var, W_VAR_FLOOR * sw * B)
    denom = np.sqrt(var * float((w[:, None] * C * C).sum())) + 1e-9
    return num / denom


def _segment_scores(W, C):
    """Robust sub-segment score over every lag of capture C (L,B) in W (T,B).

    Each SEG_FRAMES piece of C (every SEG_STEP frames) is centered per band
    and correlated against every same-length stretch of W, which is
    centered and normalized on its own - one matmul against W's sliding
    windows. The per-piece curves are aligned by the capture's start lag
    and standardized over the search; at every lag the best half of them
    are averaged. A piece the voice swamped is noise at the true lag and
    falls into the discarded half there instead of pulling the average
    down. Variances are floored a hair above zero so digital silence reads
    as no match instead of 0/0.
    """
    T, B = W.shape
    L = C.shape[0]
    S = min(SEG_FRAMES, L)
    if T < L + 4:
        raise MatchError("Search window is shorter than the recording.")
    starts = np.arange(0, L - S + 1, SEG_STEP)
    K = len(starts)
    segs = np.stack([C[s:s + S].T for s in starts]).astype(np.float64)
    segs -= segs.mean(axis=2, keepdims=True)                     # (K, B, S)
    norms = np.sqrt((segs * segs).sum(axis=(1, 2)))
    norms = np.maximum(norms, 1e-3 * np.median(norms) + 1e-6)
    tmpl = (segs / norms[:, None, None]).reshape(K, B * S).astype(np.float32)
    Wf = np.ascontiguousarray(W, dtype=np.float32)
    V = np.lib.stride_tricks.sliding_window_view(Wf, S, axis=0)  # (P, B, S)
    P = T - S + 1
    num = np.empty((K, P), dtype=np.float32)
    for i0 in range(0, P, 16384):                                # bound memory
        blk = V[i0:i0 + 16384].reshape(-1, B * S)
        num[:, i0:i0 + blk.shape[0]] = tmpl @ blk.T
    W64 = W.astype(np.float64)
    zero = np.zeros((1, B))
    s1 = np.concatenate([zero, np.cumsum(W64, axis=0)])
    s2 = np.concatenate([zero, np.cumsum(W64 * W64, axis=0)])
    ws = s1[S:] - s1[:-S]
    wvar = np.maximum(((s2[S:] - s2[:-S]) - ws * ws / S).sum(axis=1), 0.0)
    wvar = np.maximum(wvar, 1e-3 * np.median(wvar) + 1e-6 * S * B)
    num *= (1.0 / np.sqrt(wvar)).astype(np.float32)
    Tl = T - L + 1
    for k, s in enumerate(starts):       # align by the capture's start lag,
        num[k, :Tl] = num[k, s:s + Tl]   # in place to spare a second copy
    R = num[:, :Tl]                                              # (K, Tl)
    R -= R.mean(axis=1, keepdims=True)
    R /= R.std(axis=1, keepdims=True) + 1e-9
    m = (K + 1) // 2
    if m < K:
        R.partition(K - m, axis=0)
    return R[K - m:].mean(axis=0, dtype=np.float64)


def _std(x):
    return (x - x.mean()) / (x.std() + 1e-9)


def _score_curve(W, C, w):
    """Combined score curve (in sigmas over the search) at every lag."""
    return _std(_std(_segment_scores(W, C))
                + VOICE_MIX * _std(_corr_scores(W, C, w)))


# ------------------------------------------------------------- presence
#
# "Pause with the stream" asks, several times a second, one narrow
# question: is the film's own sound in the stream right now, where the
# film says the stream should be? The stream's last fraction of a second
# is compared with the film at that one place (PRESENCE_SEARCH either
# side, for drift), not searched for across the film, so each look costs
# a few milliseconds. The film's sound comes from blocks decoded once
# (PRESENCE_BLOCK_S long, one starting every PRESENCE_STEP_S, so any
# stretch shorter than the step fits one) - a look never waits on ffmpeg
# unless playback has moved into a block not decoded yet.
#
# What the film's track says decides: where it is quiet there is nothing
# to listen for ("quiet"); where it has sound, the stream either carries
# it ("heard", with how early or late) or does not ("missing") - whatever
# the streamer is saying over it.
#
# A film with a centre channel of its own can be heard two ways at once:
# its mix, and its centre alone (decode_presence), whichever the stream
# matches better answering. The centre is the dialogue, the part any
# release of the film shares; the mix covers what the centre leaves out -
# music, effects, scenes nobody speaks in. On a stream whose copy of the
# film has its music elsewhere (the 2026-11-12 replay) the centre hears the
# film where the mix misses it; where the stream's copy matches the file
# (the 2026-11-08 film class) the mix hears what the centre alone would
# miss: judged by the centre alone, that night paused 7 times as often by
# mistake. Whether the film's track is quiet here is the mix's to say, and
# whether to listen to the centre at all the caller's (controller's
# WATCH_CENTRE_LOOKS: only once the stream's copy proves to sound
# different; mix_only gives a look as the mix alone answers it).

PRESENCE_BLOCK_S = 60.0
PRESENCE_STEP_S = 30.0
PRESENCE_BLOCKS = 4        # blocks kept: the one playing, the next, two spare
PRESENCE_SEARCH = 0.4      # s either side of where the stream should be
PRESENCE_LIVE_DB = 70.0    # a block's frames this far under its loudest are silence
PRESENCE_QUIET_DB = 30.0   # film frames this far under its typical level carry nothing to hear
PRESENCE_LOUD_FRAC = 0.5   # ...and a window needs this share of frames above that to be checked
PRESENCE_HEARD = 0.30      # a look's correlation at or above this hears the film,
PRESENCE_MISSING = 0.15    # under this misses it, and between is unsure (the
                           # caller's rule may set its own: controller.WATCH_RULES)
PRESENCE_CLEAR_S = 0.1     # Presence.clear: the best alignment against the best one
                           # more than this far from it
SURVEY_STRETCHES = 6       # survey_typical: stretches heard across the film...
SURVEY_S = 20.0            # ...this long each,
SURVEY_PACE = 0.5          # ...this many seconds apart

# The features are spectra: a voice as loud as the film fills them, and a
# voice alone resembles a film's dialogue. The waveform tells the two apart.
# Where the stream carries this film's own sound the two line up to the
# sample at one alignment and at no other, once both are whitened (_whiten),
# and what the voice adds lines up at none. So a look also slides the
# stream's whitened waveform along the film's (Presence.wave), and leaves it
# to the caller what to make of the two: only he knows whether the waveform
# has lately heard the film in this stream, where, and how high. On generated
# streams (0.6 s looks; ducking, compression, a second lossy copy, room noise,
# 64-128 kb/s) it found the film at its place on 98, 95 and 88% of looks under
# a voice 12, 18 and 24 dB louder than it, at 1% false on streams without the
# film (best of a look: half of them over 4.0 sigmas, 1% over 5.1); the
# features alone, on 21, 24 and 17%. It is blind to another release, with
# music and effects of its own, and to a film played at another speed.
#
# The film's side of that is kept transformed, in pieces (_FilmBlock.matched)
WAVE_PIECE = 32768         # samples: a playing look's stretch and more, wherever it starts...
WAVE_GRID = 8192           # ...on this grid, so the next looks hear the same piece
WAVE_TILE = 128            # samples (half a hop) the film's power is kept by
WAVE_PIECES = 16           # kept a block, 131 kB each: enough for a paused look's two places

Presence = collections.namedtuple(
    "Presence", "state shift ncc level_db loud_frac clear by centre mix wave",
    defaults=(None, None, None, None, None))
Presence.__doc__ = """film_presence's answer.

state      "quiet" (the film's track has nothing to hear here), or how the
           stream's sound compares with it: "heard", "unsure" or "missing"
           (the stream is digitally silent, or correlates too little);
shift      how far into the film the stream's sound really is against
           where the film placed it, in seconds, at the best correlation:
           + the stream is ahead (the film should move forward), - behind.
           None when quiet or silent; only to be acted on when heard;
ncc        that best correlation (-1..1);
level_db   the film's level over the window against the film's typical
           level (dB, median frame);
loud_frac  share of the window's film frames within PRESENCE_QUIET_DB of
           that typical level;
clear      how far ncc stands above the best correlation more than
           PRESENCE_CLEAR_S from it. The film makes one sharp peak; a voice
           that happens to correlate makes several of a size. None when
           quiet or silent;
by         which of the film's sounds answered: "mix", or "centre" where
           the film has a centre of its own and the stream matched it
           better. None when quiet or silent;
centre     the centre's own Look (ncc, shift, clear) whether or not it
           answered; None without a centre (or when quiet or silent);
mix        the mix's own Look, likewise (None when quiet or silent);
wave       the waveform's own answer, a Wave (None when quiet or silent)."""

Look = collections.namedtuple("Look", "ncc shift clear")
Look.__doc__ = "One sound of the film against the stream: best ncc, its shift, clear."

Wave = collections.namedtuple("Wave", "z shift next")
Wave.__doc__ = """What the whitened waveform makes of a look: how high its best alignment
stands (in sigmas of what an unrelated sound gives), how far that is from where the
film placed the stream (as Presence.shift, to a few hundredths of a millisecond), and
how high the best one more than PRESENCE_CLEAR_S from it stands."""


def _block_feats(x):
    """Band magnitudes of x and its features (_shape's) z-scored over the
    block."""
    bm = _band_mags(x, SR)
    X = _shape(bm)
    X -= X.mean(axis=0, keepdims=True)
    X /= (X.std(axis=0, keepdims=True) + 1e-6)
    return bm, X


class _FilmBlock:
    """One decoded stretch of a film: the mix's features z-scored over the
    block, each frame's level in dB, the
    mix's whitened waveform (_packed: 2 MB a block), and the centre's
    features alone (None where decode_presence found no centre)."""

    __slots__ = ("start", "feats", "level_db", "frames", "centre", "wave", "wave_step",
                 "_power", "_pieces")

    def __init__(self, start, x, centre=None):
        bm, X = _block_feats(x)
        self.start = start
        self.feats = X
        self.level_db = 10.0 * np.log10((bm.astype(np.float64) ** 2).sum(axis=1) + 1e-20)
        self.frames = len(X)
        self.wave, self.wave_step = _packed(_whiten(x))
        tiles = self.wave[:len(self.wave) // WAVE_TILE * WAVE_TILE].astype(np.float32)
        power = np.square(tiles.reshape(-1, WAVE_TILE)).sum(axis=1, dtype=np.float64)
        self._power = np.concatenate([[0.0], np.cumsum(power)])
        self._pieces = collections.OrderedDict()
        self.centre = None
        if centre is not None and centre.size == x.size:
            self.centre = _block_feats(centre)[1]

    def matched(self, c, a, count):
        """_matched, of c in the film's whitened waveform at `count` places
        from sample a on (both in whole WAVE_TILEs) - within 2% of it at half
        the cost, a fifth for a paused look: from pieces of the waveform whose
        transform is kept, since looks 0.1 s apart hear nearly the same
        stretch, and from its power by the tile. For the watch's thread only."""
        n = max(WAVE_PIECE, 1 << (c.size + WAVE_GRID).bit_length())
        C = np.conj(np.fft.rfft(c, n))
        r = np.empty(count, np.float32)
        i = 0
        while i < count:
            p = (a + i) // WAVE_GRID * WAVE_GRID
            j = a + i - p
            m = min(n - c.size + 1 - j, count - i)
            r[i:i + m] = np.fft.irfft(self._piece(p, n) * C, n)[j:j + m]
            i += m
        t = np.arange(a, a + count, WAVE_TILE) // WAVE_TILE
        top = len(self._power) - 1
        e = (self._power[np.clip(t + c.size // WAVE_TILE, 0, top)]
             - self._power[np.clip(t, 0, top)])
        # (the mean: most of the stretch can be digital silence)
        e = np.maximum(e, 0.25 * max(float(np.median(e)), float(np.mean(e)))) + 1e-12
        b = 2.0 * (WHITE_BAND[1] - WHITE_BAND[0]) / SR
        scale = np.sqrt(c.size * b / (float(np.dot(c, c)) * e + 1e-12)).astype(np.float32)
        z = (r.reshape(-1, WAVE_TILE) * scale[:, None]).reshape(-1)
        some = np.abs(z[::max(1, count // 12000)])
        return z / max(1.0, 1.4826 * float(np.median(some)))

    def _piece(self, p, n):
        """The transform of n samples of the whitened waveform from p on."""
        F = self._pieces.get((p, n))
        if F is None:
            x = self.wave[max(p, 0):max(p + n, 0)].astype(np.float32)
            F = self._pieces[p, n] = np.fft.rfft(np.pad(x, (max(-p, 0), 0)), n)
            while len(self._pieces) > WAVE_PIECES:
                self._pieces.popitem(last=False)
        return F


_blocks = collections.OrderedDict()
_blocks_lock = threading.Lock()
_typical = {}          # (path, stamp) -> the film's typical frame level, dB


def _block_key(path, start):
    return (path, _stamp(path), round(start, 3))


def presence_block_start(t):
    """Where the block holding a look that starts at film time t begins."""
    return max(0.0, math.floor((t - PRESENCE_SEARCH) / PRESENCE_STEP_S) * PRESENCE_STEP_S)


def film_block(path, start):
    """The decoded block of `path` starting at `start` (a multiple of
    PRESENCE_STEP_S), cached. Safe to call from a prefetching thread."""
    key = _block_key(path, start)
    with _blocks_lock:
        if key in _blocks:
            _blocks.move_to_end(key)
            return _blocks[key]
    try:
        x, centre = decode_presence(path, start, PRESENCE_BLOCK_S)
    except MatchError:
        x, centre = np.zeros(0, np.float32), None    # past the film's end: no sound to hear
    block = _FilmBlock(start, x, centre) if x.size >= SR else None
    with _blocks_lock:
        _blocks[key] = block
        while len(_blocks) > PRESENCE_BLOCKS:
            _blocks.popitem(last=False)
    if block is not None:
        _note_typical(path, block)
    return block


def presence_cached(path, start):
    """True when the block at `start` is decoded already (or known empty)."""
    with _blocks_lock:
        return _block_key(path, start) in _blocks


def _note_typical(path, block):
    """The film's typical level: the median frame level of the blocks seen
    so far (silence left out), each counted once. It starts from the first
    block played and settles as more of the film goes by - a quiet opening
    scene judged against itself alone would pass for typical - and at
    once if survey_typical has heard stretches from across the film."""
    _note_level(path, block.start, block.level_db)


def _note_level(path, start, lv):
    if lv.size == 0 or float(lv.max()) <= -120.0:
        return
    live = lv[lv > lv.max() - PRESENCE_LIVE_DB]
    if live.size < 16:
        return
    key = _block_key(path, 0.0)[:2]
    with _blocks_lock:
        seen = _typical.setdefault(key, {})
        seen[round(start, 3)] = float(np.median(live))


def survey_typical(path, stretches=SURVEY_STRETCHES, seconds=SURVEY_S):
    """Hear `stretches` short stretches spread across the film, so its
    typical level holds from the first look rather than settling as the
    film goes by. On the 2026-11-04 live test the first block alone put it
    at 19.1 dB against 3.8 dB once settled. Meant for a thread of its own:
    a few seconds of decoding, nothing kept but each stretch's level."""
    duration, _start = probe(path)
    if not duration or duration < 4 * seconds:
        return
    for i in range(stretches):
        if i:
            time.sleep(SURVEY_PACE)      # gently: the film itself may be opening
        t = duration * (i + 0.5) / stretches
        try:
            x = decode_audio(path, t, seconds, track=soundtrack(path))
        except MatchError:
            continue
        lv = 10.0 * np.log10((_band_mags(x, SR).astype(np.float64) ** 2).sum(axis=1) + 1e-20)
        _note_level(path, t, lv)


def typical_level(path):
    """The film's typical frame level in dB, from the blocks seen so far
    (None before any). The median of the blocks' medians: a long quiet
    scene moves it less than a mean would."""
    key = _block_key(path, 0.0)[:2]
    with _blocks_lock:
        seen = _typical.get(key)
        if not seen:
            return None
        return float(np.median(list(seen.values())))


Offset = collections.namedtuple("Offset", "shift conf ratio since until steps skew piece",
                                defaults=(math.inf, 0.0, None, 0, 0.0, 0.0))
Offset.__doc__ = """measure_offset's answer: where the stream is at the END of the recording.

shift  how far into the film the stream's sound is against where `at` puts
       it, in seconds: + the stream is ahead (the film should move forward),
       - behind. When the stream stalled, skipped or slipped inside the
       recording this is the later side of it, never a mean of the two;
conf   how clear it is: the height of the peak in sigmas of chance, over the
       pieces since the last step;
ratio  that height over the next best lag's more than RIVAL_S away;
since  seconds into the recording from which the stream has been at `shift`
       (0 when it has not moved);
until  seconds into the recording up to which it was heard there: the
       recording's length, or less where it ends in silence or under a voice;
steps  how often the lag stepped inside the recording. One is a slip or a
       stall; two or more the same way are a browser catching up, which
       jumps up to 30 ms at a time: the lag is then good to one such jump,
       and has probably not settled yet;
skew   how much faster than the film the stream runs (1e-3: 0.1%), as far as
       the recording shows it: 0 for the same speed;
piece  what a quarter of a second of this sound is worth, in sigmas: the
       median piece since the last step."""

OFFSET_Z = 7.0          # sigmas an answer must reach, and...
OFFSET_RATIO = 1.5      # ...times the height of any other lag
RIVAL_S = 0.002         # s: a lag this close to the best is the same peak
SKEWS = np.arange(-22, 23) * 5e-5
SKEW_CLOCK = 1e-4       # a usual difference between two sound cards; a line at another
SKEW_NATS = 6.0         # skew must earn half its square in these, SKEW_NATS at most

# Where the last pieces have sound but are not heard at the answer, not even
# added up, they are looked for on their own TAIL_REACH either side. Found
# there, the stream has jumped. Not found, though pieces like the ones before
# them (TAIL_LIKE) would have stood TAIL_SURE sigmas high together - or the
# lag had been stepping already - it has gone somewhere else.
TAIL_HEARD = 3.5        # sigmas the last pieces must reach together to be there after all
TAIL_LIKE = 40.0        # percentile of the pieces before them
TAIL_MIN = 2            # pieces (0.5 s): fewer cannot say
TAIL_MAX = 12           # ...and this many of the last are enough
TAIL_REACH = 4.0        # s
TAIL_Z = 8.0            # sigmas, over that reach
TAIL_SURE = 8.0


def _run_peak(z, k0, k, lag):
    """The pieces k0..k added up along one line that ends near `lag`:
    (lag at the end of piece k to a fraction of a sample, height in sigmas,
    ratio to the best lag elsewhere, skew)."""
    ks = np.arange(k0, k + 1)
    n, M, near = len(ks), z.shape[1], 24
    slide = np.round((ks - k) * PIECE * SKEWS[:, None]).astype(int)        # (skews, pieces)
    at = lag + slide[:, :, None] + np.arange(-near, near + 1)
    inside = (at >= 0) & (at < M)
    sums = (z[ks[None, :, None], np.clip(at, 0, M - 1)] * inside).sum(axis=1) / math.sqrt(n)
    worth = 0.5 * sums.max(axis=1) ** 2 - np.minimum(0.5 * (SKEWS / SKEW_CLOCK) ** 2, SKEW_NATS)
    b = int(np.argmax(worth))
    line = np.zeros(M)                      # that line at every lag, for the rivals
    for q, d in zip(ks, slide[b]):
        line[max(0, -d):M - max(0, d)] += z[q, max(0, d):M + min(0, d)]
    line /= math.sqrt(n)
    c = lag - near + int(np.argmax(sums[b]))
    if not 0 < c < M - 1:
        return None
    pos, high = _peak(line, c)
    own = int(RIVAL_S * SR)
    rival = max(line[:max(0, c - own)].max(initial=0.0), line[c + own + 1:].max(initial=0.0))
    return (float(pos) + float(SKEWS[b]) * PIECE / 2, high, high / max(float(rival), 1e-6),
            float(SKEWS[b]))


def _judge(film, rec, first, reach):
    """The recording's pieces at film sample `first` +/-reach: (an Offset in
    samples (since, until: pieces), each piece's height at it), or (None,
    None) when no lag stands out. `film` gives the film's whitened sound for
    (first sample, how many)."""
    ref = film(first - reach, len(rec.rows) * PIECE + 2 * reach)
    if ref is None:
        return None, None
    z = _rows_z(rec, ref, reach)
    V = _follow(z)
    # The evidence grows as long as the film is heard and wears down after:
    # its height tells the last piece that was (one that chances to line up
    # among silent ones adds less than they took)
    k = int(np.argmax(V.max(axis=1)))
    lag = int(np.argmax(V[k]))
    if V[k, lag] <= 0.0:
        return None, None
    lags = _course(V, k, lag)
    steps = np.flatnonzero(np.abs(np.diff(lags)) > _FAR)
    k0 = int(steps[-1]) + 1 if steps.size else 0
    found = _run_peak(z, k0, k, lag)
    if found is None:
        return None, None
    pos, high, ratio, skew = found
    here = int(round(pos))
    own = z[np.arange(len(z)), np.append(lags, np.full(len(z) - 1 - k, lags[-1]))]
    typical = float(np.percentile(own[k0:k + 1], TAIL_LIKE))
    rest = z[k + 1:, max(0, here - 3):here + 4]
    if len(rest) and rest.sum(axis=0).max() >= TAIL_HEARD * math.sqrt(len(rest)):
        k = len(z) - 1
    return Offset(pos - reach, high, ratio, k0, k + 1, len(steps), skew, typical), own


def _clear_enough(o, z):
    return o is not None and o.conf >= z and o.ratio >= OFFSET_RATIO


def _place_end(film, rec, first, reach, z=OFFSET_Z):
    """_judge, and then the recording's last pieces where they were not heard
    at its answer (see TAIL_MIN): the Offset the END of the recording has, or
    None."""
    K = len(rec.rows)
    o = _judge(film, rec, first, reach)[0]
    # (a place stepped to must be as sure as one found anew)
    if not _clear_enough(o, max(z, TAIL_Z) if o and o.steps else z):
        o = None
    lo = max(0 if o is None else o.until, K - TAIL_MAX)
    n = int(_has_sound(film, rec, first, lo).sum())
    if n < TAIL_MIN:
        return o
    wide = int(TAIL_REACH * SR)
    start = first + lo * PIECE
    tail = rec.after(lo)
    ref = film(start - wide, (K - lo) * PIECE + 2 * wide)
    if ref is None:
        return o
    line = _matched_rows(tail.rows.reshape(1, -1), ref[None])[0]
    k = int(np.argmax(line))
    if line[k] >= TAIL_Z:
        near = int(0.1 * SR)
        t = _judge(film, tail, start + k - wide, near)[0]
        line[max(0, k - near):k + near + 1] = 0.0           # _judge has weighed those
        if _clear_enough(t, TAIL_Z) and t.conf >= OFFSET_RATIO * float(line.max()):
            return t._replace(shift=t.shift + k - wide, since=t.since + lo, until=t.until + lo,
                              steps=t.steps + (o.steps + 1 if o else int(lo > 0)))
    if o is not None and (o.steps > 1 or o.piece * math.sqrt(n) >= TAIL_SURE):
        return None
    return o


def _has_sound(film, rec, first, lo):
    """Which pieces from lo on have sound in the recording and in the film."""
    ref = film(first + lo * PIECE, (len(rec.rows) - lo) * PIECE)
    if ref is None:
        return np.zeros(1, bool)
    return rec.live[lo:] & _live(ref.reshape(-1, PIECE))


def _film_sound(path, lo, n):
    """n samples of the film's whitened sound from its sample lo, out of the
    decoded blocks, silence where the film has none. None when the film has
    no sound to give there."""
    start = max(0.0, math.floor(lo / SR / PRESENCE_STEP_S) * PRESENCE_STEP_S)
    block = film_block(path, start)
    if block is None:
        return None
    lo -= int(round(block.start * SR))
    return _cut(block.wave, lo, n) * np.float32(block.wave_step)


def _cut(x, lo, n):
    """x[lo:lo + n], zeros where that runs past either end."""
    out = np.zeros(n, x.dtype)
    a, b = max(lo, 0), min(lo + n, x.size)
    if b > a:
        out[a - lo:b - lo] = x[a:b]
    return out


MEASURE_MIN = 0.5       # s: less recording than this is not judged,
MEASURE_WHOLE = 2.0     # and less than this not in pieces but as one, which needs
WHOLE_Z = 6.5           # sigmas (of 1500 looks of 1 s without the film, one passed 6) and
WHOLE_RATIO = 1.1       # ...times any other lag's height: a sound that repeats exactly has no
                        # place, but a beat nearly as high as the right one is the caller's to
                        # tell, who knows where the stream was
WHOLE_GROUND = 0.4      # s
MEASURE_MAX = 20.0      # s: of a longer one, its end


def measure_offset(path, samples, sr, at, reach=0.25):
    """Where the stream is against the film, to a fraction of a millisecond:
    an Offset, or None when the sound is not clear enough to say.

    `at` is the film time samples[0] would carry if the stream were exactly
    where the film places it, as in film_presence. The answer is for the END
    of the recording: how far off the film was as its last sound was heard.
    Within +/-reach the whole recording speaks, piece by piece, for one line
    of lags or several with steps between them; if its last pieces are not
    heard there, they alone are looked for TAIL_REACH either side, so a
    stream that has just jumped is found at its new place (and the shift may
    then be larger than reach) - or, not found either though they should
    have been heard, nothing is said: the stream has gone somewhere else.
    (A recording under MEASURE_WHOLE is all end: it is heard within reach
    as one, or not at all.)

    Runs on the blocks film_block keeps, so it costs no decode while the
    film plays through them."""
    x = resample(_mono(samples), sr, SR)
    if x.size < MEASURE_MIN * SR:
        return None
    if x.size < MEASURE_WHOLE * SR:
        return _measure_whole(path, _whole(x), at, int(round(reach * SR)))
    skip = max(0, x.size - int(MEASURE_MAX * SR))
    rec = _Sound(_whole(x[skip:]))
    if not rec.live.any():
        return None
    lead = skip - rec.pad                   # the pieces start here in the recording
    first = int(round(at * SR + lead))
    o = _place_end(lambda lo, n: _film_sound(path, lo, n), rec, first, int(round(reach * SR)))
    if o is None:
        return None
    when = lambda k: max(0.0, (k * PIECE + lead) / SR)
    return o._replace(shift=(o.shift + first - lead) / SR - at,
                      since=when(o.since) if o.since else 0.0, until=when(o.until))


def _measure_whole(path, white, at, reach):
    """measure_offset of a short recording, whitened: its one peak within
    +/-reach samples of film time `at`. conf is on one scale whatever the
    reach, so that the caller can compare places: the background is always
    that of WHOLE_GROUND around `at`."""
    first = int(round(at * SR))
    near = int(WHOLE_GROUND * SR)
    wide = max(reach, near)
    film = _film_sound(path, first - wide, white.size + 2 * wide)
    if film is None:
        return None
    z = _matched_rows(white[None], film[None], slice(wide - near, wide + near + 1))[0]
    z = z[wide - reach:wide + reach + 1]
    k = int(np.argmax(z))
    if z[k] < WHOLE_Z - 2.0 or not 0 < k < z.size - 1:      # (more between two samples)
        return None
    pos, conf = _peak(z, k)
    own = int(RIVAL_S * SR)
    rival = max(z[:max(0, k - own)].max(initial=0.0), z[k + own + 1:].max(initial=0.0))
    ratio = conf / max(float(rival), 1e-6)
    if conf < WHOLE_Z or ratio < WHOLE_RATIO:
        return None
    return Offset((float(pos) - reach + first) / SR - at, conf, ratio, 0.0, white.size / SR)


def _capture_frames(n_samples, sr):
    """Number of feature frames prep_capture(samples, sr) produces."""
    n_rs = n_samples if sr == SR or n_samples == 0 else int(round(n_samples * SR / sr))
    win = int(round(WIN_S * SR))
    hop = int(round(HOP_S * SR))
    if n_rs < win + hop:
        raise MatchError("Audio clip too short to analyze.")
    return (n_rs - win) // hop + 1


def _vertex(y, k):
    """Where the parabola through y[k] and its neighbours peaks, from k."""
    if not 0 < k < len(y) - 1:
        return 0.0
    a, b, c = float(y[k - 1]), float(y[k]), float(y[k + 1])
    den = a - 2 * b + c
    return float(np.clip(0.5 * (a - c) / den, -1.0, 1.0)) if abs(den) > 1e-12 else 0.0


def _wave_look(block, c, first, count):
    """The Wave of a look's whitened waveform c, over `count` hops of alignments
    from the block's hop `first` on; its shift counts from the block's start."""
    hop = int(round(HOP_S * SR))
    a = first * hop - hop // 2
    z = block.matched(c, a, count * hop)
    lag, height = _peak(z)
    side = int(PRESENCE_CLEAR_S * SR)
    k = int(round(lag))
    rest = max(float(z[:max(k - side, 0)].max(initial=0.0)), float(z[k + side + 1:].max(initial=0.0)))
    return Wave(height, (a + lag) / SR, rest)


def film_presence(path, samples, sr, at, lo=-PRESENCE_SEARCH, hi=PRESENCE_SEARCH,
                  heard=PRESENCE_HEARD, missing=PRESENCE_MISSING, centre=True,
                  feats=None):
    """Is the film's sound in `samples` (a stream recording) where the film
    says it should be? `at` is the film time samples[0] would carry if the
    stream were exactly where the film places it; the stream's sound is
    looked for from lo to hi seconds off that. Returns a Presence.

    Measured on realistic streams (bench_audio's films and speech, with
    ducking, compression and codecs): film sound with nobody talking over
    it correlated 0.69 or more in 95% of 0.6 s looks, and a stream without
    it - paused under a voice, or an ad - under 0.30 in 92%. A streamer
    talking as loud as the film drags 13% of looks under 0.30 even though
    the film plays on: a single look cannot tell those apart, so the
    caller decides from a run of them.

    The waveform's answer stands beside that (Presence.wave) and changes
    none of it: ncc, shift, clear and state are the features'.

    A film with a centre channel of its own is looked for in its mix and
    in its centre alone, over the same reach, and the better match answers
    (Presence.by; the centre's own numbers in Presence.centre) - unless
    `centre` is False, when the mix alone does, as for a film without one.
    The look is heard when either sound is; missing only when the mix
    misses it and the centre doesn't hear it either (_presence_state)."""
    block = film_block(path, presence_block_start(at + lo + PRESENCE_SEARCH))
    if block is None or at + lo < 0:
        return Presence("quiet", None, 0.0, -math.inf, 0.0)
    s_lo = int(round(-lo / HOP_S))
    s_hi = int(round(hi / HOP_S))
    i0 = int(round((at - block.start) / HOP_S))
    if isinstance(samples, CaptureFeatures):
        C = samples
        L = len(C)
        silent = False
    else:
        C = feats
        L = len(C) if C is not None else _capture_frames(len(samples), sr)
        silent = float(np.abs(samples).max(initial=0.0)) <= 1e-5
    if i0 - s_lo < 0 or i0 + L + s_hi > block.frames:
        # off the block's edge: the film is ending, or the look moved into
        # the next block between choosing it and getting here - nothing
        # sure either way
        return Presence("quiet", None, 0.0, -math.inf, 0.0)
    typical = typical_level(path)
    if typical is None:          # every block so far was silence
        return Presence("quiet", None, 0.0, -math.inf, 0.0)
    thresh = typical - PRESENCE_QUIET_DB
    w0 = max(0, min(i0, block.frames - L))
    window = block.level_db[w0:w0 + L]
    level = float(np.median(window)) - typical
    loud = float(np.mean(window > thresh))
    if loud < PRESENCE_LOUD_FRAC:
        return Presence("quiet", None, 0.0, level, loud)
    if silent:
        return Presence("missing", None, 0.0, level, loud)   # digital silence
    if C is None:
        C = prep_capture(samples, sr)
    resid = (block.start + i0 * HOP_S) - at
    mix = _look(block.feats[i0 - s_lo:i0 + L + s_hi], C, s_lo)
    if resid:
        mix = mix._replace(shift=mix.shift + resid)
    cen = None
    if centre and block.centre is not None:
        cen = _look(block.centre[i0 - s_lo:i0 + L + s_hi], C, s_lo)
        if resid:
            cen = cen._replace(shift=cen.shift + resid)
    best, by = (cen, "centre") if cen is not None and cen.ncc > mix.ncc else (mix, "mix")
    wave = None
    if C.wave() is not None:
        wave = _wave_look(block, C.wave(), i0 - s_lo, s_lo + s_hi + 1)
        wave = wave._replace(shift=wave.shift + block.start - at)
    return Presence(_presence_state(mix, cen, heard, missing), best.shift, best.ncc,
                    level, loud, best.clear, by, cen, mix, wave)


film_presence._accepts_feats = True


def own_wave(path, at, seconds):
    """The film's own `seconds` from film time `at` against the film there, as
    a Wave: the most a look at a stream of it could show (None: silence). It
    stands at 90 as a rule for 0.6 s, under 27 on 1 look in 100 at generated
    films; but at 11 in a bare drum loop, 8 in a hum, 5 in held notes, where
    there are few frequencies to line up - or as high in several places."""
    block = film_block(path, presence_block_start(at))
    if block is None:
        return None
    hop, reach = int(round(HOP_S * SR)), int(round(PRESENCE_SEARCH / HOP_S))
    i = int(round((at - block.start) / HOP_S))
    n = int(seconds * SR) // WAVE_TILE * WAVE_TILE
    c = block.wave[max(i, 0) * hop:max(i, 0) * hop + n].astype(np.float32)
    if c.size < n or not c.any():
        return None
    c[:WHITE_N // 2] = c[-(WHITE_N // 2):] = 0.0          # as CaptureFeatures.wave has it
    return _wave_look(block, c, i - reach, 2 * reach + 1)


FILM_SILENT_DB = 45.0      # a film this far under its typical level leaves nothing in a stream


def film_silent(path, t0, t1):
    """Whether the film's own track is silent from t0 to t1 (film time), so
    that a stream of it is too: a cut to black, a gated track between two
    lines. Its first and last 50 ms are left out."""
    block = film_block(path, presence_block_start(t0))
    if block is None:
        return True
    i, j = (int(round((t - block.start) / HOP_S)) for t in (t0 + 0.05, t1 - 0.05 - WIN_S))
    typical = typical_level(path)
    level = block.level_db[max(i, 0):max(j, i + 1, 1)]
    return typical is None or not level.size or float(level.max()) < typical - FILM_SILENT_DB


def mix_only(p, heard=PRESENCE_HEARD, missing=PRESENCE_MISSING):
    """p as the film's mix alone answers it - as a film without a centre
    would have been heard: the mix's Look and state, no centre."""
    m = p.mix
    if m is None:
        return p
    return p._replace(state=_presence_state(m, None, heard, missing), shift=m.shift,
                      ncc=m.ncc, clear=m.clear, by="mix", centre=None)


def _presence_state(mix, centre, heard, missing):
    """A look's state from the mix's Look and the centre's (None without
    one): heard when either reaches `heard`; missing when the mix is under
    `missing` and the centre doesn't hear the film either; else unsure.
    Missing stays the mix's call: a centre that merely half-matches - a
    voice over a stopped stream is speech, as the centre is - would turn
    the mix's misses into unsure ones, and the quick pause on a run of
    misses would wait for the slow one on not hearing it."""
    if mix.ncc >= heard or (centre is not None and centre.ncc >= heard):
        return "heard"
    if mix.ncc < missing:
        return "missing"
    return "unsure"


def _look(W, C, s_lo):
    """Capture C at every alignment within W (its first frame s_lo hops
    before where the film placed it): the best ncc, its shift in seconds
    (sub-hop, parabolic), and how clear it stands of the best alignment
    more than PRESENCE_CLEAR_S away."""
    ncc = _corr_scores(W, C.feats, C.weights)
    k = int(np.argmax(ncc))
    best = float(ncc[k])
    far = np.abs(np.arange(len(ncc)) - k) * HOP_S > PRESENCE_CLEAR_S
    clear = best - float(ncc[far].max()) if far.any() else 1.0
    return Look(best, (k + _vertex(ncc, k) - s_lo) * HOP_S, clear)


# ------------------------------------------------- the search by waveform
#
# The recording is cut into blocks of WAVE_BLOCK pieces (2 s: two sound
# cards' clocks drift apart too little in that to blur it), and each is
# cross-correlated with the whole window. The best places of every block are
# then judged on the whole recording, piece by piece, as measure_offset
# does. Chance reaches 5.6 sigmas over a 240 s window (16 recordings
# without the film, 9 blocks each) and has one chance in a billion of
# WAVE_OK. What chance cannot do a film can: music that comes back exactly
# as it was stands high at every place it plays. The right one is still the
# highest, as only there does everything else line up too: of 181 searches
# of a whole 15 min film whose cues recur, by 6 s of hard streams, none was
# highest anywhere else, and 10 had another place within 1.6 times (1.13
# the closest). A place must stand WAVE_RATIO times as high as any other
# over the same pieces, or the search listens on.

WAVE_BLOCK = 8          # pieces
WAVE_FFT = 1 << 17      # samples per transform: 8 s of film, 6 s of places
WAVE_OK = 8.0           # sigmas
WAVE_RATIO = 1.25       # times the best other place
WAVE_BLOCKS = 3         # of a longer recording, its last 6 s: over 12 and 18 s the best of
                        # these three hears the film within 1 sigma of the best of all
# Where the window does not hold the right place, a repeat of its music can
# still be there, and pass all that. But a repeat shares the music only, and
# a voice pauses: at the right place some pieces line up nearly outright.
# WAVE_BEST is what one in twenty of them must reach (12: 93% of 226 right
# places did, 33% of 40 repeats), unless the features trust the place too;
# less in a longer recording, which seldom lies in music alone.
WAVE_BEST = ((8.0, 12.0), (18.0, 8.0))      # (s of recording, sigmas of one piece)
# And no single piece decides: a word that the film and the streamer both
# say the same way stood 13 sigmas high at a place where nothing else of the
# recording did. Without its best piece a place must still stand...
WAVE_REST = 4.0         # ...this many sigmas high
WAVE_TOP = 3            # places taken from each block and stretch of film...
WAVE_PLACES = 10        # ...and judged in all: the best, and any other that is
WAVE_CHANCE = 6.0       # sigmas high, more than chance has reached
WAVE_NEAR = 0.1         # s: places closer than this are one, with a slip between
WHITE_BYTE = 254.0      # whitened sound kept as bytes: full scale is 9 times its rms


def _wave_nominees(film, rec):
    """[(height, film sample the recording's pieces start on)], best first,
    from every 2 s block against every stretch of the film. `film` is
    [(film time, _FileSound)]."""
    K = len(rec.rows)
    size = min(WAVE_BLOCK, K)
    at = [k for k in range(K - size, -1, -size) if rec.live[k:k + size].mean() >= 0.5]
    at = at[:WAVE_BLOCKS]
    if not at:
        return []
    L = size * PIECE
    blocks = np.stack([rec.rows[k:k + size].reshape(-1) for k in at])
    C = np.conj(np.fft.rfft(blocks, WAVE_FFT, axis=1))
    own = _full((blocks.astype(np.float64) ** 2).sum(axis=1), L)
    gain = math.sqrt(L * 2.0 * (WHITE_BAND[1] - WHITE_BAND[0]) / SR)
    near = int(0.02 * SR)
    found = []
    for t, sound in film:
        lo, white = int(round(t * SR)), sound.white()
        for i in range(0, white.size - L + 1, WAVE_FFT - L + 1):
            ref = white[i:i + WAVE_FFT].astype(np.float32) / WHITE_BYTE
            e = np.concatenate([[0.0], np.cumsum(ref.astype(np.float64) ** 2)])
            e = e[L:] - e[:-L]
            level = max(float(np.median(e)), float(e.mean()))
            if level <= 0.0:
                continue                            # silence throughout
            down = (gain / np.sqrt(np.maximum(e, 0.25 * level))).astype(np.float32)
            Z = np.fft.irfft(np.fft.rfft(ref, WAVE_FFT) * C, WAVE_FFT, axis=1)[:, :e.size]
            for k, z, power in zip(at, Z, own):
                z = z * down / np.float32(math.sqrt(power))
                z /= max(1.0, 1.4826 * float(np.median(np.abs(z[::31]))))
                for _ in range(WAVE_TOP):
                    p = int(np.argmax(z))
                    found.append((float(z[p]), lo + i + p - k * PIECE))
                    z[max(0, p - near):p + near + 1] = 0.0
    found.sort(reverse=True)
    out = []
    for h, p in found:
        if out and (h < WAVE_CHANCE or len(out) == WAVE_PLACES):
            break
        if all(abs(p - q) > WAVE_NEAR * SR for _, q in out):
            out.append((h, p))
    return out


WaveMatch = collections.namedtuple("WaveMatch", "t conf ratio best offset")
WaveMatch.__doc__ = """What the waveform says of a recording: the film time of samples[0] (on
the line the recording's end lies on), the height of the peak there in sigmas,
how far it stands above any rival (1 is just enough: OFFSET_RATIO times
another lag at the same place, WAVE_RATIO times another place over the same
pieces), what its best pieces reach (WAVE_BEST), and the Offset, or None
where the peak is not clear enough to place the recording's end, or rests on
one piece alone (WAVE_REST)."""


def _wave_match(film, rec, places, enough=WAVE_OK):
    """Which of `places` (film samples the recording's pieces may start on)
    its waveform fits best, as a WaveMatch; None when none stands out at all.
    `enough` is the height that is proof. `film` as in _wave_nominees."""
    def cut(lo, n):
        a, sound = max(((int(round(t * SR)), sound) for t, sound in film),
                       key=lambda c: min(c[0] + c[1].size, lo + n) - max(c[0], lo))
        return sound.cut(lo - a, n)

    near = int(WAVE_NEAR * SR)
    judged = [(o, own, p) for o, own, p in
              ((*_judge(cut, rec, p, near), p) for p in places)
              if o is not None]
    if not judged:
        return None

    def over(k0, k1, places):
        """The best of these over the pieces k0..k1, in sigmas; and which."""
        return max(((float(own[k0:k1].sum()) / math.sqrt(k1 - k0), i)
                    for i, (_, own, _) in places), default=(0.0, None))

    all_ = list(enumerate(judged))
    best = max(all_, key=lambda c: c[1][0].conf)[0]
    o, own, p = judged[best]
    others = [c for c in all_ if abs(c[1][2] - p) > near]
    ratio = min(o.ratio / OFFSET_RATIO,
                o.conf / max(over(o.since, o.until, others)[0], 1e-6) / WAVE_RATIO)
    run = np.sort(own[o.since:o.until])
    rest = float(run[:-1].sum()) / math.sqrt(max(run.size - 1, 1))
    end = None
    if _clear_enough(o, enough) and rest >= WAVE_REST:
        # the pieces after the last one heard here: at another of the places?
        moved, i = over(o.until, len(own), others) if len(own) - o.until >= TAIL_MIN else (0.0, None)
        if moved >= WAVE_OK:
            tail = _judge(cut, rec.after(o.until), judged[i][2] + o.until * PIECE, near)[0]
            if _clear_enough(tail, WAVE_OK):
                p = judged[i][2]
                end = tail._replace(since=tail.since + o.until, until=tail.until + o.until,
                                    steps=tail.steps + o.steps + 1)
        # not there, nor TAIL_REACH around: then a voice is over it, as the
        # whole window has been searched for the last block too
        end = end or _place_end(cut, rec, p, near, enough) or o
    use = end or o
    return WaveMatch((p + use.shift + rec.pad) / SR, use.conf, ratio,
                float(np.percentile(run, 95)), end)


Match = collections.namedtuple("Match", "t score z by wave", defaults=(None,))
Match.__doc__ = """locate's answer: find_match_audio's three numbers, and what they rest on.

t, score, z  as find_match_audio returns them;
by           "wave" (the waveform proves the place), "features" (they decide
             alone, as where the stream's sound is not the file's to the
             sample), or "neither" (the waveform is in the film, but does not
             settle where the stream is now: t is a best guess);
wave         what the waveform said (a WaveMatch), or None."""


# A film made for television runs at 25 frames a second, 4.3% faster than
# the 23.976 of its disc. A stream of the one played against a file of the
# other has no place that stays right, and the features, if they find it at
# all, find it up to 0.7 s from where it is. So where they alone answer, the
# recording is put back to each of these speeds as well: on 8 sets of 36
# recordings the highest peak was at the right one of the three in 359 of
# 360 looks. (24 frames against either is 0.1% from one of them, which the
# waveform follows and the features do not notice.)
SPEEDS = (25 / 23.976, 23.976 / 25)
LISTEN_LONG = 10.0      # s: a recording this long is no first try
SPEED_CLEAR = 1.0       # sigmas the other speed's peak must stand above this one's


class OtherSpeed(MatchError):
    """The stream runs the film at another speed than the file: `speed` is
    how much of the film goes by in a second of the stream."""

    def __init__(self, speed):
        super().__init__(
            "The stream seems to run at another speed than this file (about "
            f"{abs(speed - 1.0) * 100:.0f}% {'faster' if speed > 1.0 else 'slower'}), so the two "
            "can't stay in step. Try a copy of the film with the stream's frame rate.")
        self.speed = speed


def find_match_audio(path, capture_feats, t0=None, t1=None, progress=None, centre=False):
    """Locate the recording inside `path`'s audio track.

    `capture_feats` is prep_capture's result (a plain (L, N_BANDS) array of
    features() is also accepted: weighted uniformly, and matched by its
    features alone). Returns (time_on_player_timeline, score, peak_z). Callers
    should treat the result as unreliable when score < SCORE_OK or
    peak_z < Z_OK. Raises OtherSpeed, a MatchError, when the film is there
    but runs at another speed (SPEEDS).

    The time is samples[0]'s, on the line the END of the recording lies on:
    if the stream stalled or skipped meanwhile, where it is now is right.
    From the waveform, peak_z is the height of its peak in sigmas of chance,
    and score how far that stands above the best other place's, SCORE_OK
    being just enough. From the features, peak_z is how far the peak stands
    above the combined score curve, score how far above the best competing
    peak (both in sigmas of that curve). See locate for which speaks when.

    With `centre` the recording is looked for in the track's centre channel
    alone - the dialogue, which any two copies of a film share (see
    decode_presence) - wherever the track has one, and in its mix as ever
    where it has none. For a stream whose copy of the film has its music
    elsewhere: in the mix, a recording the music fills matches where the
    file has that music, not where the stream is.
    """
    return tuple(locate(path, capture_feats, t0, t1, progress, centre)[:3])


def locate(path, capture_feats, t0=None, t1=None, progress=None, centre=False):
    """find_match_audio, with what its answer rests on: a Match.

    Where the waveform proves a place that is the answer, whatever the
    features would say. Where it finds nothing (another mix, a stretched or
    shifted copy, a voice over all of it, a sound that only repeats itself)
    the features decide by their own gates. Between the two lies sound that
    is surely the film's but may well be a repeat of it: then the features'
    word counts only for the waveform's own best place.

    A window of one chunk is searched by the waveform first: that is a third
    of a second's work and settles nine syncs in ten. Across a longer one it
    is twice the features' work, so there they go first, and the waveform
    judges their best places, against one another: a repeat of the film's
    music is among those as well. Of 82 looks across a 50 min film under loud
    voices that proved 73 and a search of everything 76, the same places; so
    only a longer recording (LISTEN_LONG), the next try, is worth that."""
    progress = progress or (lambda msg: None)
    duration, _start = probe(path)
    t0 = 0.0 if t0 is None else max(0.0, min(t0, duration))
    t1 = duration if t1 is None else max(0.0, min(t1, duration))
    if t1 - t0 < 8.0:
        t0, t1 = max(0.0, t0 - 8.0), min(duration, t1 + 8.0)
    own = isinstance(capture_feats, CaptureFeatures)
    white = capture_feats.wave() if own else None
    chunks = _chunks(t0, t1, len(capture_feats) * HOP_S)
    film = [(a, _file_sound(path, a, b, centre, progress, len(chunks) > 1)) for a, b in chunks]

    def by_features():
        if own:
            return _match_features(film, capture_feats.search(), capture_feats.weights)
        return _match_features(film, np.asarray(capture_feats, dtype=np.float64), None)

    if white is None or white.size < MEASURE_MIN * SR:
        return Match(*by_features()[:3], "features")
    rec, size = _Sound(white), white.size
    many, long = len(film) > 1, size >= LISTEN_LONG * SR
    feats = by_features() if many else None

    def everywhere():
        return _wave_match(film, rec, [p for _, p in _wave_nominees(film, rec)]), WAVE_OK

    def named():
        # (a peak at a place the features name needs less to be believed)
        places = [int(round(t * SR)) - rec.pad for t in feats[3][:None if many else FEATURE_AGAIN]]
        return _wave_match(film, rec, places, OFFSET_Z), OFFSET_Z

    wave = None
    for look in ([named] + [everywhere] * long) if many else (everywhere, named):
        if feats is None and look is named:
            feats = by_features()
        found, enough = look()
        if _proof(found, enough, size):
            return _proven(found)
        if found is not None and (wave is None or found.conf > wave.conf):
            wave = found
        if wave is not None and wave.conf >= WAVE_OK:
            break                   # the film's sound, but not settled where: no use looking on
    t, score, z, _ = feats = feats or by_features()
    if wave is not None and wave.offset is not None and wave.conf >= WAVE_OK:
        if _trusted(feats) and abs(t - wave.t) < WAVE_NEAR:
            return Match(wave.t, score, z, "features", wave)
        return Match(wave.t, 0.0, wave.conf, "neither", wave)
    # (a weak match of a short recording is about to be tried again, longer;
    # across a whole film two more searches cost as much as the first)
    for speed in SPEEDS if _trusted(feats) or (long and not many) else ():
        # a recording said to have fewer samples a second lasts longer
        other = prep_capture(capture_feats.sound, SR / speed)
        found = _match_features(film, other.search(), other.weights)
        if _trusted(found) and found[2] >= z + SPEED_CLEAR:
            raise OtherSpeed(speed)
    return Match(t, score, z, "features", wave)


def _trusted(feats):
    return feats[1] >= SCORE_OK and feats[2] >= Z_OK


def _proof(wave, enough, size):
    """The waveform alone settles where the stream is, from `size` samples."""
    return (wave is not None and wave.offset is not None and wave.conf >= enough
            and wave.ratio >= 1.0
            and wave.best >= float(np.interp(size / SR, *zip(*WAVE_BEST))))


def _proven(wave):
    """A Match the callers' gates pass: they are the features', so the
    waveform's ratio is scaled to SCORE_OK, its height never under Z_OK."""
    return Match(wave.t, SCORE_OK * wave.ratio, max(wave.conf, Z_OK), "wave", wave)


def _chunks(t0, t1, seconds):
    """[(from, to)]: the window cut into stretches of CHUNK_S at most."""
    # A capture is only found where it fits entirely inside one chunk: a
    # chunk covers starts up to its end minus the capture's length, so the
    # next chunk has to begin at least that far back, or every boundary
    # hides a band no chunk can reach - and the search answers from
    # somewhere else entirely. A fixed 8 s left 10 s of every boundary of a
    # whole-film search blind to the 18 s retry listen, the one a first
    # sync applies even when weak. OVERLAP_S covers every listen the
    # controller makes, so its 6/12/18 s looks cut the same chunks and
    # reuse one decode (_file_sound); only a longer capture widens it
    # (to at most half a chunk, so the scan always moves on).
    overlap = min(max(OVERLAP_S, seconds + 1.0), 0.5 * CHUNK_S)
    out = []
    seg0 = t0
    while seg0 < t1:
        seg1 = min(seg0 + CHUNK_S, t1)
        if seg1 == t1 and seg1 - seg0 < CHUNK_S and t1 - t0 > CHUNK_S:
            seg0 = max(t0, t1 - CHUNK_S)
        if seg1 - seg0 >= 4.0:
            out.append((seg0, seg1))
        if seg1 >= t1:
            break
        seg0 = seg1 - overlap
    return out


FEATURE_PLACES = 20     # the features' best places, for the waveform to look at: of the
                        # same 82 looks the right one was among them in 74, first in 71
FEATURE_AGAIN = 5       # ...and where it has searched the whole window already


def _match_features(film, C, w):
    """(t, score, z, best places) by the features C (L, N_BANDS), weighted by
    w: the voice-weighted correlation and the sub-segments (see the top of
    this file). `film` is [(film time, _FileSound)]."""
    cands = []  # (time, peak z, best z more than RUNNER_EXCL away) per chunk
    peaks = []  # (z, time) of the best few of every chunk
    for seg0, sound in film:
        try:
            scores = _score_curve(sound.feats().astype(np.float32), C, w)
        except MatchError:
            break
        i = int(np.argmax(scores))
        lo, hi = max(0, i - RUNNER_EXCL), i + RUNNER_EXCL + 1
        rest = np.concatenate([scores[:lo], scores[hi:]])
        runner = float(rest.max()) if rest.size else float(scores.min())
        # parabolic interpolation for sub-hop timing
        d = _vertex(scores, i)
        cands.append((seg0 + (i + d) * HOP_S, float(scores[i]), runner))
        for _ in range(FEATURE_PLACES):
            k = int(np.argmax(scores))
            peaks.append((float(scores[k]), seg0 + k * HOP_S))
            scores[max(0, k - RUNNER_EXCL):k + RUNNER_EXCL + 1] = -np.inf
    if not cands:
        raise MatchError("Audio scan produced no candidates.")
    best = max(cands, key=lambda c: c[1])
    t_match, z, runner = best
    for c in cands:  # other chunks compete too (their own peak, unless it
        if c is not best:  # is this same moment seen from the overlap)
            far = abs(c[0] - t_match) > RUNNER_EXCL * HOP_S
            runner = max(runner, c[1] if far else c[2])
    places = []
    for _, t in sorted(peaks, reverse=True):
        if all(abs(t - q) > WAVE_NEAR for q in places):
            places.append(t)
    return t_match, z - runner, z, places[:FEATURE_PLACES]
