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
"""

import collections
import math
import os
import subprocess
import threading
import time

import numpy as np
import imageio_ffmpeg

from matcher import MatchError, probe, _creationflags

SR = 16000            # analysis sample rate for file audio
WIN_S = 0.064         # STFT window
HOP_S = 0.016         # feature frame step -> 16 ms timing resolution
N_BANDS = 26
F_LO, F_HI = 80.0, 7200.0
CHUNK_S = 900.0       # decode long windows in chunks this big
OVERLAP_S = 20.0      # chunks overlap by at least this (see find_match_audio)

# Decoded feature chunks kept (see _file_features): as many as a whole-film
# search of a LONG_FILM_S film cuts, so the weak-match retries over it
# reuse the first look's decode. The search visits its chunks in order,
# so a cache even one chunk short misses on every one of them. A 900 s
# chunk is 56,247 frames x 26 bands of float32, 5.85 MB: 17 of them, about
# 100 MB at most, cover films up to 4 h 9 m.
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
RUNNER_EXCL = 32      # hops (0.5 s) around the best peak that are its own

# Gates used by callers to decide whether a peak is trustworthy, both in
# sigmas of the combined score curve:
#   z      how far the best peak stands above the search as a whole;
#   score  how far it stands above the best competing peak more than
#          0.5 s away (in this search or another chunk of it) - a clear
#          winner, not one of two look-alikes.
# Tuned on bench_audio.py dev seeds only (11, 21-24: loud and all
# speech-to-film ratios, windowed and whole-film searches, ~1050 trials)
# and on the same captures searched in a window of the same film that
# leaves the true moment out (or the other film, whole). Wrong peaks
# with the truth in the window reached z 4.9; with the truth left out,
# z >= 7 passed 4 of ~1050 searches, all at places where the film's
# soundtrack itself repeats (the previous matcher's gates passed 17).
# Confirmed on held-out seeds 14-16 (864 trials: loud, all ratios, whole
# film): 96.4-98.6% trusted and right, no false accepts, closest wrong
# peak z 5.2.
Z_OK = 7.0
SCORE_OK = 1.0


def decode_audio(path, t0, dur, sr=SR):
    """Mono float32 PCM of [t0, t0+dur] on the player timeline.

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
    x = _decode(path, t0, dur, sr, DTS_CORE_ONLY)
    if x.size < sr:
        x = _decode(path, t0, dur, sr, ())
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


def _decode(path, t0, dur, sr, decoder_opts):
    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-nostats",
           *decoder_opts, "-ss", f"{max(t0, 0.0):.6f}", "-i", path,
           "-t", f"{dur:.6f}", "-vn", "-sn", "-ac", "1", "-ar", str(sr),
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
        return decode_audio(path, t0, dur, sr), None
    mix, centre = np.ascontiguousarray(x[:, 0]), np.ascontiguousarray(x[:, 1])
    if (float(np.abs(centre).max(initial=0.0)) <= CENTRE_SILENT
            or np.array_equal(centre, mix)):
        centre = None
    return mix, centre


def _decode_both(path, t0, dur, sr, decoder_opts):
    """(frames, 2) float32: the mix, then the centre."""
    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-nostats",
           *decoder_opts, "-ss", f"{max(t0, 0.0):.6f}", "-i", path,
           "-t", f"{dur:.6f}", "-vn", "-sn", "-af", _MIX_AND_CENTRE.format(sr=sr),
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


def features(x, sr):
    """(T, N_BANDS) z-scored log band energies, one row per HOP_S seconds."""
    X = _shape(_band_mags(x, sr))
    X -= X.mean(axis=0, keepdims=True)          # level-invariant
    X /= (X.std(axis=0, keepdims=True) + 1e-6)
    return X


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


REFINE_WINDOW = 2.0    # s of recording per cross-correlation
REFINE_SEARCH = 0.25   # s either side of the matcher's answer searched
REFINE_AGREE = 0.002   # s: windows this close to their median agree
REFINE_PEAK = 12.0     # a window's peak must stand this far above its noise


def refine_match(samples, sr, path, t, search=REFINE_SEARCH):
    """The film time of samples[0] to a fraction of a millisecond, near t.

    find_match_audio works on 16 ms feature steps, and its answer can be
    10 ms out - half a film frame, too coarse to line a picture up by. So
    the recording itself is cross-correlated with the film's own sound,
    window by window, phase-transform weighted (GCC-PHAT) so that a voice
    over the film counts for little. The windows that agree within
    REFINE_AGREE give the answer; None if fewer than two do, or not half
    of them (a quiet scene, a voice drowning the film), and the caller
    keeps t."""
    x = resample(samples, sr, SR) if sr != SR else np.asarray(samples, np.float32)
    n = int(REFINE_WINDOW * SR)
    if x.ndim != 1 or x.size < 2 * n:
        return None
    base = max(t - search, 0.0)
    span = (t + search) - base
    if span <= 0.0:
        return None
    pad_span = int(round(span * SR))
    ref = decode_audio(path, base, x.size / SR + span).astype(np.float64)
    found = []
    for i0 in range(0, x.size - n + 1, n):
        w = x[i0:i0 + n].astype(np.float64)
        seg = ref[i0:i0 + n + pad_span]
        if seg.size < n + pad_span:
            break
        size = 1 << int(np.ceil(np.log2(seg.size + n)))
        cross = np.fft.rfft(seg, size) * np.conj(np.fft.rfft(w, size))
        freqs = np.fft.rfftfreq(size, 1.0 / SR)
        cross[(freqs < 150) | (freqs > 6000)] = 0
        cc = np.fft.irfft(cross / (np.abs(cross) + 1e-12), size)[:seg.size - n + 1]
        k = int(np.argmax(cc))
        noise = np.median(np.abs(cc)) * 1.4826 + 1e-12
        if cc[k] / noise < REFINE_PEAK or k == 0 or k == cc.size - 1:
            continue
        a, b, c = cc[k - 1], cc[k], cc[k + 1]
        den = a - 2 * b + c
        d = float(np.clip(0.5 * (a - c) / den, -1.0, 1.0)) if abs(den) > 1e-12 else 0.0
        # this window is at film time base + (i0 + k + d) / SR
        found.append(base + (k + d) / SR)
    if len(found) < 2:
        return None
    found = np.array(found)
    agree = found[np.abs(found - np.median(found)) <= REFINE_AGREE]
    if agree.size < 2 or agree.size < found.size / 2:
        return None
    return float(np.median(agree))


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
    """prep_capture's result: capture features (L, N_BANDS), z-scored per
    band under the voice weights, and those per-frame weights (L,)."""

    __slots__ = ("feats", "weights")

    def __init__(self, feats, weights):
        self.feats = feats
        self.weights = weights

    @property
    def shape(self):
        return self.feats.shape

    def __len__(self):
        return len(self.feats)


def prep_capture(samples, sr):
    """Weighted feature block for a loopback recording (any sample rate).

    Resampled to the rate the file is decoded at first, so both sides go
    through identical FFT sizes and band edges: at 48 kHz the lowest bands
    covered different bins than at 16 kHz, a small mismatch in exactly the
    bands a film's score lives in.
    """
    bm = _band_mags(resample(samples, sr, SR), SR)
    w = voice_weights(bm)
    X = _shape(bm).astype(np.float64)
    sw = float(w.sum())
    X -= (w[:, None] * X).sum(axis=0) / sw
    X /= np.sqrt((w[:, None] * X * X).sum(axis=0) / sw) + 1e-6
    return CaptureFeatures(X, w)


_cache = collections.OrderedDict()
_cache_lock = threading.Lock()


def _file_features(path, seg0, seg1, centre=False):
    """features() of the file's audio over [seg0, seg1], cached: of its
    mix, or with `centre` of its centre channel alone (decode_presence) -
    the mix all the same where the track has no centre of its own or the
    centre is silent throughout.

    A weak match is retried with a longer recording over the same window,
    and decoding is most of a search's cost - a whole film takes tens of
    seconds - so the second and third look reuse the first one's decode.
    """
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        stamp = None
    key = (path, stamp, round(seg0, 3), round(seg1, 3)) + (("centre",) if centre else ())
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    if centre:
        mix, cen = decode_presence(path, seg0, seg1 - seg0)
        W = features(mix if cen is None else cen, SR)
    else:
        W = features(decode_audio(path, seg0, seg1 - seg0), SR)
    with _cache_lock:
        _cache[key] = W
        while len(_cache) > CACHE_CHUNKS:
            _cache.popitem(last=False)
    return W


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

Presence = collections.namedtuple(
    "Presence", "state shift ncc level_db loud_frac clear by centre mix",
    defaults=(None, None, None, None))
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
mix        the mix's own Look, likewise (None when quiet or silent)."""

Look = collections.namedtuple("Look", "ncc shift clear")
Look.__doc__ = "One sound of the film against the stream: best ncc, its shift, clear."


def _block_feats(x):
    """Band magnitudes of x and its features z-scored over the block (as
    _file_features makes them)."""
    bm = _band_mags(x, SR)
    X = _shape(bm)
    X -= X.mean(axis=0, keepdims=True)
    X /= (X.std(axis=0, keepdims=True) + 1e-6)
    return bm, X


class _FilmBlock:
    """One decoded stretch of a film: the mix's features z-scored over the
    block (as _file_features makes them), each frame's level in dB, and the
    centre's features alone (None where decode_presence found no centre)."""

    __slots__ = ("start", "feats", "level_db", "frames", "centre")

    def __init__(self, start, x, centre=None):
        bm, X = _block_feats(x)
        self.start = start
        self.feats = X
        self.level_db = 10.0 * np.log10((bm.astype(np.float64) ** 2).sum(axis=1) + 1e-20)
        self.frames = len(X)
        self.centre = None
        if centre is not None and centre.size == x.size:
            self.centre = _block_feats(centre)[1]


_blocks = collections.OrderedDict()
_blocks_lock = threading.Lock()
_typical = {}          # (path, stamp) -> the film's typical frame level, dB


def _block_key(path, start):
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        stamp = None
    return (path, stamp, round(start, 3))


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
            x = decode_audio(path, t, seconds)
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


def _capture_frames(n_samples, sr):
    """Number of feature frames prep_capture(samples, sr) produces."""
    n_rs = n_samples if sr == SR or n_samples == 0 else int(round(n_samples * SR / sr))
    win = int(round(WIN_S * SR))
    hop = int(round(HOP_S * SR))
    if n_rs < win + hop:
        raise MatchError("Audio clip too short to analyze.")
    return (n_rs - win) // hop + 1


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
    wide = (hi - lo) > 2 * PRESENCE_SEARCH + 1e-6
    if loud < PRESENCE_LOUD_FRAC:
        if not wide:
            return Presence("quiet", None, 0.0, level, loud)
        # Wide paused resume look: [at, at + L] may sit on a quiet pause
        # right after dialogue while loud sound sits elsewhere in the span.
        above = (block.level_db[i0 - s_lo:i0 + L + s_hi] > thresh).astype(np.int32)
        cs = np.concatenate(([0], np.cumsum(above)))
        max_loud = float((cs[L:] - cs[:-L]).max(initial=0)) / L
        if max_loud < PRESENCE_LOUD_FRAC:
            return Presence("quiet", None, 0.0, level, loud)
        loud = max_loud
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
    return Presence(_presence_state(mix, cen, heard, missing), best.shift, best.ncc,
                    level, loud, best.clear, by, cen, mix)


film_presence._accepts_feats = True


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
    d = 0.0
    if 0 < k < len(ncc) - 1:
        a, b, c = ncc[k - 1], ncc[k], ncc[k + 1]
        den = a - 2 * b + c
        if abs(den) > 1e-12:
            d = float(np.clip(0.5 * (a - c) / den, -1.0, 1.0))
    far = np.abs(np.arange(len(ncc)) - k) * HOP_S > PRESENCE_CLEAR_S
    clear = best - float(ncc[far].max()) if far.any() else 1.0
    return Look(best, (k + d - s_lo) * HOP_S, clear)


def find_match_audio(path, capture_feats, t0=None, t1=None, progress=None, centre=False):
    """Locate the recording inside `path`'s audio track.

    `capture_feats` is prep_capture's result (a plain (L, N_BANDS) feature
    array is also accepted and weighted uniformly). Returns
    (time_on_player_timeline, score, peak_z): peak_z is how far the peak
    stands above the combined score curve, score how far above the best
    competing peak (both in sigmas of that curve). Callers should treat
    the result as unreliable when score < SCORE_OK or peak_z < Z_OK.

    With `centre` the recording is looked for in the track's centre channel
    alone - the dialogue, which any two copies of a film share (see
    decode_presence) - wherever the track has one, and in its mix as ever
    where it has none. For a stream whose copy of the film has its music
    elsewhere: in the mix, a recording the music fills matches where the
    file has that music, not where the stream is.
    """
    C = np.asarray(getattr(capture_feats, "feats", capture_feats),
                   dtype=np.float64)
    w = getattr(capture_feats, "weights", None)
    progress = progress or (lambda msg: None)
    duration, _start = probe(path)
    t0 = 0.0 if t0 is None else max(0.0, min(t0, duration))
    t1 = duration if t1 is None else max(0.0, min(t1, duration))
    if t1 - t0 < 8.0:
        t0, t1 = max(0.0, t0 - 8.0), min(duration, t1 + 8.0)

    # A capture is only found where it fits entirely inside one chunk: a
    # chunk covers starts up to its end minus the capture's length, so the
    # next chunk has to begin at least that far back, or every boundary
    # hides a band no chunk can reach - and the search answers from
    # somewhere else entirely. A fixed 8 s left 10 s of every boundary of a
    # whole-film search blind to the 18 s retry listen, the one a first
    # sync applies even when weak. OVERLAP_S covers every listen the
    # controller makes, so its 6/12/18 s looks cut the same chunks and
    # reuse one decode (_file_features); only a longer capture widens it
    # (to at most half a chunk, so the scan always moves on).
    overlap = min(max(OVERLAP_S, len(C) * HOP_S + 1.0), 0.5 * CHUNK_S)

    cands = []  # (time, peak z, best z more than RUNNER_EXCL away) per chunk
    seg0 = t0
    while seg0 < t1:
        seg1 = min(seg0 + CHUNK_S, t1)
        if seg1 == t1 and seg1 - seg0 < CHUNK_S and t1 - t0 > CHUNK_S:
            seg0 = max(t0, t1 - CHUNK_S)
        if seg1 - seg0 >= 4.0:
            progress(f"Listening through {int(seg0) // 60}:{int(seg0) % 60:02d}"
                     f" - {int(seg1) // 60}:{int(seg1) % 60:02d}...")
            W = _file_features(path, seg0, seg1, centre)
            try:
                scores = _score_curve(W, C, w)
            except MatchError:
                break
            i = int(np.argmax(scores))
            lo, hi = max(0, i - RUNNER_EXCL), i + RUNNER_EXCL + 1
            rest = np.concatenate([scores[:lo], scores[hi:]])
            runner = float(rest.max()) if rest.size else float(scores.min())
            # parabolic interpolation for sub-hop timing
            d = 0.0
            if 0 < i < len(scores) - 1:
                a, b, c = scores[i - 1], scores[i], scores[i + 1]
                denom = a - 2 * b + c
                if abs(denom) > 1e-12:
                    d = float(np.clip(0.5 * (a - c) / denom, -1.0, 1.0))
            cands.append((seg0 + (i + d) * HOP_S, float(scores[i]), runner))
        if seg1 >= t1:
            break
        seg0 = seg1 - overlap
    if not cands:
        raise MatchError("Audio scan produced no candidates.")
    best = max(cands, key=lambda c: c[1])
    t_match, z, runner = best
    for c in cands:  # other chunks compete too (their own peak, unless it
        if c is not best:  # is this same moment seen from the overlap)
            far = abs(c[0] - t_match) > RUNNER_EXCL * HOP_S
            runner = max(runner, c[1] if far else c[2])
    return t_match, z - runner, z
