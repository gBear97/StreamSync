"""End-to-end check of the audio matcher.

Renders 3 minutes of film-like audio (random note segments plus
envelope-modulated noise -- rich temporal structure, like music and
effects), AAC-encodes it, simulates a loopback capture at a known moment
with louder 'commentary' noise mixed over it, and checks that
find_match_audio recovers the timestamp. Also covers:

- a capture recorded at 48 kHz (the loopback rate) against the 16 kHz
  file path;
- the same film remuxed with container timestamps starting at 5 s and at
  600 s (.m2ts-style), which once shifted every match by the start time;
- a quiet scene inside a loud search window, where uncentered scoring once
  pushed the right answer under the trust gates;
- an 18 s capture swept across a chunk boundary of a whole-film search,
  which once hid a 10 s band before every boundary, the retry ladder's
  6/12/18 s looks reusing one decode, and a 25 s capture, which widens
  the overlap to fit;
- the same ladder over a film nearly 3 h and one 4 h long (decoding
  stubbed), whose retries once decoded the whole film again because the
  decode cache was a chunk short;
- a DTS track, decoded from its core alone, and a DTS stream with no
  core, which has to fall back to a full decode.

bench_audio.py measures real-world accuracy; this only guards regressions.
"""

import os
import queue
import subprocess
import tempfile
import types
import wave

import numpy as np
import imageio_ffmpeg

import audio_matcher
import controller
import matcher

TRUTH = 97.4
CAPTURE_S = 6.0
SR = 16000
DUR = 180.0


def render_clip(path):
    rng = np.random.default_rng(3)
    n = int(DUR * SR)
    x = np.zeros(n, dtype=np.float64)

    # "music": two random tones per quarter-second segment
    seg = int(0.25 * SR)
    tt = np.arange(seg) / SR
    ramp = np.minimum(1.0, np.minimum(np.arange(seg), np.arange(seg)[::-1]) / (0.01 * SR))
    for s in range(n // seg):
        freqs = np.exp(rng.uniform(np.log(120.0), np.log(5500.0), size=2))
        tone = sum(np.sin(2 * np.pi * f * tt) for f in freqs)
        x[s * seg:(s + 1) * seg] += 0.35 * tone * ramp

    # "effects": noise with a randomly varying loudness envelope
    env_pts = rng.uniform(0.0, 1.0, size=int(DUR * 20)) ** 2
    env = np.interp(np.arange(n), np.linspace(0, n, env_pts.size), env_pts)
    x += 0.4 * rng.standard_normal(n) * env

    x *= 0.7 / np.abs(x).max()
    wav = path + ".wav"
    with wave.open(wav, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(SR)
        f.writeframes((x * 32767).astype(np.int16).tobytes())
    subprocess.run([
        imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-y",
        "-i", wav, "-c:a", "aac", "-b:a", "128k", path,
    ], check=True, capture_output=True)
    os.remove(wav)


def main():
    with tempfile.TemporaryDirectory() as tmp:
        _run_all(tmp)


def _run_all(tmp):
    clip = os.path.join(tmp, "clip.m4a")
    print("rendering synthetic film-audio clip...")
    render_clip(clip)
    _, start = matcher.probe(clip)

    # simulate the loopback capture: film audio + louder 'commentary' noise
    x = audio_matcher.decode_audio(clip, start + TRUTH, CAPTURE_S)
    rng = np.random.default_rng(7)
    noise = np.convolve(rng.standard_normal(x.size), np.hamming(65), "same")
    noise *= 1.2 * np.sqrt((x * x).mean()) / (np.sqrt((noise * noise).mean()) + 1e-12)
    feats = audio_matcher.prep_capture(x + noise.astype(np.float32), audio_matcher.SR)

    cases = {
        "narrow window": (TRUTH - 30, TRUTH + 30),
        "whole file": (None, None),
    }
    for label, (a, b) in cases.items():
        t, score, z = audio_matcher.find_match_audio(
            clip, feats, a, b, progress=lambda m: print("   ", m))
        err = abs(t - TRUTH)
        print(f"{label}: matched {t:.3f}s (truth {TRUTH}s, "
              f"err {err * 1000:.0f} ms, score {score:.3f}, z {z:.1f})")
        assert err < 0.12, f"match error too large: {err:.3f}s"
        assert score >= audio_matcher.SCORE_OK, f"score too low: {score:.3f}"
        assert z >= audio_matcher.Z_OK, f"peak z too low: {z:.1f}"
    # the loopback records at 48 kHz, not the file path's 16 kHz
    x48 = audio_matcher.resample(x + noise.astype(np.float32), audio_matcher.SR, 48000)
    t, score, z = audio_matcher.find_match_audio(
        clip, audio_matcher.prep_capture(x48, 48000), TRUTH - 30, TRUTH + 30)
    print(f"48 kHz capture: matched {t:.3f}s (err {abs(t - TRUTH) * 1000:.0f} ms, "
          f"score {score:.3f}, z {z:.1f})")
    assert abs(t - TRUTH) < 0.12 and score >= audio_matcher.SCORE_OK

    # container timestamps that do not start at zero
    for name, off in (("offset5.mp4", 5), ("offset600.mkv", 600)):
        shifted = os.path.join(tmp, name)
        subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-y",
                        "-i", clip, "-c", "copy", "-output_ts_offset", str(off),
                        shifted], check=True, capture_output=True)
        t, score, z = audio_matcher.find_match_audio(shifted, feats,
                                                     TRUTH - 30, TRUTH + 30)
        err = abs(t - TRUTH)
        print(f"{name}: start {matcher.probe(shifted)[1]:.2f}s, matched {t:.3f}s "
              f"(err {err * 1000:.0f} ms)")
        # AAC priming puts the container start ~64 ms before the audio
        assert err < 0.12, f"{name}: start time mishandled, err {err:.3f}s"

    other_soundtracks(tmp, clip, feats)

    # refine_match: the matcher's answer made exact, from the recording
    # itself - a 48 kHz loopback with a louder voice over it
    rec = audio_matcher.decode_audio(clip, start + TRUTH, CAPTURE_S)
    voice = np.convolve(rng.standard_normal(rec.size), np.hamming(65), "same")
    voice *= 1.2 * np.sqrt((rec * rec).mean()) / (np.sqrt((voice * voice).mean()) + 1e-12)
    rec48 = audio_matcher.resample(rec + voice.astype(np.float32), audio_matcher.SR, 48000)
    for off in (0.011, -0.007, 0.0):
        fine = audio_matcher.refine_match(rec48, 48000, clip, TRUTH + off)
        err = None if fine is None else (fine - TRUTH) * 1000
        print(f"refine from {off * 1000:+.0f} ms out: "
              + ("nothing" if fine is None else f"{err:+.2f} ms"))
        assert fine is not None and abs(err) < 0.5, f"refined to {err} ms"
    noise_only = rng.standard_normal(rec48.size).astype(np.float32)
    assert audio_matcher.refine_match(noise_only, 48000, clip, TRUTH) is None, \
        "a recording with no film in it was refined"
    assert audio_matcher.refine_match(rec48[:48000], 48000, clip, TRUTH) is None, \
        "one second is too little to refine"
    print("refine: within half a millisecond; nothing from noise or too little")

    presence(tmp, clip)
    waveform(tmp)
    by_ear(tmp)
    centre(tmp)
    survey(tmp)
    quiet_scene(tmp)
    dts_core(tmp, clip, feats)
    chunk_boundary(clip)
    long_film_retries()
    offsets(tmp, clip)
    traps(tmp)
    film_kept(clip)
    other_speeds(clip)
    regressions(tmp, clip)
    print("AUDIO MATCHER TEST PASSED")


def presence(tmp, clip):
    """film_presence, the look Pause with the stream takes several times a
    second: heard where the stream carries the film (with how far off the
    film placed it), not heard over noise or silence, and "quiet" where the
    film's own track has nothing to hear."""
    rng = np.random.default_rng(11)
    at = 61.3
    look = audio_matcher.decode_audio(clip, at, 2.0)[:int(0.6 * SR)]   # it decodes 1 s or more
    voice = np.convolve(rng.standard_normal(look.size), np.hamming(65), "same")
    voice *= 0.5 * np.sqrt((look * look).mean()) / (np.sqrt((voice * voice).mean()) + 1e-12)
    stream = audio_matcher.resample(look + voice.astype(np.float32), SR, 48000)
    for placed, want in ((at, 0.0), (at - 0.25, 0.25), (at + 0.3, -0.3)):
        p = audio_matcher.film_presence(clip, stream, 48000, placed)
        print(f"presence, film placed {want:+.2f} s off: {p.state}, shift {p.shift:+.3f} s, "
              f"ncc {p.ncc:.2f}, clear {p.clear:.2f}")
        assert p.state == "heard" and abs(p.shift - want) < 0.03, p
        # the film's sound makes one sharp peak, standing clear of the rest
        assert p.clear >= 0.3, p
    noise = (0.1 * rng.standard_normal(stream.size)).astype(np.float32)
    p = audio_matcher.film_presence(clip, noise, 48000, at)
    assert p.state != "heard", f"noise was heard as the film: {p}"
    assert p.clear < 0.3, f"noise stood clear as the film does: {p}"
    p = audio_matcher.film_presence(clip, np.zeros_like(stream), 48000, at)
    assert p.state == "missing", f"digital silence: {p}"
    # a film with a silent stretch: nothing to listen for there
    x = np.zeros(int(40 * SR))
    x[:] = 0.3 * rng.standard_normal(x.size)
    x[int(15 * SR):int(25 * SR)] = 0.0
    wav = os.path.join(tmp, "gap.wav")
    with wave.open(wav, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(SR)
        f.writeframes((x * 32767).astype(np.int16).tobytes())
    p = audio_matcher.film_presence(wav, noise, 48000, 19.0)
    assert p.state == "quiet", f"the film's silent stretch was judged: {p}"
    # ...and a stream silent there has not stopped; one silent elsewhere has
    silent = audio_matcher.film_silent
    assert silent(wav, 17.0, 18.0) and silent(wav, 15.0, 15.3) and silent(wav, 24.0, 25.0)
    assert not silent(wav, 12.0, 12.3) and not silent(wav, 14.5, 16.0) and not silent(wav, 24.0, 25.5)
    print("presence: heard and placed within 30 ms, standing clear; noise not heard "
          "nor clear; silence missing; a silent stretch of film quiet")


def waveform(tmp):
    """The waveform's side of a look (Presence.wave): it hears the film through
    a voice its features lose it under, to a few microseconds, in mono and
    stereo alike; it hears no film in a voice alone, playing or paused, nor
    where the stream's copy has another waveform."""
    sr = 48000
    rng = np.random.default_rng(31)
    n = int(60 * sr)
    left = 0.35 * _music(rng, n, sr) + 0.45 * _speech(rng, n, sr) + 0.03 * rng.standard_normal(n)
    right = left + 0.1 * _music(rng, n, sr)
    film = os.path.join(tmp, "wave.m4a")
    _write_film(film, [left, right], sr)
    voice = _speech(np.random.default_rng(32), n, sr) + 0.06 * np.random.default_rng(33).standard_normal(n)
    own = np.stack([left, right], axis=1)

    def db(x):
        return 20 * np.log10(np.sqrt((x * x).mean()))
    voice *= 10 ** ((db(own.mean(1)) + 12 - db(voice)) / 20)     # 12 dB over the film
    both = (own + voice[:, None]).astype(np.float32)
    alone = np.repeat(voice[:, None], 2, 1).astype(np.float32)

    def looks(stream, ats=np.arange(3.0, 48.0, 0.37), off=0.0, **kw):
        out = []
        for at in ats:
            i = int(round(at * sr))
            out.append(audio_matcher.film_presence(film, stream[i:i + int(0.6 * sr)], sr, i / sr - off, **kw))
        return [p for p in out if p.state != "quiet"]

    def heard(ps, off, clear=1.0, least=controller.WATCH_WAVE_Z):
        """Share of looks that hear the film at `off`: every other place
        stands `clear` times as high at most."""
        return sum(p.wave.z >= least and abs(p.wave.shift - off) < 1e-4
                   and p.wave.next <= clear * p.wave.z for p in ps) / len(ps)

    # the look's own arithmetic is the plain matched filter's
    block = audio_matcher.film_block(film, 0.0)
    c = audio_matcher.prep_capture(both[int(20.3 * sr):int(20.9 * sr)], sr).wave()
    for a, count in ((-128, 51 * 256), (300 * 256 - 128, 51 * 256), (100 * 256 - 128, 288 * 256)):
        end = a + count + c.size - 1
        ref = np.pad(block.wave[max(a, 0):end].astype(np.float32), (max(-a, 0), 0))
        got, want = block.matched(c, a, count), audio_matcher._matched(c, ref)
        assert got.shape == want.shape and np.abs(got - want).max() < 0.02 * max(want.max(), 10.0), \
            (a, count, np.abs(got - want).max(), want.max())

    # under a voice 12 dB louder than the film: mono, equal channels, stereo,
    # and a microphone in one channel only
    forms = {"mono": both.mean(1), "equal channels": np.repeat(both.mean(1)[:, None], 2, 1), "stereo": both,
             "voice in one channel": (own + np.stack([2 * voice, 0 * voice], 1)).astype(np.float32)}
    for name, stream in forms.items():
        ps = looks(stream, off=0.0123)
        plain = sum(p.state == "heard" for p in ps) / len(ps)
        # (at the place it is known to be, any height will do: WATCH_WAVE_SAME)
        there, sure = heard(ps, 0.0123, least=0.0), heard(ps, 0.0123)
        print(f"waveform, {name}, voice 12 dB over the film: best at its place, to 0.1 ms, on "
              f"{there:.0%} of looks, for certain on {sure:.0%} (its features heard it on {plain:.0%})")
        assert there >= 0.97 and sure >= 0.88 and plain < 0.93, (name, there, sure, plain)
        if name == "mono":
            mono = ps
        elif name != "voice in one channel":
            assert all(abs(p.wave.z - q.wave.z) < 1e-3 * q.wave.z and abs(p.ncc - q.ncc) < 1e-4
                       for p, q in zip(ps, mono)), name
    # ...and paused, reaching for a stream that is back 1.4 s from where it stopped
    wide = dict(ats=np.arange(3.0, 48.0, 1.9), lo=-2.6, hi=2.0, centre=False)
    back = heard(looks(both, off=1.4, **wide), 1.4, controller.WATCH_WAVE_CLEAR)
    assert back >= 0.8, back
    # a voice alone, playing or paused, up to the reach a skip is looked for in
    ps = looks(alone)
    late = looks(alone, **wide) + looks(alone, ats=np.arange(28.0, 32.0, 0.9), lo=-0.5, hi=27.5, centre=False)
    top, far = max(p.wave.z for p in ps), max(p.wave.z for p in late)
    assert top < controller.WATCH_WAVE_Z and far < controller.WATCH_SKIP_Z, (top, far)

    # the film's spectra with another waveform: every 64 ms tile of the stream
    # at a phase of its own. The features hear it as well as before
    m = 3072
    win = np.sqrt(np.hanning(m + 1)[:-1])
    pad = np.pad(both.mean(1), (m, m))
    X = np.fft.rfft(np.lib.stride_tricks.sliding_window_view(pad, m)[::m // 2] * win, axis=1)
    y = np.fft.irfft(X * np.exp(2j * np.pi * rng.random(X.shape)), m, axis=1) * win
    other = np.zeros(pad.size + m)
    for k, piece in enumerate(y):
        other[k * m // 2:k * m // 2 + m] += piece
    qs = looks(other[m:m + n].astype(np.float32))
    share = sum(p.state == "heard" for p in qs) / len(qs)
    assert heard(qs, 0.0) == 0.0 and share > 0.5, (heard(qs, 0.0), share)
    print(f"waveform: a return 1.4 s off found by {back:.0%} of looks; a voice alone stands at {top:.1f} at most, "
          f"{far:.1f} over 28 s; another waveform with the film's spectra is left to the features ({share:.0%} heard)")


class _Ear:
    """A stream's sound as the loopback gives it, and a film that plays: what
    the controller's own steps need to run on real sound, on a clock of their
    own. The stream carries the film's time `at(t)` at t."""

    def __init__(self, film, sound, sr, start):
        self.sound, self.sr, self.now = sound, sr, start
        self.line, self.playing, self.gen, self.moved = 0.0, True, 0, []   # film time = line + clock
        ctl = self.ctl = controller.SyncController(queue.Queue(), self, monitor_factory=lambda name: self)
        ctl._now, ctl._spawn, ctl.video_path = lambda: self.now, lambda fn, *a: None, film
        ctl._lined_up, ctl._stream_heard = (film, self), (film, start, start)
        self.watch, self.track = ctl.watch_state(), ctl.track_state()

    # the monitor
    def capture_span(self, seconds, start=None, timeout=None, allow_silence=False, stereo=False):
        i, n = int(round((self.now - seconds) * self.sr)), int(round(seconds * self.sr))
        return self.sound[i:i + n], self.sr, i / self.sr, i

    # the player
    def epoch(self):
        return self.gen

    def is_playing(self):
        return self.playing

    def clock(self):
        return (self.line + self.now, self.now) if self.playing else None

    def time(self):
        return self.line + self.now

    def pause(self):
        self.playing, self.gen = False, self.gen + 1

    def sync_seek(self, where, t0, offset, waiting=None, epoch=None):
        self.line, self.playing, self.gen = where - t0 + offset, True, self.gen + 1
        self.moved.append((round(self.now, 1), round(self.line, 4)))
        return True

    def ease(self, target, at, epoch):
        return self.sync_seek(target, at, 0.0)

    def run(self, until):
        """The watcher's looks and the tracker's, each in its turn."""
        track_at = self.now
        while self.now < until:
            wait = self.ctl.watch_step(self.watch)
            if self.now >= track_at:
                track_at = self.now + self.ctl.track_step(self.track)
            self.now += wait


def by_ear(tmp):
    """The controller's own steps on real looks at a film whose music is made
    of samples: a drum loop that repeats to the sample every 0.31 s, under
    chords that change. The stream falls 0.55 s behind (a browser's hiccup),
    or the film does (its player froze): one beat away the film's sound stands
    as high as a voice leaves it at its own place, and the film played on
    there for as long as the music did."""
    sr = 16000
    rng = np.random.default_rng(41)
    n, beat = int(70 * sr), int(0.31 * sr)
    t = np.arange(beat) / sr
    hit = np.sin(2 * np.pi * 60 * t) * np.exp(-t / 0.05)
    hit[:800] += 0.6 * rng.standard_normal(800) * np.exp(-np.arange(800) / 160)
    hit[beat // 2:beat // 2 + 400] += 0.5 * rng.standard_normal(400) * np.exp(-np.arange(400) / 80)
    chords = 0.25 * _music(rng, n, sr) + 0.004 * rng.standard_normal(n)
    bare = np.zeros(n)                          # from 50 s on, the loop by itself
    bare[int(50 * sr):] = 1.0
    ring = sum(np.sin(2 * np.pi * round(f * 0.31) / 0.31 * t) for f in (220, 277, 330, 440))
    x = 0.5 * np.tile(hit, n // beat + 1)[:n] + (1 - bare) * chords + 0.05 * bare * np.tile(ring, n // beat + 1)[:n]
    film = os.path.join(tmp, "beat.wav")
    _write_wav(film, [x], sr)
    late = int(0.55 * sr)

    def stream(gap_at):
        i = int(gap_at * sr)
        return np.concatenate([x[:i], np.zeros(late), x[i:]])[:n].astype(np.float32)
    # the trap is there: a look 0.55 s off its place finds the beat, high and alone
    p = [audio_matcher.film_presence(film, stream(10.0)[int(a * sr):int((a + 0.6) * sr)], sr, a)
         for a in np.arange(11.0, 20.0, 0.31)]
    fooled = sum(q.wave.z >= controller.WATCH_WAVE_Z for q in p)
    assert fooled > len(p) / 2, "this film's beat fools nothing"
    # the stream 0.55 s later from 22 s on
    ear = _Ear(film, stream(22.0), sr, 10.0)
    ear.run(26.0)
    assert ear.playing and abs(ear.line + 0.55) < 0.02, \
        f"3.5 s after its stream fell 0.55 s behind, the film is {ear.line + 0.55:+.3f} s off ({ear.moved})"
    ear.run(45.0)
    assert ear.playing and abs(ear.line + 0.55) < 0.02 and len(ear.moved) <= 2, ear.moved
    # the film 0.55 s behind from 22 s on
    ear = _Ear(film, x.astype(np.float32), sr, 10.0)
    ear.run(22.0)
    assert ear.playing and not ear.moved, ear.moved
    ear.line -= 0.55
    ear.run(26.0)
    assert ear.playing and abs(ear.line) < 0.02, f"4 s after it froze the film is {ear.line:+.3f} s off ({ear.moved})"
    # in step all along, the bare loop included: nothing there to miss
    ear = _Ear(film, x.astype(np.float32), sr, 10.0)
    ear.run(66.0)
    assert ear.playing and not ear.moved and ear.gen == 0, "a film in step was paused in a bare drum loop"
    print(f"by ear: {fooled} of {len(p)} looks one beat off find the film's drums; a stream or a film that falls "
          f"0.55 s behind is put right within 4 s all the same")


def other_soundtracks(tmp, clip, feats):
    """A copy with a dub first: left to itself ffmpeg gives the dub, and the
    stream's recording is not in it. Told which soundtrack to listen to, the
    search, the looks and the refinement all hear that one."""
    ff = [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-y"]
    dub, dubbed = os.path.join(tmp, "dub.m4a"), os.path.join(tmp, "dubbed.mkv")
    subprocess.run([*ff, "-i", clip, "-af", "areverse", dub], check=True, capture_output=True)
    subprocess.run([*ff, "-i", dub, "-i", clip, "-map", "0:a", "-map", "1:a", "-c", "copy",
                    "-disposition:a:0", "default", "-disposition:a:1", "0", dubbed],
                   check=True, capture_output=True)
    am = audio_matcher
    assert am.soundtracks(dubbed) == 2 and am.soundtracks(clip) == 1
    assert am.soundtrack(dubbed) is None

    def look():
        t, score, z = am.find_match_audio(dubbed, feats)
        return abs(t - TRUTH) < 0.12 and score >= am.SCORE_OK and z >= am.Z_OK
    assert not look(), "the dub passed for the stream's soundtrack"
    dub = am.film_block(dubbed, 0.0).level_db
    try:
        am.listen_to(dubbed, 1)
        assert look(), "the right soundtrack was not found in"
        assert not np.array_equal(am.film_block(dubbed, 0.0).level_db, dub), "the dub's block"
        am.listen_to(dubbed, 0)
        assert not look()
    finally:
        am.listen_to(dubbed, None)
    assert np.array_equal(am.film_block(dubbed, 0.0).level_db, dub)
    # ffmpeg's own pick is known by its sound, so it is not searched twice; and a
    # watch party's comparison goes by that pick, whatever is listened to
    assert am.is_heard(dubbed, 0) and not am.is_heard(dubbed, 1)
    first = am.decode_audio(dubbed, 30.0, 5.0)
    am.listen_to(dubbed, 1)
    try:
        assert am.is_heard(dubbed, 1) and not am.is_heard(dubbed, 0)
        assert np.array_equal(am.decode_audio(dubbed, 30.0, 5.0), first)
        assert not np.array_equal(am.decode_audio(dubbed, 30.0, 5.0,
                                                  track=am.soundtrack(dubbed)), first)
    finally:
        am.listen_to(dubbed, None)
    print("soundtracks: a dub first in the file, the stream's found in the second")


def _write_film(path, chans, sr):
    """The channels as an AAC file, by way of a wav."""
    wav = path + ".wav"
    _write_wav(wav, chans, sr)
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-y", "-i", wav,
                    "-c:a", "aac", "-b:a", "160k", path], check=True, capture_output=True)
    os.remove(wav)


def _speech(rng, n, sr):
    """Speech-like sound: syllables of a voiced harmonic stack at a random
    pitch with a breath of band noise, words and pauses between them."""
    x = np.zeros(n)
    i = 0
    while i < n:
        i += int(rng.uniform(0.05, 0.3) * sr) if rng.random() < 0.8 else int(rng.uniform(0.5, 1.5) * sr)
        m = int(rng.uniform(0.15, 0.4) * sr)
        if i + m > n:
            break
        t = np.arange(m) / sr
        f0 = rng.uniform(100.0, 220.0)
        tone = sum(np.sin(2 * np.pi * f0 * h * t + rng.uniform(0, 6.3)) / h
                   for h in range(1, int(3000.0 / f0)))
        breath = np.convolve(rng.standard_normal(m), np.hanning(9), "same") * 0.3
        env = np.sin(np.pi * np.arange(m) / m) ** 0.7
        x[i:i + m] += (tone + breath) * env
        i += m
    return x / (np.abs(x).max() + 1e-12)


def _music(rng, n, sr):
    """Music-like sound: two random tones every quarter second, as render_clip."""
    x = np.zeros(n)
    seg = int(0.25 * sr)
    tt = np.arange(seg) / sr
    ramp = np.minimum(1.0, np.minimum(np.arange(seg), np.arange(seg)[::-1]) / (0.01 * sr))
    for s in range(n // seg):
        for f in np.exp(rng.uniform(np.log(120.0), np.log(5500.0), size=2)):
            x[s * seg:(s + 1) * seg] += np.sin(2 * np.pi * f * tt) * ramp
    return x / (np.abs(x).max() + 1e-12)


def _write_wav(path, chans, sr):
    x = np.stack(chans, axis=1)
    with wave.open(path, "wb") as f:
        f.setnchannels(x.shape[1])
        f.setsampwidth(2)
        f.setframerate(sr)
        f.writeframes((np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes())


def centre(tmp):
    """A 5.1 film is heard by its centre where the stream's copy has its
    music elsewhere: dialogue in the centre, music in front left and right,
    and a stream that carries the same dialogue over the music moved 7 s.
    decode_presence gives the mix exactly as decode_audio does, and the
    centre on its own; a stereo or mono file has no centre to give."""
    sr = 48000
    rng = np.random.default_rng(21)
    n = int(90 * sr)
    talk, music, amb = _speech(rng, n, sr), _music(rng, n, sr), rng.standard_normal(n)
    FL = 0.35 * music + 0.02 * amb
    FR = 0.35 * np.roll(music, int(0.013 * sr)) + 0.02 * np.roll(amb, 97)
    FC = 0.5 * talk
    SL, SR_ = 0.05 * np.roll(amb, 1013), 0.05 * np.roll(amb, 2029)
    wav = os.path.join(tmp, "six.wav")
    _write_wav(wav, [FL, FR, FC, np.zeros(n), SL, SR_], sr)
    film = os.path.join(tmp, "six.mkv")
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    subprocess.run([ff, "-hide_banner", "-y", "-i", wav, "-af", "aformat=channel_layouts=5.1(side)",
                    "-c:a", "flac", film], check=True, capture_output=True)
    stereo, mono = os.path.join(tmp, "two.mkv"), os.path.join(tmp, "one.mkv")
    for out, ac in ((stereo, "2"), (mono, "1")):
        subprocess.run([ff, "-hide_banner", "-y", "-i", film, "-ac", ac, "-c:a", "flac", out],
                       check=True, capture_output=True)
    os.remove(wav)

    mix, cen = audio_matcher.decode_presence(film, 20.0, 30.0)
    assert np.array_equal(mix, audio_matcher.decode_audio(film, 20.0, 30.0)), \
        "decode_presence's mix differs from decode_audio's"
    want = audio_matcher.resample(FC[20 * sr:50 * sr], sr, SR)
    k = min(want.size, cen.size)
    r = float(np.corrcoef(cen[:k], want[:k])[0, 1])
    r_mix = float(np.corrcoef(cen[:k], mix[:k])[0, 1])
    print(f"centre: decoded centre against the film's FC r {r:.3f}, against the mix {r_mix:.3f}")
    assert r > 0.99 and r_mix < 0.9, (r, r_mix)
    # a lossy 5.1 track whose centre is empty decodes it to faint dither: no centre either
    hollow_wav, hollow = os.path.join(tmp, "hollow.wav"), os.path.join(tmp, "hollow.ac3")
    _write_wav(hollow_wav, [FL, FR, np.zeros(n), np.zeros(n), SL, SR_], sr)
    subprocess.run([ff, "-hide_banner", "-y", "-i", hollow_wav, "-af",
                    "aformat=channel_layouts=5.1(side)", "-c:a", "ac3", "-b:a", "448k", hollow],
                   check=True, capture_output=True)
    os.remove(hollow_wav)
    for path in (stereo, mono, hollow):
        m, c = audio_matcher.decode_presence(path, 20.0, 30.0)
        assert c is None, f"{os.path.basename(path)} gave a centre"
        assert np.array_equal(m, audio_matcher.decode_audio(path, 20.0, 30.0))
    # a track the two-way decode can't give is decoded as before, the mix alone
    real_both = audio_matcher._decode_both
    audio_matcher._decode_both = lambda *a: np.zeros((0, 2), np.float32)
    try:
        m, c = audio_matcher.decode_presence(film, 20.0, 30.0)
    finally:
        audio_matcher._decode_both = real_both
    assert c is None and np.array_equal(m, mix), "no fallback to the mix alone"

    # the stream: the film's dialogue as it is, its music 7 s later
    moved = np.roll(music, int(7.0 * sr))
    stream_full = FC + 0.707 * 0.35 * (moved + np.roll(moved, int(0.013 * sr)))
    same_full = FC + 0.707 * (FL + FR) + 0.5 * (SL + SR_)
    # syllables to listen at: 0.6 s looks whose centre has speech
    looks, t = [], 15.0
    while len(looks) < 12 and t < 80.0:
        seg = talk[int(t * sr):int((t + 0.6) * sr)]
        if np.mean(np.abs(seg) > 0.05) > 0.5:
            looks.append(t)
            t += 1.3
        t += 0.1
    assert len(looks) >= 8, looks
    got = {"centre": 0, "mix": 0}
    heard_51 = heard_two = 0
    ncc_51, ncc_two = [], []
    for at in looks:
        cap = stream_full[int(at * sr):int((at + 0.6) * sr)].astype(np.float32)
        p = audio_matcher.film_presence(film, cap, sr, at)
        q = audio_matcher.film_presence(stereo, cap, sr, at)
        got[p.by] += 1
        heard_51 += p.state == "heard"
        heard_two += q.state == "heard"
        ncc_51.append(p.ncc)
        ncc_two.append(q.ncc)
        assert p.centre is not None and q.centre is None and q.by == "mix", (p, q)
        assert p.ncc >= q.ncc - 0.02, (p, q)
        if p.state == "heard":
            assert abs(p.shift) < 0.03, p
    m51, m2 = float(np.median(ncc_51)), float(np.median(ncc_two))
    print(f"centre: music moved 7 s - the 5.1 file heard {heard_51} of {len(looks)} looks "
          f"(by centre {got['centre']}, mix {got['mix']}; median ncc {m51:.2f}), "
          f"its stereo copy {heard_two} (median ncc {m2:.2f})")
    assert heard_51 >= len(looks) - 1 and got["centre"] >= len(looks) - 2, (heard_51, got)
    assert heard_two < heard_51 and m51 - m2 > 0.15, (heard_two, m51, m2)
    # ...and the watcher, shown such looks, listens to the centre from then on
    # - though the waveform hears the dialogue they share in the mix as well,
    # and puts both files where the film is
    ctl = controller.SyncController(queue.Queue(), types.SimpleNamespace())
    ctl.video_path = film
    caps = [(at, stream_full[int(at * sr):int((at + 0.6) * sr)].astype(np.float32)) for at in looks]
    shown = [audio_matcher.film_presence(film, cap, sr, at) for at, cap in caps]
    assert all(p.wave.z >= controller.WATCH_WAVE_Z and abs(p.wave.shift) < 0.0002 for p in shown), shown
    for i in range(controller.WATCH_CENTRE_LOOKS):
        ctl._centre_look(shown[i % len(shown)], controller.WATCH_RULES["balanced"])
    assert ctl._centre_on(), "a copy with its music elsewhere was never noticed"
    # a search for that stream (find_match_audio, as a wide search asks): by
    # the mix's features alone its 4 s are found where the file has the music
    # they carry, 7 s from where the stream is, and trusted there; in the
    # centre, where the stream is. By the waveform the mix finds the stream
    # as well: its dialogue lines up to the sample there. A stereo copy has no
    # centre to look in: the mix, as ever
    spots = (30.0, 37.5, 45.0, 52.5)

    def ok(score, z):
        return score >= audio_matcher.SCORE_OK and z >= audio_matcher.Z_OK
    for at in spots:
        feats = audio_matcher.prep_capture(
            stream_full[int(at * sr):int((at + 4.0) * sr)].astype(np.float32), sr)
        lo, hi = at - 25.0, at + 33.0
        alone = audio_matcher.CaptureFeatures(feats._bands, feats.weights)
        t, score, z = audio_matcher.find_match_audio(film, alone, lo, hi)
        assert abs(t - (at - 7.0)) < 0.05 and ok(score, z), \
            f"at {at}: the mix was to find the moved music, trusted: {t - at:+.2f} s, {score:.1f}, {z:.1f}"
        t, score, z = audio_matcher.find_match_audio(film, alone, lo, hi, centre=True)
        assert abs(t - at) < 0.02 and ok(score, z), \
            f"at {at}: the centre's features did not find the stream: {t - at:+.2f} s, {score:.1f}, {z:.1f}"
        t, score, z = audio_matcher.find_match_audio(film, feats, lo, hi)
        assert abs(t - at) < 0.001 and ok(score, z), \
            f"at {at}: the mix's waveform did not find the stream: {t - at:+.2f} s, {score:.1f}, {z:.1f}"
        t, score, z = audio_matcher.find_match_audio(film, feats, lo, hi, centre=True)
        assert abs(t - at) < 0.02 and ok(score, z), \
            f"at {at}: the centre did not find the stream: {t - at:+.2f} s, {score:.1f}, {z:.1f}"
        t2, score2, z2 = audio_matcher.find_match_audio(stereo, feats, lo, hi, centre=True)
        assert (t2, score2, z2) == audio_matcher.find_match_audio(stereo, feats, lo, hi), \
            "a stereo film searched by its centre was not searched by its mix"
        assert abs(t2 - at) < 0.001 and ok(score2, z2), (t2 - at, score2, z2)
    print(f"centre: a search finds the stream by the film's centre at all {len(spots)} places, "
          f"and by its mix's waveform, where the mix's features find the music 7 s away; "
          f"a stereo copy is searched by its mix")
    # where the stream's copy is the file's own, the mix answers as well as ever
    p = audio_matcher.film_presence(film, same_full[int(looks[0] * sr):int((looks[0] + 0.6) * sr)]
                                    .astype(np.float32), sr, looks[0])
    assert p.state == "heard" and p.ncc > 0.7 and abs(p.shift) < 0.03, p
    noise = (0.1 * rng.standard_normal(int(0.6 * sr))).astype(np.float32)
    p = audio_matcher.film_presence(film, noise, sr, looks[0])
    assert p.state != "heard" and p.clear < 0.3, f"noise was heard as the film: {p}"
    # centre=False: the mix alone, exactly as a film without a centre
    cap = stream_full[int(looks[0] * sr):int((looks[0] + 0.6) * sr)].astype(np.float32)
    p, q = (audio_matcher.film_presence(film, cap, sr, looks[0], centre=False),
            audio_matcher.film_presence(film, cap, sr, looks[0]))
    assert p.by == "mix" and p.centre is None and q.centre is not None, (p, q)
    assert abs(q.ncc - max(p.ncc, q.centre.ncc)) < 1e-9, (p, q)    # p.ncc is the mix's
    # ...and so film_presence answers: its look's mix and centre stood in for
    real_look, L = audio_matcher._look, audio_matcher.Look
    for mix_ncc, cen_ncc, want in ((0.10, 0.20, "missing"), (0.10, 0.31, "heard"),
                                   (0.20, 0.10, "unsure")):
        answers = [L(mix_ncc, 0.01, 0.5), L(cen_ncc, 0.02, 0.5)]
        audio_matcher._look = lambda W, C, s_lo: answers.pop(0)
        try:
            p = audio_matcher.film_presence(film, cap, sr, looks[0])
        finally:
            audio_matcher._look = real_look
        assert p.state == want and p.mix.ncc == mix_ncc and p.centre.ncc == cen_ncc, (p, want)
        assert p.by == ("centre" if cen_ncc > mix_ncc else "mix")
        m = audio_matcher.mix_only(p)
        assert m.ncc == mix_ncc and m.centre is None and m.by == "mix", m
    # a DTS track with no core: the two-way decode is tried again in full
    real_both, tried = audio_matcher._decode_both, []

    def both(path, t0, dur, sr_, opts):
        tried.append(tuple(opts))
        return np.zeros((0, 2), np.float32) if opts else real_both(path, t0, dur, sr_, opts)
    audio_matcher._decode_both = both
    try:
        m, c = audio_matcher.decode_presence(film, 20.0, 30.0)
    finally:
        audio_matcher._decode_both = real_both
    assert tried == [audio_matcher.DTS_CORE_ONLY, ()] and c is not None and np.array_equal(m, mix), tried
    # missing stays the mix's call unless the centre hears the film
    L, st = audio_matcher.Look, audio_matcher._presence_state
    for mix_ncc, cen_ncc, want in ((0.10, None, "missing"), (0.20, None, "unsure"),
                                   (0.35, None, "heard"), (0.10, 0.20, "missing"),
                                   (0.10, 0.31, "heard"), (0.20, 0.10, "unsure"),
                                   (0.31, 0.05, "heard")):
        got_state = st(L(mix_ncc, 0.0, 0.5), None if cen_ncc is None else L(cen_ncc, 0.0, 0.5),
                       0.30, 0.15)
        assert got_state == want, (mix_ncc, cen_ncc, got_state, want)
    print("centre: heard by its centre through a different mix; the file's own mix still "
          "heard; noise not; stereo and mono files have no centre; missing is the mix's call")


def _stream(film, t, seconds, rng, voice=1.0):
    """`seconds` of the film from t as a stream carries it: under a louder
    voice (`voice` times the film's level, in bursts), at 16 kHz."""
    x = film[int(round(t * SR)):int(round((t + seconds) * SR))].astype(np.float64)
    v = np.convolve(rng.standard_normal(x.size), np.hamming(65), "same")
    on = np.repeat(rng.random(x.size // 4000 + 1) < 0.7, 4000)[:x.size]
    v *= on * voice * np.sqrt((x * x).mean()) / (np.sqrt((v * v).mean()) + 1e-12)
    return (x + v).astype(np.float32)


def offsets(tmp, clip):
    """measure_offset, and the search and refine_match on top of it: where
    the stream is at the END of a recording, to a few microseconds, or
    nothing."""
    am = audio_matcher
    rng = np.random.default_rng(11)
    film = am.decode_audio(clip, 0.0, DUR)
    at = 60.0

    # _matched_rows is _matched, row by row
    a, b = am._whiten(film[SR:2 * SR]), am._whiten(film[SR // 2:4 * SR])
    one, many = am._matched(a, b), am._matched_rows(a[None], b[None])[0]
    assert np.abs(one - many).max() < 0.02 * one.max(), np.abs(one - many).max()

    # mono, stereo, equal channels; 48 kHz; how far off, and which way
    for seconds in (2.0, 4.0, 8.0):
        x = _stream(film, at, seconds, rng, 2.0)
        x48 = am.resample(x, SR, 48000)
        same = np.stack([x48, x48], axis=1)
        wide = same + 0.2 * np.outer(am.resample(_stream(film, 20.0, seconds, rng), SR, 48000),
                                     [1.0, -1.0]).astype(np.float32)
        for off in (0.0, 0.0831, -0.2):
            got = [am.measure_offset(clip, y, 48000, at + off) for y in (x48, same, wide)]
            for o in got:
                assert o is not None and abs(o.shift + off) < 5e-5, (seconds, off, o)
                assert o.steps == 0 and o.since == 0.0 and abs(o.until - seconds) < 0.3, o
            assert got[0] == got[1], "equal channels are not heard as mono is"
    # the tracker's look: 1 s, near the film's place or looking further
    for reach in (0.4, 3.0):
        for k in range(12):
            x = _stream(film, at + k, 1.0, rng, 2.0)
            o = am.measure_offset(clip, x, SR, at + k + 0.0314, reach=reach)
            assert o is not None and abs(o.shift + 0.0314) < 5e-5, (reach, k, o)
        noise = rng.standard_normal(SR).astype(np.float32)
        assert am.measure_offset(clip, noise, SR, at, reach=reach) is None
    assert am.measure_offset(clip, x48[:19200], 48000, at) is None, "0.4 s is too little"
    f1, f2 = am.prep_capture(x48, 48000), am.prep_capture(same, 48000)
    assert np.array_equal(f1.feats, f2.feats), "equal channels do not give mono's features"
    for p, q in zip(am.film_presence(clip, x48[:28800], 48000, at),
                    am.film_presence(clip, same[:28800], 48000, at)):
        assert p == q, "film_presence hears equal channels otherwise than mono"
    print("offset: 2, 4 and 8 s under a voice placed within 0.05 ms, mono, stereo or 48 kHz")

    # steps inside the recording: the answer is the later side, never a mean
    def spliced(pieces, voice=1.0):
        return np.concatenate([np.zeros(int(s * SR), np.float32) if t is None
                               else _stream(film, t, s, rng, voice) for t, s in pieces])
    for name, pieces, now in (
            ("a 40 ms slip", [(at, 3.0), (at + 2.96, 3.0)], -0.04),
            ("a 25 ms slip ahead", [(at, 4.0), (at + 4.025, 2.0)], 0.025),
            ("a 0.7 s stall", [(at, 3.0), (None, 0.7), (at + 3.0, 2.3)], -0.7),
            ("a 1.5 s skip", [(at, 3.5), (at + 5.0, 2.5)], 1.5)):
        x = spliced(pieces)
        o = am.measure_offset(clip, x, SR, at)
        assert o is not None and abs(o.shift - now) < 1e-4 and o.steps >= 1, (name, o)
        assert abs(o.since - pieces[0][1]) < 1.0, (name, o)
        t = am.refine_match(x, SR, clip, at + 0.01)
        assert t is not None and abs(t - (at + now)) < 1e-4, (name, t)
        t, score, z = am.find_match_audio(clip, am.prep_capture(x, SR), at - 40, at + 40)
        assert abs(t - (at + now)) < 1e-3 and score >= am.SCORE_OK and z >= am.Z_OK, \
            (name, t - at, score, z)
    # gone too far to be found near: nothing, rather than where it was
    x = spliced([(at, 3.0), (at + 50.0, 3.0)])
    assert am.measure_offset(clip, x, SR, at) is None, "a stream long gone was placed"
    assert am.refine_match(x, SR, clip, at) is None
    print("offset: slips, a stall and a skip answered for the recording's end; "
          "nothing once the stream is out of reach")

    # another clock, and a copy at 24 for 23.976 fps: the offset at the end
    for ppm in (50.0, -200.0, 1001.0):
        k = 1.0 + ppm * 1e-6
        x = am.resample(film[int(at * SR):int((at + 6.1) * SR)], SR, SR / k)[:6 * SR]
        o = am.measure_offset(clip, x, SR, at)
        assert o is not None and abs(o.shift - 6.0 * (k - 1.0)) < 5e-4, (ppm, o)
        assert o.steps or abs(o.skew - ppm * 1e-6) < 6e-5, (ppm, o)
        t, score, z = am.find_match_audio(clip, am.prep_capture(x, SR), at - 40, at + 40)
        assert abs(t - at) < 0.02 and score >= am.SCORE_OK and z >= am.Z_OK, (ppm, t - at, score, z)

    # the film's very first second, and past its end
    x = _stream(film, 0.0, 4.0, rng)
    for start in (0.0, 0.02):
        t = am.refine_match(x, SR, clip, start)
        assert t is not None and abs(t) < 1e-4, (start, t)
    assert am.measure_offset(clip, x, SR, DUR + 60.0) is None

    # no film in it: noise, a voice alone, silence, the film from elsewhere
    voice = _stream(film, 30.0, 4.0, rng, 1.0) - film[30 * SR:34 * SR]
    other = np.convolve(rng.standard_normal(4 * SR), np.hamming(9), "same").astype(np.float32)
    n = 0
    for x in (voice, other, np.zeros(4 * SR, np.float32), film[120 * SR:124 * SR].copy()):
        for place in np.arange(12.0, 96.0, 4.0):
            assert am.measure_offset(clip, x, SR, place) is None, place
            n += 1
    for x in (voice, other):
        m = am.locate(clip, am.prep_capture(x, SR), 0.0, DUR)
        assert m.score < am.SCORE_OK or m.z < am.Z_OK, m
        assert m.wave is None or m.wave.conf < am.WAVE_OK, m
    print(f"offset: clock skew to 0.1% followed, a film's first second placed; "
          f"{n} looks at sounds without the film there answered none")


def traps(tmp):
    """What defeats a waveform match: sound that repeats, sound that is
    mostly silence, and a film at another speed."""
    am = audio_matcher
    rng = np.random.default_rng(12)
    n = 40 * SR
    tt = np.arange(n) / SR
    clicks = np.zeros(n)
    clicks[::int(0.11 * SR)] = 1.0
    traps = {"a drone": sum(np.sin(2 * np.pi * 61.0 * h * tt + h) / h for h in range(1, 12)),
             "an alarm": np.sin(2 * np.pi * 980 * tt) * ((tt % 0.25) < 0.12),
             "clicks": clicks}
    for name, x in traps.items():
        for room in (0.0, 0.03):
            film = x / np.abs(x).max() * 0.5
            film += room * film.std() * np.convolve(rng.standard_normal(n), np.ones(5) / 5, "same")
            wav = os.path.join(tmp, f"trap-{name.split()[-1]}-{room}.wav")
            _write_wav(wav, [film], SR)
            for at in (6.0, 13.3, 21.7):
                cut = film[int(at * SR):int((at + 6) * SR)] + 1e-4 * rng.standard_normal(6 * SR)
                o = am.measure_offset(wav, cut.astype(np.float32), SR, at + 0.013)
                assert o is None or abs(o.shift + 0.013) < 1e-3, (name, room, at, o)
                assert room or o is None, f"{name} alone was placed: {o}"
    print("offset: drone, alarm and clicks are placed by the room behind them, or not at all")

    # a cue that comes back exactly as it was, with other sound around it
    cue = _music(rng, 12 * SR, SR) * 0.3
    amb = np.convolve(rng.standard_normal(90 * SR), np.ones(5) / 5, "same") * 0.1
    film = amb.copy()
    for t in (20, 60):
        film[t * SR:(t + 12) * SR] += cue
    wav = os.path.join(tmp, "repeats.wav")
    _write_wav(wav, [film], SR)
    for at in (23.0, 64.0):
        t, score, z = am.find_match_audio(wav, am.prep_capture(
            film[int(at * SR):int((at + 6) * SR)].astype(np.float32), SR))
        assert abs(t - at) < 1e-3 and score >= am.SCORE_OK and z >= am.Z_OK, (at, t, score, z)
    # ...and with nothing else to tell the two apart: not trusted
    film[:] = 0.0
    for t in (20, 60):
        film[t * SR:(t + 12) * SR] += cue
    wav = os.path.join(tmp, "twins.wav")
    _write_wav(wav, [film], SR)
    m = am.locate(wav, am.prep_capture(film[23 * SR:29 * SR].astype(np.float32), SR))
    assert m.score < am.SCORE_OK, f"one of two identical places was trusted: {m}"

    # a film that is mostly digital silence, against a sound it does not have
    # with silence of its own at either end or in the middle
    film[:] = 0.0
    for t in range(5, 85, 10):
        film[t * SR:(t + 2) * SR] = _music(rng, 2 * SR, SR) * 0.3
    wav = os.path.join(tmp, "silence.wav")
    _write_wav(wav, [film], SR)
    other = _speech(rng, 6 * SR, SR).astype(np.float32)
    high = 0.0
    for lo, hi in ((0, 0), (0, 2), (4, 6), (2, 3)):
        x = other.copy()
        x[lo * SR:hi * SR] = 0.0
        for at in np.arange(3.0, 78.0, 2.5):
            assert am.measure_offset(wav, x, SR, at) is None, (lo, hi, at)
        rec = am._Sound(am._whole(x))
        high = max(high, am._wave_nominees([(0.0, am._FileSound(film.astype(np.float32)))], rec)[0][0])
    assert high < am.WAVE_OK, f"chance reached {high:.1f} sigmas in a silent film"
    # and one it does have, its first or last third or its middle silent
    for lo, hi in ((0, 2), (4, 6), (2, 3)):
        x = am.decode_audio(wav, 14.0, 6.0) + 0.01 * rng.standard_normal(6 * SR).astype(np.float32)
        x[lo * SR:hi * SR] = 0.0
        o = am.measure_offset(wav, x, SR, 14.05)
        assert o is None or abs(o.shift + 0.05) < 1e-4, (lo, hi, o)
    print(f"offset: a repeated cue is placed by what surrounds it, two identical places refused; "
          f"in a mostly silent film chance reached {high:.1f} sigmas of the {am.WAVE_OK:.0f} needed")


def film_kept(clip):
    """What a search keeps of the film (_FileSound) gives the sound back: a
    stretch whitened from the bytes of a longer search is the stretch
    whitened in full, and so is one cut from a chunk whitened throughout."""
    am = audio_matcher
    film = am.decode_audio(clip, 0.0, 120.0)
    full, short, long = am._whiten(film), am._FileSound(film), am._FileSound(film, many=True)
    assert short.feats().dtype == np.float16 and np.array_equal(short.feats(), long.feats())
    assert long._pcm is None and long._bytes[0].nbytes == film.size, "a long search keeps the samples"
    c = am._whole(film[50 * SR:52 * SR])
    want = am._matched(c, full[49 * SR:53 * SR])
    for sound in (long, short, long):
        got = am._matched(c, sound.cut(49 * SR, 4 * SR))
        assert np.argmax(got) == np.argmax(want) and got.max() > 0.9 * want.max(), (got.max(), want.max())
        assert np.abs(got - want).max() < 0.1 * want.max()
        for lo in (-SR, film.size - SR):                    # past either end: silence
            piece = sound.cut(lo, 2 * SR)
            assert piece.size == 2 * SR and not piece[:SR // 2 if lo < 0 else 0].any()
        long.white()                                        # (then whitened throughout)
        assert long._bytes is None and long.white().nbytes == film.size
    # any volume is scored alike, by the features alone too
    x = film[70 * SR:76 * SR] + 0.05 * np.random.default_rng(1).standard_normal(6 * SR).astype(np.float32)
    seen = []
    for level in (1.0, 0.1, 0.003):
        f = am.prep_capture(x * level, SR)
        t, score, z = am.find_match_audio(clip, am.CaptureFeatures(f._bands, f.weights), 20.0, 120.0)
        assert abs(t - 70.0) < 0.05 and score >= am.SCORE_OK and z >= am.Z_OK, (level, t, score, z)
        seen.append(z)
    assert max(seen) - min(seen) < 0.05 * max(seen), seen
    print("film kept: bytes and whole chunks whiten alike; the features score any volume the same")


def other_speeds(clip):
    """A stream of the film at 25 frames a second for 23.976, or the other
    way: said so, not placed somewhere near; at 0.1% off, placed."""
    am = audio_matcher
    film = am.decode_audio(clip, 0.0, DUR)
    rng = np.random.default_rng(41)       # (not render_clip's 3: its noise is in the film)
    at = 60.0
    for speed in (25 / 23.976, 23.976 / 25):
        n = int(6 * speed * SR) + 1
        x = am.resample(film[int(at * SR):int(at * SR) + n], int(round(SR * speed)), SR)[:6 * SR]
        x = x + 0.05 * rng.standard_normal(x.size).astype(np.float32)
        try:
            got = am.find_match_audio(clip, am.prep_capture(x, SR), 20.0, 120.0)
        except matcher.MatchError as e:
            assert isinstance(e, am.OtherSpeed) and abs(e.speed - speed) < 1e-9, e
            assert ("faster" if speed > 1 else "slower") in str(e) and "4%" in str(e), e
        else:
            raise AssertionError(f"a stream at {speed:.3f}x was placed: {got}")
    x = am.resample(film[int(at * SR):int(at * SR) + 6 * SR + 200], 16016, SR)[:6 * SR]
    t, score, z = am.find_match_audio(clip, am.prep_capture(x, SR), 20.0, 120.0)
    assert abs(t - at) < 0.02 and score >= am.SCORE_OK and z >= am.Z_OK, (t - at, score, z)
    # no film in it: no speed is claimed
    for k in range(3):
        noise = np.convolve(rng.standard_normal(6 * SR), np.hamming(9), "same").astype(np.float32)
        t, score, z = am.find_match_audio(clip, am.prep_capture(noise, SR), 20.0, 120.0)
        assert score < am.SCORE_OK or z < am.Z_OK, (t, score, z)
    print("other speeds: 4% faster and slower are named and refused, 0.1% is placed, noise is neither")


def survey(tmp):
    """survey_typical: a film whose opening minute is 30 dB under the rest
    takes its typical level from the rest once surveyed - judged on its
    first block alone, nearly all of it would pass for loud."""
    rng = np.random.default_rng(5)
    x = 0.3 * rng.standard_normal(int(200 * SR))
    x[:int(60 * SR)] *= 10 ** (-30 / 20)
    wav = os.path.join(tmp, "quiet-opening.wav")
    with wave.open(wav, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(SR)
        f.writeframes((np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes())
    audio_matcher.film_block(wav, 0.0)
    first = audio_matcher.typical_level(wav)
    audio_matcher.survey_typical(wav)
    surveyed = audio_matcher.typical_level(wav)
    loud = audio_matcher.film_block(wav, 90.0)
    lv = loud.level_db
    rest = float(np.median(lv[lv > lv.max() - audio_matcher.PRESENCE_LIVE_DB]))
    print(f"survey: typical level {first:.1f} dB from the first block, {surveyed:.1f} dB "
          f"surveyed (the film's loud part: {rest:.1f} dB)")
    assert rest - first > 25, (first, rest)
    assert abs(surveyed - rest) < 3, (surveyed, rest)


def quiet_scene(tmp):
    """A capture from a quiet stretch, searched inside a loud window."""
    rng = np.random.default_rng(3)
    n = int(DUR * SR)
    x = np.zeros(n)
    seg = int(0.25 * SR)
    tt = np.arange(seg) / SR
    for s in range(n // seg):
        for f in np.exp(rng.uniform(np.log(120.0), np.log(5500.0), size=2)):
            x[s * seg:(s + 1) * seg] += 0.35 * np.sin(2 * np.pi * f * tt)
    env = rng.uniform(0.0, 1.0, size=int(DUR * 20)) ** 2
    x += 0.4 * rng.standard_normal(n) * np.interp(
        np.arange(n), np.linspace(0, n, env.size), env)
    x[int(60 * SR):int(150 * SR)] *= 0.03          # a -30 dB scene
    x *= 0.7 / np.abs(x).max()
    wav, clip = os.path.join(tmp, "quiet.wav"), os.path.join(tmp, "quiet.m4a")
    with wave.open(wav, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(SR)
        f.writeframes((x * 32767).astype(np.int16).tobytes())
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-y",
                    "-i", wav, "-c:a", "aac", "-b:a", "128k", clip],
                   check=True, capture_output=True)
    for truth in (80.0, 100.0, 120.0):
        c = audio_matcher.decode_audio(clip, truth, CAPTURE_S)
        noise = np.convolve(np.random.default_rng(int(truth)).standard_normal(c.size),
                            np.hamming(65), "same")
        noise *= 3.0 * np.sqrt((c * c).mean()) / np.sqrt((noise * noise).mean())
        feats = audio_matcher.prep_capture((c + noise).astype(np.float32),
                                           audio_matcher.SR)
        t, score, z = audio_matcher.find_match_audio(clip, feats, None, None)
        print(f"quiet scene @{truth:.0f}s: matched {t:.3f}s "
              f"(score {score:.3f}, z {z:.1f})")
        assert abs(t - truth) < 0.12, f"quiet scene: wrong match {t:.3f}s"
        assert score >= audio_matcher.SCORE_OK and z >= audio_matcher.Z_OK, \
            f"quiet scene: correct match not trusted (score {score:.3f}, z {z:.1f})"


def dts_core(tmp, clip, feats):
    """A DTS soundtrack is decoded from its core alone, and still found.

    DTS-HD - most Blu-ray remuxes - decodes several times faster without
    its lossless extension. ffmpeg cannot write DTS-HD, so this checks
    what it can: a plain DTS track decodes to exactly the samples a full
    decode gives, and the capture is found in it. A DTS stream with no
    core (DTS Express) decodes to nothing core-only, so decode_audio must
    try again in full - stubbed, as ffmpeg cannot write that either.
    """
    dts = os.path.join(tmp, "clip_dts.mkv")
    made = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-y",
                           "-i", clip, "-ar", "48000", "-ac", "2",
                           "-c:a", "dca", "-strict", "-2", dts],
                          capture_output=True)
    if made.returncode:
        print("DTS track: this ffmpeg cannot write DTS - skipped")
    else:
        core = audio_matcher.decode_audio(dts, 60.0, 30.0)
        full = audio_matcher._decode(dts, 60.0, 30.0, audio_matcher.SR, ())
        assert np.array_equal(core, full), \
            "core-only decoding changed a plain DTS track"
        t, score, z = audio_matcher.find_match_audio(dts, feats,
                                                     TRUTH - 30, TRUTH + 30)
        print(f"DTS track: matched {t:.3f}s (err {abs(t - TRUTH) * 1000:.0f} ms, "
              f"score {score:.3f}, z {z:.1f})")
        assert abs(t - TRUTH) < 0.12, f"DTS track: wrong match {t:.3f}s"
        assert score >= audio_matcher.SCORE_OK and z >= audio_matcher.Z_OK, \
            f"DTS track: match not trusted (score {score:.3f}, z {z:.1f})"

    real, tried = audio_matcher._decode, []

    def decode(path, t0, dur, sr, opts, track=None):
        tried.append(tuple(opts))
        return np.zeros(0, np.float32) if opts else real(path, t0, dur, sr, opts)

    audio_matcher._decode = decode
    try:
        x = audio_matcher.decode_audio(clip, 60.0, 10.0)
    finally:
        audio_matcher._decode = real
    print(f"no DTS core: {x.size / audio_matcher.SR:.1f} s decoded in full "
          "after an empty core-only decode")
    assert tried == [audio_matcher.DTS_CORE_ONLY, ()], f"decodes tried: {tried}"
    assert abs(x.size - 10 * audio_matcher.SR) < audio_matcher.SR // 10, \
        f"fallback decoded {x.size} samples"


def chunk_boundary(clip):
    """Long listens across the chunk boundaries of a whole-film search.

    A search longer than CHUNK_S is cut into chunks, and a capture is only
    found where it fits entirely inside one. With an 8 s overlap, the 18 s
    retry listen could not be found in the 10 s before every boundary - it
    was answered from somewhere else. A capture too long for the overlap
    widens it, or the same would happen to it. The chunks are shrunk to
    60 s here so the 3-minute clip has boundaries to sweep across.
    """
    ladder = (controller.AUDIO_SYNC_SECONDS,) + controller.AUDIO_RETRY_SECONDS
    saved = audio_matcher.CHUNK_S
    audio_matcher.CHUNK_S = 60.0
    try:
        def look(truth, seconds):
            c = audio_matcher.decode_audio(clip, truth, seconds)
            noise = np.convolve(np.random.default_rng(int(truth * 10)).standard_normal(c.size),
                                np.hamming(65), "same")
            noise *= 1.2 * np.sqrt((c * c).mean()) / np.sqrt((noise * noise).mean())
            feats = audio_matcher.prep_capture((c + noise).astype(np.float32),
                                               audio_matcher.SR)
            return audio_matcher.find_match_audio(clip, feats, None, None)

        # the controller's weak-match ladder listens longer over the same
        # window; every look must cut the same chunks, so the retries reuse
        # the first look's decode instead of decoding the film again
        audio_matcher._cache.clear()
        for seconds in ladder:
            look(100.3, seconds)
            if seconds == ladder[0]:
                chunks = set(audio_matcher._cache)
            assert set(audio_matcher._cache) == chunks, \
                f"a {seconds:.0f} s look re-decoded the film in new chunks"
        print(f"chunk cache: {len(chunks)} chunks decoded once for "
              f"{'/'.join(f'{s:.0f}' for s in ladder)} s looks")

        def sweep(seconds, truths):
            missed = []
            for truth in truths:
                t, score, z = look(truth, seconds)
                if not (abs(t - truth) < 0.12 and score >= audio_matcher.SCORE_OK
                        and z >= audio_matcher.Z_OK):
                    missed.append(f"{truth:.1f}s -> {t:.1f}s (score {score:.1f}, "
                                  f"z {z:.1f})")
            print(f"{seconds:.0f} s capture swept across a chunk boundary: "
                  f"{len(missed)} missed")
            assert not missed, (f"blind band at a chunk boundary ({seconds:.0f} s "
                                "capture): " + ", ".join(missed))

        sweep(max(ladder), np.arange(38.3, 57.0, 1.0))   # across the one at 60 s
        # a capture too long for OVERLAP_S widens the overlap to its own
        # length plus a second; at a fixed 20 s, a 25 s one could not be
        # found starting 35-40 s, before the boundary at 60 s
        sweep(25.0, np.arange(34.3, 41.0, 1.0))
    finally:
        audio_matcher.CHUNK_S = saved


def long_film_retries():
    """The retry ladder over a long film reuses the first look's decode.

    A whole-film search visits its chunks in order, so a decode cache one
    chunk short of the film misses on every one of them and the 12 s and
    18 s looks decode the whole film again. The 20 s overlap once took a
    2 h 57 m film from 12 chunks to 13, one more than the cache kept.
    Decoding and scoring are stubbed: only which chunks get decoded
    matters here, and a real film that long would take minutes.
    """
    ladder = (controller.AUDIO_SYNC_SECONDS,) + controller.AUDIO_RETRY_SECONDS
    saved = (audio_matcher.probe, audio_matcher.decode_audio,
             audio_matcher.features, audio_matcher._score_curve)
    decoded = []

    def decode(path, t0, dur, sr=audio_matcher.SR, track=None):
        decoded.append((path, t0, dur))
        return np.zeros(sr, np.float32)

    audio_matcher.decode_audio = decode
    audio_matcher.features = lambda x, sr: np.zeros((1, audio_matcher.N_BANDS))
    audio_matcher._score_curve = lambda W, C, w: np.arange(8.0)
    try:
        for duration in (10650.0, 4 * 3600.0):
            audio_matcher.probe = lambda path, d=duration: (d, 0.0)
            audio_matcher._cache.clear()
            path = f"film-{duration:.0f}s.mkv"
            new = []
            for seconds in ladder:
                n = len(decoded)
                capture = np.zeros((int(seconds / audio_matcher.HOP_S),
                                    audio_matcher.N_BANDS))
                audio_matcher.find_match_audio(path, capture, None, None)
                new.append(len(decoded) - n)
            print(f"{duration:.0f} s film, whole-film looks: "
                  + ", ".join(f"{s:.0f} s decoded {k} chunks"
                              for s, k in zip(ladder, new)))
            assert new[0] > 0 and not any(new[1:]), \
                f"{duration:.0f} s film: the retries decoded the film again {new}"
    finally:
        (audio_matcher.probe, audio_matcher.decode_audio,
         audio_matcher.features, audio_matcher._score_curve) = saved
        audio_matcher._cache.clear()



def regressions(tmp, clip):
    """Regression coverage for refine_match near t=0, silent _note_level,
    short final chunk anchoring, wide paused film_presence quiet checks,
    prep_capture skipping, hop-quantization residual, mod-4 truncation, and
    ffmpeg timeout handling."""
    import math

    rng = np.random.default_rng(42)
    _, start = matcher.probe(clip)

    # A13: refine_match near t = 0 (< REFINE_SEARCH) must not go negative or bias
    truth0 = 0.05
    rec0 = audio_matcher.decode_audio(clip, start + truth0, CAPTURE_S)
    voice0 = np.convolve(rng.standard_normal(rec0.size), np.hamming(65), "same")
    voice0 *= 0.8 * np.sqrt((rec0 * rec0).mean()) / (np.sqrt((voice0 * voice0).mean()) + 1e-12)
    rec0_48 = audio_matcher.resample(rec0 + voice0.astype(np.float32), SR, 48000)
    for off in (0.01, -0.01, 0.0):
        fine = audio_matcher.refine_match(rec0_48, 48000, clip, truth0 + off)
        assert fine is not None and math.isfinite(fine) and fine > 0.0, (off, fine)
        err_ms = (fine - truth0) * 1000.0
        assert abs(err_ms) < 0.6, f"refine near t=0 ({off:+.3f}s) off by {err_ms:+.2f} ms"
    # Flat correlation plateau: refine_match must return finite or None, never NaN
    pulse_ref = np.zeros(int(6 * SR), dtype=np.float32)
    pulse_ref[int(2.0 * SR):int(2.0 * SR) + 300] = 0.6
    plateau_wav = os.path.join(tmp, "plateau.wav")
    with wave.open(plateau_wav, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(SR)
        f.writeframes((pulse_ref * 32767).astype(np.int16).tobytes())
    pulse_cap = np.zeros(int(4 * SR), dtype=np.float32)
    pulse_cap[int(1.0 * SR):int(1.0 * SR) + 100] = 0.6
    res_p = audio_matcher.refine_match(pulse_cap, SR, plateau_wav, 1.0)
    assert res_p is None or math.isfinite(res_p), f"flat plateau returned {res_p!r}"
    print("refine_match: accurate near t=0 (< REFINE_SEARCH), finite on flat plateau")

    # A14: digitally silent block must NOT poison typical_level() to -200 dB
    silent_wav = os.path.join(tmp, "all_silent.wav")
    with wave.open(silent_wav, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(SR)
        f.writeframes(np.zeros(int(10 * SR), dtype=np.int16).tobytes())
    audio_matcher.film_block(silent_wav, 0.0)
    assert audio_matcher.typical_level(silent_wav) is None, \
        f"silent block poisoned typical_level: {audio_matcher.typical_level(silent_wav)}"
    noise_cap = (0.1 * rng.standard_normal(int(0.6 * 48000))).astype(np.float32)
    p = audio_matcher.film_presence(silent_wav, noise_cap, 48000, 3.0)
    assert p.state == "quiet", f"all-silent film should be quiet, got {p}"
    print("_note_level: all-silent block leaves typical_level unset; film_presence returns quiet")

    # Short final chunk: anchors back to [t1 - CHUNK_S, t1] so captures near EOF keep full z
    saved_chunk = audio_matcher.CHUNK_S
    audio_matcher.CHUNK_S = 60.0
    try:
        audio_matcher._cache.clear()
        truth_end = 42.5
        c_end = audio_matcher.decode_audio(clip, start + truth_end, 18.0)
        n_end = np.convolve(rng.standard_normal(c_end.size), np.hamming(65), "same")
        n_end *= 1.0 * np.sqrt((c_end * c_end).mean()) / (np.sqrt((n_end * n_end).mean()) + 1e-12)
        feats_end = audio_matcher.prep_capture((c_end + n_end).astype(np.float32), SR)
        t_end, sc_end, z_end = audio_matcher.find_match_audio(clip, feats_end, 0.0, 62.0)
        assert abs(t_end - truth_end) < 0.12, (t_end, truth_end)
        assert sc_end >= audio_matcher.SCORE_OK and z_end >= audio_matcher.Z_OK, (sc_end, z_end)
        print(f"short final chunk: matched {t_end:.2f} s near EOF (z {z_end:.1f})")
    finally:
        audio_matcher.CHUNK_S = saved_chunk
        audio_matcher._cache.clear()

    # film_presence where the film is quiet at its place: not judged, however wide the look
    # (a paused look that judged the loud sound elsewhere in its reach let a streamer's voice
    # over a stopped stream start a resume: 3x the looks that could, in the voice test);
    # prep_capture is skipped on quiet / silent / precomputed feats; hop residual is eliminated.
    hole_x = (0.3 * rng.standard_normal(int(35 * SR))).astype(np.float32)
    # Give it temporal structure so NCC peak stands clear
    seg = int(0.15 * SR)
    tt = np.arange(seg) / SR
    for s in range(hole_x.size // seg):
        f1, f2 = np.exp(rng.uniform(np.log(180.0), np.log(4000.0), size=2))
        hole_x[s * seg:(s + 1) * seg] *= 0.4
        hole_x[s * seg:(s + 1) * seg] += (0.25 * (np.sin(2 * np.pi * f1 * tt)
                                                  + np.sin(2 * np.pi * f2 * tt))).astype(np.float32)
    hole_x[int(15.0 * SR):int(16.0 * SR)] = 0.0
    hole_wav = os.path.join(tmp, "hole.wav")
    with wave.open(hole_wav, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(SR)
        f.writeframes((np.clip(hole_x, -1.0, 1.0) * 32767).astype(np.int16).tobytes())
    cap_after = audio_matcher.resample(hole_x[int(16.3 * SR):int(16.9 * SR)], SR, 48000)
    p_narrow = audio_matcher.film_presence(hole_wav, cap_after, 48000, 15.1)
    assert p_narrow.state == "quiet", f"narrow look inside hole should be quiet: {p_narrow}"
    p_wide = audio_matcher.film_presence(hole_wav, cap_after, 48000, 15.1, lo=-2.6, hi=2.0)
    assert p_wide.state == "quiet", f"wide look from inside the hole should be quiet: {p_wide}"

    # prep_capture skipped on quiet, digital silence, and precomputed feats
    real_prep = audio_matcher.prep_capture
    prep_calls = [0]

    def counted_prep(samples, sr):
        prep_calls[0] += 1
        return real_prep(samples, sr)

    audio_matcher.prep_capture = counted_prep
    try:
        p_q = audio_matcher.film_presence(hole_wav, cap_after, 48000, 15.1)
        assert p_q.state == "quiet" and prep_calls[0] == 0, (p_q, prep_calls)
        p_z = audio_matcher.film_presence(hole_wav, np.zeros_like(cap_after), 48000, 10.0)
        assert p_z.state == "missing" and p_z.shift is None and prep_calls[0] == 0, (p_z, prep_calls)
        feats_pre = real_prep(cap_after, 48000)
        p_pre = audio_matcher.film_presence(hole_wav, cap_after, 48000, 16.3, feats=feats_pre)
        assert prep_calls[0] == 0, f"prep_capture called despite feats=: {prep_calls}"
        p_raw = audio_matcher.film_presence(hole_wav, cap_after, 48000, 16.3)
        assert prep_calls[0] == 1 and p_pre == p_raw, (prep_calls, p_pre, p_raw)
    finally:
        audio_matcher.prep_capture = real_prep

    # Hop-quantization residual: sub-hop shifts in `at` must cancel out in `at + shift`
    at_vals = [16.300 + k * 0.003 for k in range(6)]
    places = [a + audio_matcher.film_presence(hole_wav, cap_after, 48000, a).shift for a in at_vals]
    assert max(places) - min(places) < 0.002, f"hop rounding bias leaked into at+shift: {places}"
    print("film_presence: a film quiet at its place is not judged, narrow look or wide; "
          "prep_capture skipped when unused; sub-hop residual eliminated")

    # Mod-4 alignment & subprocess timeout -> MatchError
    real_run = audio_matcher.subprocess.run
    real_probe_run = matcher.subprocess.run
    try:
        odd_bytes = b"\x00\x00\x80\x3f" * 10 + b"\xde\xad"  # 42 bytes
        audio_matcher.subprocess.run = lambda *a, **kw: type(
            "R", (), {"returncode": 0, "stdout": odd_bytes, "stderr": b""})()
        out = audio_matcher._decode("unused.mkv", 0.0, 1.0, SR, ())
        assert out.size == 10 and np.allclose(out, 1.0), out

        def boom(*a, **kw):
            raise subprocess.TimeoutExpired(["ffmpeg"], 1)

        audio_matcher.subprocess.run = boom
        matcher.subprocess.run = boom
        for label, fn in (("audio _decode", lambda: audio_matcher._decode("x", 0.0, 1.0, SR, ())),
                          ("matcher probe", lambda: matcher.probe("x"))):
            try:
                fn()
                raise AssertionError(f"{label} did not convert TimeoutExpired to MatchError")
            except matcher.MatchError:
                pass
        print("ffmpeg: non-mod-4 stdout truncated safely; timeouts become MatchError")
    finally:
        audio_matcher.subprocess.run = real_run
        matcher.subprocess.run = real_probe_run

if __name__ == "__main__":
    main()
