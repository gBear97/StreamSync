"""AudioMonitor timing, with a fake device instead of a sound card.

The fake has a true sample clock (sample n exists at t_dev + n/sr) and
hands out blocks late by a random scheduling delay, the way a busy
machine does. The monitor must date a recording by that true clock -
not by whenever its read happened to return - slice exactly the samples
asked for, and refuse a recording that spans a delivery stall (WASAPI
loopback sends nothing at all while nothing plays). The count of samples
keeps to the clock when a busy machine loses some or the stream stops and
returns, a surround device is mixed down as a player would, and the monitor
follows the default sound output to another device.

No stamp can beat the promptest block delivery the machine manages, and
that floor is the host's, not the monitor's: a few tenths of a ms on
one box, 3-12 ms on a macOS CI runner whose sleeps all overshoot. So the
test checks what the monitor promises - never earlier than the truth,
and within a hair of the best bound its blocks allow - rather than an
absolute figure that only holds on a quiet machine.
"""

import threading
import time

import numpy as np

from audio_capture import AudioMonitor

SR = 8000


class FakeDevice:
    def __init__(self, jitter=0.03, stall_at=None, stall_s=0.0, seed=1):
        self.rng = np.random.default_rng(seed)
        self.jitter = jitter
        self.stall_at = stall_at      # frame where delivery stops...
        self.stall_s = stall_s        # ...for this long, samples lost
        self.t_dev = None
        self.n = 0
        self.lost = 0.0
        self.lock = threading.Lock()
        self.delivered = []           # (end_frame, perf_counter at return)

    def true_time(self, frame):
        """When `frame` was really captured (perf_counter)."""
        extra = self.stall_s if self.stall_at is not None and frame >= self.stall_at else 0.0
        return self.t_dev + frame / SR + extra

    # context-manager recorder protocol, as soundcard provides
    def __enter__(self):
        self.t_dev = time.perf_counter()
        return self

    def __exit__(self, *exc):
        return False

    def record(self, numframes):
        end = self.n + numframes
        ready = self.true_time(end - 1)
        delay = ready - time.perf_counter() + self.rng.uniform(0, self.jitter)
        if delay > 0:
            time.sleep(delay)
        data = (np.arange(self.n, end, dtype=np.float32) % 1000) / 1000.0 + 0.01
        self.n = end
        self.delivered.append((end, time.perf_counter()))
        return data

    def best_bound(self, frame, by, span=2.0):
        """The earliest time the blocks delivered before `by` prove
        `frame` existed by - all a stamp taken at `by` could know."""
        return min(t - (end - frame) / SR for end, t in self.delivered
                   if frame < end <= frame + span * SR and t <= by)


def monitor_for(dev):
    return AudioMonitor("loopback", sr=SR, keep=30, source=lambda: (dev, "hint"))


def main():
    # 1. dating: vs the true sample clock, and vs the best bound the
    # delivered blocks allow, over several recordings
    dev = FakeDevice(jitter=0.03)
    mon = monitor_for(dev)
    marks = []
    try:
        for _ in range(4):
            mark = mon.mark()
            data, sr, t0 = mon.capture(0.6, start=mark)
            returned = time.perf_counter()
            assert sr == SR and data.size == int(0.6 * SR)
            # samples are contiguous and in order
            want = (np.arange(data.size) + (mark % 1000)) % 1000 / 1000.0 + 0.01
            assert np.allclose(data, want, atol=1e-4), "slice is not contiguous"
            marks.append((mark, t0, returned))
        # instant capture of already-buffered audio
        time.sleep(0.2)
        data, _, t0 = mon.capture(1.0)
        assert data.size == SR
    finally:
        mon.stop()
    vs_truth = [1000 * (t0 - dev.true_time(m)) for m, t0, _ in marks]
    vs_best = [1000 * (t0 - dev.best_bound(m, by)) for m, t0, by in marks]
    print("stamp vs true clock (ms): " + ", ".join(f"{e:+.1f}" for e in vs_truth))
    print("stamp vs best possible (ms): " + ", ".join(f"{e:+.2f}" for e in vs_best))
    # never early (a sample cannot be dated before it existed)...
    assert all(e > -1.0 for e in vs_truth), vs_truth
    # ...and as tight as the deliveries allow: the monitor reads the clock
    # a moment after the device returns, so it may trail the bound slightly
    assert all(-0.5 < e < 2.0 for e in vs_best), vs_best

    # 1b. A11: a stall right before `mark` (after block ending at end == mark)
    # must NOT let that pre-mark block pull _stamp(mark) into the pre-stall clock.
    import audio_capture as _ac
    blk = max(1, int(round(_ac.BLOCK_S * SR)))
    mark = 4 * blk
    dev = FakeDevice(jitter=0.002, stall_at=mark, stall_s=0.45)
    mon = monitor_for(dev)
    try:
        data, sr, t0, lo = mon.capture_span(0.4, start=mark, timeout=3.0)
        assert lo == mark and data.size == int(0.4 * SR)
        err = t0 - dev.true_time(mark)
        assert -0.002 < err < 0.05, f"pre-mark block poisoned t0: {err:+.4f} s"
        print("pre-mark stall: end == mark excluded, contiguous audio accepted on time")
    finally:
        mon.stop()

    # 2. a delivery stall inside the recording is refused
    dev = FakeDevice(jitter=0.005, stall_at=int(0.5 * SR), stall_s=0.6)
    mon = monitor_for(dev)
    try:
        mark = mon.mark()
        try:
            mon.capture(1.0, start=mark)
            raise AssertionError("a recording across a stall was accepted")
        except RuntimeError as e:
            print(f"stall: refused ({e})")
    finally:
        mon.stop()

    # 3. silence is refused on a loopback, allowed when asked
    class Quiet(FakeDevice):
        def record(self, numframes):
            super().record(numframes)
            return np.zeros(numframes, np.float32)
    dev = Quiet(jitter=0.005)
    mon = monitor_for(dev)
    try:
        try:
            mon.capture(0.3, start=mon.mark())
            raise AssertionError("silence was accepted")
        except RuntimeError as e:
            assert "hint" in str(e)
        data, _, _ = mon.capture(0.3, start=mon.mark(), allow_silence=True)
        assert data.size == int(0.3 * SR)
        print("silence: refused on loopback, allowed on request")
    finally:
        mon.stop()

    # 4. a device that fails is reported, not waited on
    def broken():
        raise OSError("device unplugged")
    mon = AudioMonitor("loopback", sr=SR, source=broken)
    try:
        mon.capture(0.2, timeout=2.0)
        raise AssertionError("a failed device was not reported")
    except RuntimeError as e:
        assert "unplugged" in str(e), e
        print(f"broken device: {e}")

    # 4b. a source slow to start (macOS checking a new helper, a permission
    # prompt) is waited for, and its startup does not eat the recording's
    # time; an explicit timeout still means what it says
    class SlowStart(FakeDevice):
        def __init__(self, release, **kw):
            super().__init__(**kw)
            self.release = release
            self.entered = threading.Event()

        def __enter__(self):
            self.entered.set()
            self.release.wait(10.0)
            return super().__enter__()

    release = threading.Event()
    dev = SlowStart(release, jitter=0.005)
    mon = monitor_for(dev)
    try:
        threading.Timer(5.6, release.set).start()   # past the default 0.2 + 5 s
        began = time.monotonic()
        data, _, _ = mon.capture(0.2)
        assert data.size == int(0.2 * SR) and time.monotonic() - began >= 5.5
        print(f"slow start: waited {time.monotonic() - began:.2f} s for the source")
    finally:
        release.set()
        mon.stop()
    release2 = threading.Event()
    dev2 = SlowStart(release2, jitter=0.005)
    mon = monitor_for(dev2)
    try:
        began = time.monotonic()
        mon.capture(0.3, timeout=0.5)
        raise AssertionError("an explicit timeout was not kept")
    except RuntimeError as e:
        assert "in time" in str(e) and time.monotonic() - began < 2.0, e
    finally:
        release2.set()
        mon.stop()

    # 4d. A12: stop() wakes blocked capture_span() and wait_for() promptly,
    # and an idle-timeout exit during capture_span() restarts cleanly instead
    # of hanging for the full timeout.
    gate = threading.Event()

    class BlockedDevice(FakeDevice):
        def record(self, numframes):
            gate.wait(5.0)
            return np.zeros(numframes, np.float32)

        def abort(self):
            gate.set()

    mon = monitor_for(BlockedDevice())
    cap_err, wait_res = [], []
    mon.start()
    time.sleep(0.05)

    def do_cap():
        try:
            mon.capture_span(1.0, timeout=30.0)
        except Exception as e:
            cap_err.append(e)

    def do_wait():
        wait_res.append(mon.wait_for(SR, timeout=30.0))

    t1 = threading.Thread(target=do_cap)
    t2 = threading.Thread(target=do_wait)
    t1.start()
    t2.start()
    time.sleep(0.1)
    began = time.monotonic()
    mon.stop()
    gate.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    took = time.monotonic() - began
    assert not t1.is_alive() and not t2.is_alive() and took < 1.5, (took, cap_err, wait_res)
    assert cap_err and wait_res == [False], (cap_err, wait_res)

    class SlowExitDevice(FakeDevice):
        def __exit__(self, *exc):
            time.sleep(0.25)
            return False

    mon = AudioMonitor("loopback", sr=SR, keep=30, idle_timeout=0.15,
                       source=lambda: (SlowExitDevice(jitter=0.005), "hint"))
    try:
        mon.capture(0.1, start=mon.mark(), timeout=2.0)
        time.sleep(0.22)  # inside __exit__ teardown after idle_timeout
        data, _, _ = mon.capture(0.15, start=mon.mark(), timeout=3.0)
        assert data.size == int(0.15 * SR)
    finally:
        mon.stop()
    # Superseded blocked _run thread (no abort(), e.g. silent WASAPI loopback):
    # after stop() + start(), the old thread waking up with stale samples or an
    # error and running its finally: block must NOT pollute _blocks/_total,
    # overwrite _error, or clear _active on the newer run.
    old_release = threading.Event()
    old_entered = threading.Event()
    old_done = threading.Event()
    opens = [0]

    class StuckOldDevice(FakeDevice):
        def record(self, numframes):
            old_entered.set()
            old_release.wait(5.0)
            return np.full(numframes, 0.99, np.float32)

        def __exit__(self, *exc):
            old_done.set()
            return False

    class FreshDevice(FakeDevice):
        def record(self, numframes):
            time.sleep(0.01)
            return np.full(numframes, 0.125, np.float32)

    def switching_source():
        opens[0] += 1
        if opens[0] == 1:
            return StuckOldDevice(), "hint"
        return FreshDevice(), "hint"

    mon = AudioMonitor("loopback", sr=SR, keep=30, source=switching_source)
    mon._JOIN_TIMEOUT = 0.05
    try:
        mon.start()
        assert old_entered.wait(2.0), "old thread never entered record()"
        mon.stop()
        mon.start()              # starts fresh run while old thread is still stuck
        time.sleep(0.05)
        old_release.set()        # let old thread deliver 0.99 samples and run finally
        assert old_done.wait(2.0), "old thread never finished exiting"
        time.sleep(0.05)
        assert mon.running(), "superseded thread clobbered _active on the new run"
        data, _, _ = mon.capture(0.1, start=mon.mark(), timeout=2.0)
        assert np.allclose(data, 0.125, atol=1e-4), f"old thread polluted new run: max={data.max()}"
    finally:
        old_release.set()
        mon.stop()

    # Same check when the superseded thread raises an exception on wake
    err_release = threading.Event()
    err_entered = threading.Event()
    err_done = threading.Event()
    opens2 = [0]

    class RaisingOldDevice(FakeDevice):
        def record(self, numframes):
            err_entered.set()
            err_release.wait(5.0)
            raise OSError("stale old-device error")

        def __exit__(self, *exc):
            err_done.set()
            return False

    def switching_source2():
        opens2[0] += 1
        if opens2[0] == 1:
            return RaisingOldDevice(), "hint"
        return FreshDevice(), "hint"

    mon = AudioMonitor("loopback", sr=SR, keep=30, source=switching_source2)
    mon._JOIN_TIMEOUT = 0.05
    try:
        mon.start()
        assert err_entered.wait(2.0)
        mon.stop()
        mon.start()
        time.sleep(0.05)
        err_release.set()
        assert err_done.wait(2.0)
        time.sleep(0.05)
        assert mon.running() and mon._error is None, (mon.running(), mon._error)
        data, _, _ = mon.capture(0.1, start=mon.mark(), timeout=2.0)
        assert np.allclose(data, 0.125, atol=1e-4)
    finally:
        err_release.set()
        mon.stop()
    print("lifecycle: stop() wakes waiters promptly; idle-timeout teardown restarts cleanly; "
          "superseded blocked thread cannot corrupt a newer run")

    # 4c. a mark counts as a use: marked, then busy a while (a picture
    # timing grabs the screen for 20 s), the audio since the mark is
    # still there, though the device had been idle nearly its limit
    dev = FakeDevice(jitter=0.005)
    mon = AudioMonitor("loopback", sr=SR, keep=30, idle_timeout=1.0,
                       source=lambda: (dev, "hint"))
    try:
        mon.capture(0.2, start=mon.mark())
        time.sleep(0.7)
        mark = mon.mark()
        time.sleep(0.7)                   # past the idle limit, counted from the capture
        data, _, _, lo = mon.capture_span(0.5, start=mark, timeout=2.0)
        # closed and reopened, the monitor would hand back audio from the
        # reopening instead - not what was asked for
        assert lo == mark and data.size == int(0.5 * SR), (lo, mark)
        print("a mark keeps the device open: the audio after it is kept")
    finally:
        mon.stop()

    channel_tests()
    system_audio_tests()
    source_choice_tests()
    playout_tests()
    held_up_tests()
    mark_tests()
    default_output_tests()
    unplugged_tests()
    windows_source_tests()
    com_test()
    print("AUDIO CAPTURE TEST PASSED")


# --- what a device's channels come to -------------------------------------

class ChannelDevice(FakeDevice):
    """Hands out `sound`, (frames, channels), from its start."""

    def __init__(self, sound, mask=None):
        super().__init__(jitter=0.002)
        self.sound = sound
        if mask is not None:
            self.channel_mask = mask

    def record(self, numframes):
        lo = self.n
        super().record(numframes)
        return self.sound[lo:lo + numframes]


def channel_tests():
    import audio_capture as ac

    rng = np.random.default_rng(7)
    n = 20 * SR
    pair = (0.3 * rng.standard_normal((n, 2))).astype(np.float32)

    def heard(sound, seconds=0.3, mask=None, kind="loopback"):
        """(what is recorded of `sound`, that stretch of it)."""
        mon = AudioMonitor(kind, sr=SR, keep=30,
                           source=lambda: (ChannelDevice(sound, mask), "hint"))
        try:
            data, _, _, lo = mon.capture_span(seconds, start=mon.mark())
        finally:
            mon.stop()
        assert data.shape == (int(seconds * SR),) and data.dtype == np.float32
        return data, sound[lo:lo + len(data)]

    # 15. two channels are their mean, to the bit, and one is itself; so are
    # a host's microphone's, however many
    for sound, kind in ((pair, "loopback"), (pair[:, :1], "loopback"), (pair, "mic"),
                        (np.repeat(pair, 4, axis=1), "mic")):
        x, true = heard(sound, kind=kind)
        assert np.array_equal(x, true.mean(axis=1)), (sound.shape, kind)
    x, true = heard(pair[:, 0])
    assert np.array_equal(x, true)

    # 16. a 7.1 device with a browser's stereo in the front pair: the same
    # recording as from a stereo device, not one 12 dB down, so a quiet
    # stream is not taken for silence
    for mask in (0x63F, None):
        wide = np.zeros((n, 8), np.float32)
        wide[:, :2] = pair
        x, true = heard(wide, mask=mask)
        assert np.array_equal(x, true[:, :2].mean(axis=1)), mask
        x, true = heard(wide * (3e-4 / np.abs(pair.mean(axis=1)).max()), mask=mask, seconds=0.5)
        assert np.abs(true.mean(axis=1)).max() < ac.SILENCE < np.abs(x).max()
    # and with the other speakers playing, the middle of a player's downmix:
    # the centre and the surrounds 3 dB down, the bass left out, by the
    # device's mask
    for mask, order in {0x3F: "FL FR FC LFE BL BR", 0x60F: "FL FR FC LFE SL SR",
                        0x63F: "FL FR FC LFE BL BR SL SR", 0x33: "FL FR BL BR",
                        0xB: "FL FR LFE", 0x107: "FL FR FC BC"}.items():
        weights = ac.mono_weights(len(order.split()), mask)
        want = [{"FL": .5, "FR": .5, "FC": .7071, "LFE": 0, "BC": .5}.get(name, .3536)
                for name in order.split()]
        assert np.allclose(weights, want, atol=1e-4), (hex(mask), weights)
    # ...as the monitor mixes it
    for channel, weight in ((2, .7071), (3, 0.0), (5, .3536)):
        one = np.zeros((n, 8), np.float32)
        one[:, 0], one[:, channel] = 0.01, pair[:, 0]
        x, true = heard(one, mask=0x63F)
        assert np.allclose(x, 0.005 + weight * true[:, channel], atol=1e-4), channel
    # channels nobody names (an audio interface): none is dropped
    for channels in (3, 4, 6, 16):
        weights = ac.mono_weights(channels, 0x3 if channels != 6 else None)
        assert (weights[:2] == 0.5).all() and (weights[2:] > 0.35).all()
    print("channels: two are their mean; 7.1 with a stereo stream is as loud as stereo")


# --- This Mac's sound: SystemAudioRecorder over a fake sstap ---------------

# Speaks sstap's protocol (mac/sstap.swift) on stdout, with capture times
# from a clock it states in its hello ("test_t0": when sample 0 was
# captured), so the test knows exactly when every sample "happened". It
# stops when its stdin closes, as sstap does.
FAKE_SSTAP = r'''
import json, os, struct, sys, threading, time
import numpy as np

opt = dict(a.split("=", 1) for a in sys.argv[1:])
rate = float(opt.get("rate", 48000))
lat = int(opt.get("lat", 0))
mode = opt.get("mode", "ok")
out = sys.stdout.buffer

def say(obj):
    data = json.dumps(obj).encode()
    out.write(b"SSJ1" + struct.pack("<I", len(data)) + data)
    out.flush()

def stdin_closed():
    sys.stdin.buffer.read()
    os._exit(0)
threading.Thread(target=stdin_closed, daemon=True).start()

if mode == "error":
    say({"type": "error", "code": "tap-failed",
         "message": "macOS would not let StreamSync tap this Mac's sound"})
    sys.exit(2)
t0 = time.perf_counter() + 0.05
say({"type": "hello", "version": 1, "test_t0": t0,
     "tap": {"rate": rate, "aggregate_rate": rate, "channels": 2},
     "output": {"latency": {"device": lat // 2, "safety": 0,
                            "stream": lat - lat // 2, "buffer": 512,
                            "rate": rate}}})
if "playing" in opt:
    say({"type": "status", "playing": opt["playing"] == "1"})
n, block = 0, 512
while True:
    host = t0 + n / rate
    wait = host + block / rate - time.perf_counter()
    if wait > 0:
        time.sleep(wait)
    if mode == "silent":
        x = np.zeros(block, "<f4")
    else:
        x = (0.5 * np.sin(2 * np.pi * 440 * np.arange(n, n + block) / rate)).astype("<f4")
    if mode == "drop" and n == 5 * block:
        n += block
        continue
    send_host, send_flags, count = host, 3, n
    if mode == "late_host" and n == 5 * block:
        send_host += 0.02                        # one time that is off...
    elif mode == "odd_count" and n >= 5 * block:
        count += 960                             # ...or the count: nothing is missing
    if mode == "bad_host" and n == block:
        send_host, send_flags = 0.0, 2           # hostTimeValid cleared
    elif mode == "bogus_host" and n == block:
        send_host, send_flags = 0.0, 3           # implausible host despite valid bit
    out.write(b"SSA1" + struct.pack("<IdddII", 0, send_host, float(count),
                                    time.perf_counter(), block, send_flags) + x.tobytes())
    # a --compare source's blocks are not the stream's
    out.write(b"SSA1" + struct.pack("<IdddII", 1, host, float(n),
                                    time.perf_counter(), 4, 3) + b"\x00" * 16)
    out.flush()
    n += block
    if mode == "change" and n >= rate * 0.3:
        say({"type": "event", "event": "output-changed"})
        sys.exit(3)
    if mode == "garbage" and n >= rate * 0.3:
        out.write(b"JUNK")
        out.flush()
        time.sleep(5)
'''


def system_audio_tests():
    import os
    import sys
    import tempfile

    import audio_capture as ac

    with tempfile.TemporaryDirectory() as tmp:
        fake = os.path.join(tmp, "fake_sstap.py")
        with open(fake, "w", encoding="utf-8") as f:
            f.write(FAKE_SSTAP)

        said = []

        def monitor(sr=48000, **opt):
            cmd = [sys.executable, fake] + [f"{k}={v}" for k, v in opt.items()]
            src = ac.SystemAudioSource(cmd=cmd)
            mon = AudioMonitor("loopback", sr=sr, keep=30, log=said.append,
                               source=lambda: (src.recorder(sr), src.hint))
            return mon, src

        # 5. dated by sstap's capture times plus the output's own delay -
        # exactly, not by when the blocks happened to arrive
        mon, src = monitor(lat=480)                 # 10 ms at 48 kHz
        proc = None
        try:
            data, sr, t0, lo = mon.capture_span(0.5, start=mon.mark())
            proc = src.rec.proc
            hello_t0 = src.rec.hello["test_t0"]
            want = hello_t0 + lo / 48000 + 0.010
            assert abs(t0 - want) < 2e-6, (t0, want)
            k = np.arange(lo, lo + data.size)
            assert np.allclose(data, 0.5 * np.sin(2 * np.pi * 440 * k / 48000),
                               atol=1e-5), "samples were not the stream's"
            print(f"system audio: stamped to {abs(t0 - want) * 1e6:.2f} us of "
                  "capture time + output delay")
        finally:
            mon.stop()
        assert proc is not None and proc.poll() is not None, "sstap left running after stop()"
        assert proc.stdout.closed and src.rec.proc is None, "sstap stdout/proc leaked after stop()"

        # 5b. A10: invalid hostTimeValid flag or bogus host==0 does not poison timing
        for bad_mode in ("bad_host", "bogus_host"):
            mon, src = monitor(lat=480, mode=bad_mode)
            try:
                data, sr, t0, lo = mon.capture_span(0.4, start=mon.mark())
                want = src.rec.hello["test_t0"] + lo / 48000 + 0.010
                assert abs(t0 - want) < 2e-6, (bad_mode, t0, want)
            finally:
                mon.stop()
        print("system audio: invalid/bogus hostTime blocks fall back cleanly without poisoning timing")

        # 6. another output rate is resampled onto the monitor's grid, with
        # the same timing
        mon, src = monitor(sr=48000, rate=44100, lat=441)   # 10 ms at 44.1 kHz
        try:
            data, sr, t0, lo = mon.capture_span(0.5, start=mon.mark())
            first = src.rec.hello["test_t0"] + 0.010
            want = first + lo / 48000
            assert sr == 48000 and data.size == 24000
            assert abs(t0 - want) < 2e-6, (t0, want)
            t = want - 0.010 - src.rec.hello["test_t0"] + np.arange(data.size) / 48000
            assert np.allclose(data, 0.5 * np.sin(2 * np.pi * 440 * t), atol=3e-3)
            print("system audio: 44.1 kHz output resampled to 48 kHz on time")
        finally:
            mon.stop()

        # 7. silence says why: macOS withholding it, or nothing playing here
        for playing, needle in (("1", "System Audio Recording"),
                                ("0", "Nothing is playing on this Mac")):
            mon, src = monitor(mode="silent", playing=playing)
            try:
                mon.capture(0.3, start=mon.mark())
                raise AssertionError("silence was accepted")
            except RuntimeError as e:
                assert needle in str(e), e
            finally:
                mon.stop()
        print("system audio: silence explained (refused permission / nothing playing)")

        # 8. sstap's own error reaches the user and cleans up the child process
        # (the fake is a Python that loads numpy: 5 s on a PC with every core busy)
        mon, src = monitor(mode="error")
        try:
            mon.capture(0.2, timeout=30.0)
            raise AssertionError("an sstap error was not reported")
        except RuntimeError as e:
            assert "would not let StreamSync" in str(e), e
        finally:
            mon.stop()
        assert src.rec is not None and src.rec.proc is None, "failed launch leaked proc"

        # 9. a new sound output ends a recording in progress, and the next
        # sync starts fresh (the monitor restarts sstap)
        mon, src = monitor(mode="change")
        try:
            try:                          # the fake switches outputs at 0.3 s
                mon.capture(1.0, start=mon.mark(), timeout=30.0)
                raise AssertionError("a changed output went unnoticed")
            except RuntimeError as e:
                assert "sound output changed" in str(e), e
            data, _, _ = mon.capture(0.1, start=mon.mark(), timeout=30.0)
            assert data.size == 4800
        finally:
            mon.stop()

        # 10. a garbled stream is an error, not a hang
        mon, _ = monitor(mode="garbage")
        try:
            mon.capture(1.0, start=mon.mark(), timeout=30.0)
            raise AssertionError("garbage from sstap was accepted")
        except RuntimeError as e:
            assert "unexpected" in str(e), e
        finally:
            mon.stop()
        print("system audio: errors, output change and garbage handled")

        # 10b. the place of a block sstap dropped is kept: the sound after it
        # stays where it was heard
        def tone(t):
            return 0.5 * np.sin(2 * np.pi * 440 * t)

        for rate in (48000, 44100):
            said.clear()
            mon, src = monitor(rate=rate, mode="drop")
            try:
                data, _, t0, lo = mon.capture_span(0.4, start=mon.mark())
                t = (lo + np.arange(data.size)) / 48000
                # (resampled, the hole is not a whole number of samples long)
                off = t0 - (src.rec.hello["test_t0"] + lo / 48000)
                half = 0.0 if rate == 48000 else 0.5 / 48000
                assert abs(off) < 2e-6 + half, (rate, off)
                a, b = 5 * 512 / rate, 6 * 512 / rate       # the dropped block
                hole = (t > a) & (t < b - 1 / rate)
                sound = (t < a - 1 / rate) | (t > b)
                assert hole.sum() > 400 and np.allclose(np.abs(data[hole]), ac.FILLER), rate
                worst = np.abs(data[sound] - tone(t[sound])).max()
                assert worst < 3e-3 + half * 0.5 * 2 * np.pi * 440, (rate, worst)
                assert len(said) == 1 and "sound lost 1 time, 1" in said[0], said
            finally:
                mon.stop()
        # ...and only what its count and its clock agree on is dropped
        for mode in ("late_host", "odd_count"):
            said.clear()
            mon, src = monitor(mode=mode)
            try:
                data, _, t0, lo = mon.capture_span(0.4, start=mon.mark())
                assert abs(t0 - (src.rec.hello["test_t0"] + lo / 48000)) < 2e-6, mode
                assert np.allclose(data, tone((lo + np.arange(data.size)) / 48000),
                                   atol=1e-5) and not said, (mode, said)
            finally:
                mon.stop()
        print("system audio: the place of a block sstap dropped is kept")


def source_choice_tests():
    """What Listen to offers, and what each choice opens, on a Mac with
    and without taps - over a fake soundcard, so it runs anywhere."""
    import sys
    import types

    import audio_capture as ac

    class Mic:
        def __init__(self, name):
            self.name = name

    mics = [Mic("MacBook Pro Microphone"), Mic("BlackHole 2ch")]
    fake_sc = types.SimpleNamespace(all_microphones=lambda: list(mics),
                                    default_microphone=lambda: mics[0])
    saved = (sys.modules.get("soundcard"), ac.IS_MAC, ac.macos_version,
             ac.helper_path)
    sys.modules["soundcard"] = fake_sc
    ac.IS_MAC = True
    try:
        # macOS 14.2+: this Mac's sound first, and the default
        ac.macos_version = lambda: (15, 0)
        ac.helper_path = lambda: "/Applications/StreamSync.app/Contents/MacOS/sstap"
        names = ac.list_speakers()
        assert names[0] == ac.SYSTEM_AUDIO and names[1] == "BlackHole 2ch", names
        assert ac.default_speaker_name() == ac.SYSTEM_AUDIO
        src, hint = ac._open_source("loopback", "")
        assert isinstance(src, ac.SystemAudioSource) and callable(hint)
        src, _ = ac._open_source("loopback", "blackhole")
        assert src.name == "BlackHole 2ch"
        # a named device that is gone is said so - never a quiet mic
        mics.remove(mics[1])
        try:
            ac._open_source("loopback", "BlackHole 2ch")
            raise AssertionError("a missing device fell back silently")
        except RuntimeError as e:
            assert "not connected" in str(e), e
        # a source run without the helper built says how to build it
        ac.helper_path = lambda: None
        try:
            ac._open_source("loopback", "")
            raise AssertionError("a missing helper went unexplained")
        except RuntimeError as e:
            assert "build_sstap.sh" in str(e), e

        # before 14.2: BlackHole if it is there, else the reason - not a mic
        ac.macos_version = lambda: (14, 1)
        assert ac.SYSTEM_AUDIO not in ac.list_speakers()
        assert ac.default_speaker_name() == ac.SYSTEM_AUDIO
        try:
            ac._open_source("loopback", "")
            raise AssertionError("an old macOS fell back to the mic")
        except RuntimeError as e:
            assert "14.2" in str(e) and "BlackHole" in str(e), e
        mics.append(Mic("BlackHole 2ch"))
        assert ac.default_speaker_name() == "BlackHole 2ch"
        src, _ = ac._open_source("loopback", "")
        assert src.name == "BlackHole 2ch"
    finally:
        if saved[0] is not None:
            sys.modules["soundcard"] = saved[0]
        else:
            sys.modules.pop("soundcard", None)
        ac.IS_MAC, ac.macos_version, ac.helper_path = saved[1:]
    print("listen-to choices: tap first on 14.2+, BlackHole before it, "
          "never a silent mic")


# --- Windows loopback: WASAPI's playout stamps -----------------------------

class FakeWasapi:
    """soundcard's WASAPI loopback recorder, as PlayoutRecorder uses it:
    one 10 ms packet per _record_chunk(), fetched through _capture_buffer().
    Packet k's first frame plays at play_time(k * N); the packet is handed
    over LEAD before that, late by a random scheduling delay, the way a
    loopback packet reaches StreamSync before the speakers play it. Its
    stamp is that play time in 100 ns units, or what stamp(k, t) says."""

    N = 80                          # 10 ms at SR
    LEAD = 0.030

    def __init__(self, jitter=0.004, stamp=None, silent=None, channels=2, seed=2):
        self.rng = np.random.default_rng(seed)
        self.jitter = jitter
        self.stamp = stamp or (lambda k, t: (int(round(t * 1e7)), 0))
        self.silent = silent or (lambda k: False)   # soundcard's zero-fill
        self.channelmap = list(range(channels))
        self.k = 0
        self.t_play = None
        self.pending = np.zeros(0, np.float32)
        self.delivered = []         # (end_frame, perf_counter at return)

    def play_time(self, frame):
        return self.t_play + frame / SR

    def __enter__(self):
        self.t_play = time.perf_counter() + 0.05
        return self

    def __exit__(self, *exc):
        return False

    def _capture_available_frames(self):    # the next packet, once handed over
        due = self.play_time(self.k * self.N) - self.LEAD
        return self.N if time.perf_counter() >= due and not self.silent(self.k) else 0

    def _capture_buffer(self):      # soundcard's own: no timestamp asked for
        return None, self.N, 0

    def _record_chunk(self):
        k = self.k
        t_first = self.play_time(k * self.N)
        wait = t_first - self.LEAD - time.perf_counter() + self.rng.uniform(0, self.jitter)
        if wait > 0:
            time.sleep(wait)
        frames = np.arange(k * self.N, (k + 1) * self.N)
        mono = ((frames % 1000) / 1000.0 + 0.01).astype(np.float32)
        if self.silent(k):
            mono[:] = 0                # no packet: nothing to ask WASAPI about
        else:
            self.current = self.stamp(k, t_first)
            self._capture_buffer()
        self.k += 1
        self.delivered.append(((k + 1) * self.N, time.perf_counter()))
        return np.repeat(mono, len(self.channelmap))      # interleaved

    def record(self, numframes):    # soundcard's record(), for the unhooked path
        nch = len(self.channelmap)
        while self.pending.size < numframes * nch:
            self.pending = np.concatenate([self.pending, self._record_chunk()])
        out, self.pending = self.pending[:numframes * nch], self.pending[numframes * nch:]
        return out.reshape(-1, nch)

    def arrival_bound(self, frame, span=2.0, step=None):
        """The tightest arrival-based bound - what stamping on arrival gives.
        step: only packets ending a block of that many frames count - a
        reader handed whole blocks sees only those packets arrive."""
        return min(t - (end - frame) / SR for end, t in self.delivered
                   if frame < end <= frame + span * SR and (step is None or end % step == 0))


def fake_hook(rec, note):
    def capture_buffer():
        note(*rec.current)
        return None, rec.N, rec.current[1]
    rec._capture_buffer = capture_buffer


def playout_tests():
    import audio_capture as ac

    def run(dev, hook=fake_hook, seconds=0.6):
        logs = []
        recs = []

        def source():
            recs.append(ac.PlayoutRecorder(dev, SR, name="Speakers (fake)",
                                           hook=hook, log=logs.append))
            return recs[-1], "hint"
        mon = AudioMonitor("loopback", sr=SR, keep=30, source=source)
        try:
            data, sr, t0, lo = mon.capture_span(seconds, start=mon.mark(), allow_silence=True)
            time.sleep(0.6)               # later packets tighten the bound
            t0 = mon.stamp(lo)
        finally:
            mon.stop()
        run.blocks = [(end, t) for end, t, _ in mon._blocks]
        return data, t0, lo, logs, recs[-1]

    # 11. every packet stamped: dated by when it plays - exactly, not by
    # when it happened to arrive (which is LEAD + a packet early)
    dev = FakeWasapi()
    data, t0, lo, logs, rec = run(dev)
    err = t0 - dev.play_time(lo)
    assert abs(err) < 2e-6, f"stamped {err * 1e3:+.4f} ms off the play time"
    want = ((np.arange(lo, lo + data.size) % 1000) / 1000.0 + 0.01)
    assert np.allclose(data, want, atol=1e-4), "slice is not contiguous"
    old = dev.arrival_bound(lo) - dev.play_time(lo)
    assert old < -0.02, f"arrival stamping should read early here ({old * 1e3:+.1f} ms)"
    # every packet's own stamp is believed - except one read so long after
    # it played that its stamp is not plausible, which a stalled CI runner
    # can make happen (a macOS one did); only those may go unstamped
    late = sum(1 for end, t in dev.delivered
               if dev.play_time(end) - t < ac.PLAYOUT_LEAD[0] + 0.01)
    assert rec.hooked and rec.stamped > 50 and rec.unstamped <= late, \
        (rec.hooked, rec.stamped, rec.unstamped, late)
    assert any("dated by when WASAPI plays it" in m for m in logs), logs
    print(f"playout stamps: {err * 1e6:+.2f} us off the play time "
          f"(arrival stamping read {old * 1e3:+.1f} ms)")

    # 12. flagged, bogus and missing stamps among good ones: never early,
    # and the good ones keep the dating tight
    def mixed(k, t):
        if k % 4 == 1:
            return 0, 0                                  # no stamp
        if k % 4 == 2:
            return int(round(t * 1e7)), ac.TIMESTAMP_ERROR
        if k % 4 == 3:
            return int(round((t + 5.0) * 1e7)), 0        # not plausible
        return int(round(t * 1e7)), 0
    dev = FakeWasapi(stamp=mixed, silent=lambda k: k % 13 == 5)
    data, t0, lo, logs, rec = run(dev)
    err = t0 - dev.play_time(lo)
    early = min(t - dev.play_time(end) for end, t in run.blocks)
    assert early > -2e-6, f"a block was dated {early * 1e3:+.3f} ms early"
    assert abs(err) < 2e-6, f"mixed stamps dated {err * 1e3:+.4f} ms off"
    assert rec.stamped and rec.unstamped
    print(f"playout stamps: {err * 1e6:+.2f} us with three in four packets "
          "flagged, bogus or missing; no block early")

    # 13. no usable stamps at all: dated by arrival, exactly as before
    dev = FakeWasapi(stamp=lambda k, t: (0, 0))
    data, t0, lo, logs, rec = run(dev, seconds=1.2)
    err = t0 - dev.arrival_bound(lo)
    assert -0.0005 < err < 0.002, f"fallback dated {err * 1e3:+.3f} ms off arrival"
    assert any("not usable" in m for m in logs), logs

    # 14. a soundcard the hook cannot reach: its own record(), dated by arrival
    def no_hook(rec, note):
        raise AttributeError("no _ppCaptureClient")
    dev = FakeWasapi()
    data, t0, lo, logs, rec = run(dev, hook=no_hook)
    # record() hands over whole blocks, two packets each, so only every
    # other packet's arrival is seen: against all of them, a macOS runner's
    # uneven sleeps put this 2.8 ms out
    err = t0 - dev.arrival_bound(lo, step=int(round(ac.BLOCK_S * SR)))
    assert not rec.hooked and -0.0005 < err < 0.002, err
    want = ((np.arange(lo, lo + data.size) % 1000) / 1000.0 + 0.01)
    assert np.allclose(data, want, atol=1e-4), "slice is not contiguous"
    assert any("no packet times" in m for m in logs), logs
    print("playout stamps: no stamps, or no hook - dated by arrival as before")


class HeldClock:
    """time, for a reader the PC holds up: a sleep now and then takes
    hold() seconds longer than it asked for."""

    def __init__(self, hold):
        self.now, self.hold = 1000.0, hold

    def perf_counter(self):
        return self.now

    monotonic = perf_counter

    def sleep(self, s):
        self.now += s + self.hold()


class RingLoopback:
    """A Windows loopback read through soundcard 0.4.6's _record_chunk(),
    copied here, over a ring that holds `room` frames: the packets that find
    it full are lost, and the next one is flagged. playing(k): there is a
    packet for period k. A sample's value says which frame it is, and none
    is so small as to pass for silence. stamp(k, t) is what WASAPI says of a
    packet that plays at t, (time, flags); arrive(k), how late it is handed
    over; count(k), its position, counted at `rate` frames a second."""

    SR, N, LEAD, LEAST = 48000, 480, 0.0105, 4096

    def __init__(self, clock, playing, room, stamp=None, arrive=None, rate=48000, count=None):
        self.clock, self.playing, self.room = clock, playing, room
        self.stamp = stamp or (lambda k, t: (t, 0))
        self.arrive = arrive or (lambda k: 0.0)
        self.count = count or (lambda k: k * self.N * rate // self.SR)
        self.channelmap = [0, 1]
        self.t0, self.k, self.queue, self.flag, self.idle = clock.now, 0, [], 1, None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def play_time(self, frame):
        return self.t0 + 0.01 + self.LEAD + frame / self.SR

    def _capture_available_frames(self):
        while self.t0 + (self.k + 1) * 0.01 + self.arrive(self.k) <= self.clock.now:
            if self.playing(self.k):
                if (len(self.queue) + 1) * self.N > self.room:
                    self.flag = 1
                else:
                    self.queue.append((self.k, self.flag))
                    self.flag = 0
            self.k += 1
        return self.N if self.queue else 0

    def _record_chunk(self):
        while self._capture_available_frames() == 0:
            if self.idle is None:
                self.idle = self.clock.now
            self.clock.sleep(0.003 / 4)
            idle = self.clock.now - self.idle
            if idle > 0.04:
                self.idle += idle
                return np.zeros(int(self.SR * idle) * 2, np.float32)
        self.idle = None
        k, flag = self.queue.pop(0)
        t, wrong = self.stamp(k, self.play_time(k * self.N))
        self.current = int(round(t * 1e7)), flag | wrong, self.count(k)
        self._capture_buffer()
        frames = np.arange(k * self.N, (k + 1) * self.N)
        return np.repeat(((frames + self.LEAST) * 2.0 ** -24).astype(np.float32), 2)


def held_up_tests():
    """The count of samples keeps to the clock whatever is missing."""
    import types

    import audio_capture as ac

    def run(seconds, playing, hold, room=48000, counter=48000, **how):
        """What a monitor holds after `seconds`: which frame each sample is
        (-1: silence, -2: filler), the most any of them is off its place, ms,
        and the log. counter: the rate its layout says packets are counted at."""
        clock = HeldClock(hold)
        real, ac.time = ac.time, clock
        logs = []
        try:
            dev = RingLoopback(clock, playing, room, **how)
            rec = ac.PlayoutRecorder(dev, dev.SR, name="Speakers (fake)", hook=fake_hook,
                                     log=logs.append, layout=lambda rec: (3, counter))
            mon = AudioMonitor("loopback", keep=1e6, log=logs.append)
            with rec:
                while clock.now < 1000.0 + seconds:
                    data, end = rec.record_stamped()
                    if len(data):
                        mon._take(data.mean(axis=1), end, rec.lost)
                        mon._say_lost("Speakers (fake)")
        finally:
            ac.time = real
        sound = mon._slice(0, mon._total)
        frame = np.maximum(np.rint(sound * 2.0 ** 24).astype(np.int64) - dev.LEAST, -1)
        frame[np.abs(sound) == np.float32(ac.FILLER)] = -2
        on = np.nonzero(frame >= 0)[0]
        # where the count puts each sounding sample, against when it played
        start = min(t - end / dev.SR for end, t, _ in mon._blocks)
        off = start + on / dev.SR - dev.play_time(frame[on])
        return frame, 1000 * np.abs(off).max(), logs

    rng = np.random.default_rng(11)

    def held(p):
        since = [0]                      # sleeps since the last one: never two in a row,
                                         # or what the first lost would pass for quiet

        def hold():
            since[0] += 1
            if since[0] < 50 or rng.random() >= p:
                return 0.0
            since[0] = 0
            return float(rng.uniform(0.025, 0.06))
        return hold

    # 19. a reader held up 25-60 ms now and then loses nothing with a second
    # of room, and nothing moves (soundcard makes zeros up meanwhile)
    frame, off, logs = run(20, lambda k: True, held(0.003), int(ac.BUFFER_S * 48000))
    assert off < 0.03, f"sound moved by {off:.2f} ms"
    assert np.array_equal(frame, np.arange(frame.size)) and not any("lost" in m for m in logs)
    # with soundcard's own 22 ms, sound is lost: its place is kept, and not
    # with silence, which would pass for the stream having stopped
    frame, off, logs = run(130, lambda k: True, held(0.003), 1056)
    lost = (frame == -2).sum()
    assert lost > 48000 and off < 0.03 and not (frame == -1).any(), (lost, off)
    # a line at once, then one a minute, with what came since
    said = [m for m in logs if "sound lost" in m]
    assert len(said) == 3 and "sound lost 1 time, " in said[0], logs
    assert "ms in all" in said[1] and int(said[1].split("lost ")[1].split()[0]) > 20, said
    # ...counted by the device at its own rate, whatever that is
    for rate in (44100, 96000):
        frame, off, logs = run(20, lambda k: True, held(0.003), 1056, counter=rate, rate=rate)
        assert (frame == -2).sum() > 4800 and off < 0.03, (rate, off)
    # but nothing is taken for lost where nothing counts, or the count alone jumps
    frame, _, logs = run(20, lambda k: True, held(0.003), 1056, counter=None)
    assert not (frame == -2).any() and not any("lost" in m for m in logs)
    frame, off, logs = run(5, lambda k: True, held(0), counter=48000,
                           count=lambda k: k * 480 + 960 * (k > 200))
    assert np.array_equal(frame, np.arange(frame.size)) and off < 0.03

    # 19b. a stamp that is late is no loss, and no harm: the tightest of the
    # rest dates the sound. One that is early is not believed
    for name, stamp in (
            ("one 20 ms late", lambda k, t: (t + 0.020 * (k == 300), 0)),
            ("one 200 ms late", lambda k, t: (t + 0.200 * (k == 300), 0)),
            ("the first three late", lambda k, t: (t + 0.030 * (k < 3), 0)),
            ("0 to 6 ms late", lambda k, t: (t + rng.uniform(0, 0.006), 0)),
            ("0 to 20 ms late", lambda k, t: (t + rng.uniform(0, 0.020), 0)),
            ("one 20 ms early", lambda k, t: (t - 0.020 * (k == 300), 0)),
            ("one 100 ms early", lambda k, t: (t - 0.100 * (k == 300), 0)),
            ("one 900 ms early", lambda k, t: (t - 0.900 * (k == 300), 0)),
            ("stuck for 0.2 s", lambda k, t: (t - 0.01 * (k - 300) * (300 <= k < 320), 0))):
        frame, off, logs = run(8, lambda k: True, held(0), stamp=stamp)
        assert np.array_equal(frame, np.arange(frame.size)), name
        assert off < 0.2, f"{name}: {off:.2f} ms off"
        assert not any("lost" in m for m in logs), (name, logs)
    # ...nor while the reader is held up, when they alone say whether the
    # device had gone quiet
    frame, off, _ = run(60, lambda k: True, held(0.01),
                        stamp=lambda k, t: (t + rng.uniform(0, 0.006), 0))
    assert np.array_equal(frame, np.arange(frame.size)) and off < 0.2, off
    # a device whose delay does change is believed from its second packet on
    frame, off, _ = run(8, lambda k: True, held(0), stamp=lambda k, t: (t - 0.05 * (k > 1), 0))
    assert abs(off - 50) < 0.1, off
    print("stamps: late ones forgiven, early ones not believed, none taken for lost sound")

    # 20. a stream that stops and comes back is heard back when it was, after
    # short stops and long, and from a device quiet at first
    for stop, back in ((150, 158), (151, 190), (153, 1500), (0, 137)):
        for p in (0.0, 0.003):
            frame, off, _ = run(back / 100 + 2, lambda k: not stop <= k < back,
                                held(p), 48000)
            assert off < 0.03 and not (frame == -2).any(), (stop, back, p, off)
            assert (np.diff(frame[frame >= 0]) == 1).sum() >= (stop + 150) * 480 - 2
    # ...whatever is wrong with the first packets' stamps, with packets that
    # come in bunches, after they have played, and whether or not the device
    # goes on counting while it is quiet
    def quiet(k):
        return not 150 <= k < 230
    for name, how in (("the first three flagged",
                       dict(stamp=lambda k, t: (t, 4 * (230 <= k < 233)))),
                      ("the first 15 ms late",
                       dict(stamp=lambda k, t: (t + 0.015 * (k == 230), 0))),
                      ("the last 15 ms late",
                       dict(stamp=lambda k, t: (t + 0.015 * (k == 149), 0))),
                      ("three at a time", dict(arrive=lambda k: 0.01 * (2 - k % 3))),
                      ("five at a time", dict(arrive=lambda k: 0.01 * (4 - k % 5))),
                      ("not counted", dict(count=lambda k: 480 * (k - 80 * (k >= 230))))):
        frame, off, logs = run(5, quiet, held(0), **how)
        assert off < 0.03 and not (frame == -2).any(), (name, off)
        silent = (frame[np.argmax(frame >= 0):] == -1).sum()
        assert silent == 80 * 480, (name, silent / 480)
    # ...and by a reader held up for 0.6 s as the sound returns
    late = [0.6]
    hold = lambda: late.pop() if late and ac.time.now > 1001.9 else 0.0
    frame, off, _ = run(5, lambda k: not 100 <= k < 200, hold, 48000)
    assert not late and off < 0.03 and not (frame == -2).any(), (late, off)
    print("held-up reader, stops and returns: every sample counted to its place")

    # 20b. the monitor keeps the place of what a source says it lost
    def take(blocks):
        """(sound, monitor, log) from (level, samples lost before it) blocks."""
        logs = []
        mon = AudioMonitor("loopback", sr=SR, keep=1e6, log=logs.append)
        t = 50.0
        for level, lost in blocks:
            t += lost / SR + 0.01
            mon._take(np.full(SR // 100, level, np.float32), t, lost)
            mon._say_lost("x")
        return mon._slice(0, mon._total), mon, logs

    ok, lost = (0.1, 0), (0.1, 160)
    x, mon, logs = take([ok, ok, lost, ok])
    assert x.size == 6 * 80 and np.array_equal(np.abs(x[160:320]),
                                               np.full(160, ac.FILLER, np.float32))
    assert abs(x[160:320].sum()) < 1e-9 and abs(mon.stamp(0) - 50.0) < 1e-9
    assert logs == ["listening to x: sound lost 1 time, 20 ms in all, the computer being too "
                    "busy to fetch it - its place is kept"], logs
    # a hole too long to bridge stays one, and a recording across it is refused
    x, mon, logs = take([ok, (0.1, 3200), ok])
    assert x.size == 3 * 80 and not logs and mon.stamp(80) - mon.stamp(0) > 0.4
    # in a stream that is silent, or stops or returns there, a hole is silence
    for blocks in ([(0.0, 0), (0.0, 160)], [ok, (0.0, 160)], [(0.0, 0), lost]):
        x, _, _ = take(blocks)
        assert x.size == 4 * 80 and not x[80:240].any(), blocks
    print("lost sound: its place kept, as the source counts it; the log at once, then once "
          "a minute")

    # 21. Windows is asked for that second; elsewhere a block size would hold
    # sound back, so none is given
    asked = []
    mic = types.SimpleNamespace(name="Speakers", recorder=lambda **kw: asked.append(kw))
    saved = ac.IS_WINDOWS
    try:
        for ac.IS_WINDOWS in (True, False):
            ac.LoopbackSource(mic).recorder(48000)
    finally:
        ac.IS_WINDOWS = saved
    assert asked == [{"samplerate": 48000, "blocksize": 48000}, {"samplerate": 48000}], asked
    # which speaker each channel is comes from the device, if it says
    for layout, want in ((lambda rec: (0x63F, SR), 0x63F), (None, None)):   # the fake has none
        with ac.PlayoutRecorder(FakeWasapi(channels=8), SR, hook=fake_hook, layout=layout) as rec:
            assert rec.channel_mask == want, rec.channel_mask

    # 21b. with no stamps to be had, that second would bring soundcard's
    # made-up zeros and the sound they stand for: its own buffer is taken
    opened, logs = [], []

    class Plain(FakeWasapi):
        def __init__(self, **kw):
            super().__init__()
            self.asked, self.open = kw, None

        def __enter__(self):
            self.open = True
            return super().__enter__()

        def __exit__(self, *exc):
            self.open = False

    def recorder(**kw):
        opened.append(Plain(**kw))
        return opened[-1]

    def no_hook(rec, note):
        raise AttributeError("no _ppCaptureClient")
    mic = types.SimpleNamespace(name="Speakers", recorder=recorder)
    saved, ac.IS_WINDOWS = ac.IS_WINDOWS, True
    try:
        with ac.LoopbackSource(mic, hook=no_hook, log=logs.append).recorder(SR) as rec:
            assert [r.asked for r in opened] == [{"samplerate": SR, "blocksize": SR},
                                                 {"samplerate": SR}], opened
            assert [r.open for r in opened] == [False, True] and rec.rec is opened[1]
            assert rec.record_stamped(160)[0].shape == (160, 2) and rec.lost == 0
        assert not opened[1].open and any("no packet times" in m for m in logs), logs
    finally:
        ac.IS_WINDOWS = saved


def default_output_tests():
    """No device named: the monitor goes where the default output goes."""
    import audio_capture as ac

    class Speaker(FakeDevice):
        def __init__(self, level, moved):
            super().__init__(jitter=0.002)
            self.level, self.moved, self.name = level, moved, f"speaker {level}"

        def record(self, numframes):
            self.lost = 400 if opened[1:] and self.n == 0 else 0
            return 0 * super().record(numframes) + self.level

    opened, asked, logs = [], [], []
    default = [0.1]

    def source():
        level = default[0]

        def moved():
            asked.append(threading.current_thread())
            if default[0] is None:
                raise OSError("no default output just now")
            return default[0] != level
        opened.append(Speaker(level, moved))
        return opened[-1], "hint"

    saved, ac.FOLLOW_S = ac.FOLLOW_S, 0.05
    mon = AudioMonitor("loopback", sr=SR, keep=30, source=source, log=logs.append)
    try:
        # 22. the same default, or none to be told of: the device is kept
        mark = mon.mark()
        first, _, _, lo = mon.capture_span(0.4, start=mark)
        assert np.allclose(first, 0.1) and lo == mark and len(opened) == 1 and len(asked) >= 4
        default[0] = None
        x, _, _, _ = mon.capture_span(0.4, start=lo + first.size)
        assert np.allclose(x, 0.1) and len(opened) == 1 and not logs, logs
        # another one: opened within a look, nothing of the old one left, and
        # a mark from before still good
        default[0] = 0.2
        time.sleep(0.3)
        x, _, t0, at = mon.capture_span(0.2, start=lo)
        assert len(opened) == 2 and np.allclose(x, 0.2), (len(opened), x[:3], x[-3:])
        assert at > lo + first.size and mon.running()
        assert abs(t0 - opened[1].true_time(at - mon._first)) < 0.05
        assert logs == ["listening to speaker 0.1: no longer the default sound output - "
                        "going over to the new one"], logs
        # its first block follows nothing, whatever it says was lost before it
        assert np.allclose(mon._blocks[0][2], 0.2) and mon._first == mon._blocks[0][0] - 160
        assert set(asked) == {mon._thread}, "asked on another thread than the device's own"
    finally:
        mon.stop()
        ac.FOLLOW_S = saved
    print("default output: followed when it changes, kept when nothing can be told")


class ClockedDevice(FakeDevice):
    """Blocks of 20 ms, each dated exactly. Sample n is n + 1000 and is
    heard at t_dev + n / SR. held: (from, until), s from its start, in which
    it hands nothing over; what was heard meanwhile then comes at once."""

    lost = 0
    name = "clocked"

    def __init__(self, held=(0, 0), moved=None):
        super().__init__(jitter=0.0)
        self.held = held
        if moved is not None:
            self.moved = moved

    def record_stamped(self, _=None):
        end = self.n + 160
        ready = self.true_time(end)
        if self.held[0] <= ready - self.t_dev < self.held[1]:
            ready = self.t_dev + self.held[1]
        time.sleep(max(0.0, ready - time.perf_counter()))
        data = np.arange(self.n, end, dtype=np.float32) + 1000
        t, self.n = self.true_time(end), end
        return data, t


def mark_tests():
    """A mark is a promise: sound from after this moment."""
    # 23. taken while the reader is held up, with sound from before it still
    # on its way
    dev = ClockedDevice(held=(0.3, 0.8))
    mon = monitor_for(dev)
    try:
        mon.capture(0.1)
        time.sleep(max(0.0, dev.t_dev + 0.7 - time.perf_counter()))
        called = time.perf_counter()
        mark = mon.mark()
        x, _, t0, lo = mon.capture_span(0.2, start=mark, timeout=3.0)
        late = t0 - called
        assert lo == mark and -1e-6 < late < 0.05, f"marked {1000 * late:+.0f} ms from now"
        assert np.array_equal(x, np.arange(lo, lo + x.size) + 1000.0)
        # and with nothing held up it is the next sample, or all but
        time.sleep(0.1)
        called = time.perf_counter()
        assert 0 <= dev.true_time(mon.mark()) - called < 0.03
        # a source that has gone quiet altogether is not waited for longer
        # than sound can have been held
        with mon._cond:
            total = mon._total
            mon._blocks = type(mon._blocks)((e, t - 60.0, b) for e, t, b in mon._blocks)
        assert mon.mark() - total <= 2 * SR
    finally:
        mon.stop()
    print("marks: from this moment on, also while the reader is behind")


def unplugged_tests():
    """The default output is pulled out while a capture is waiting."""
    import audio_capture as ac

    class Pulled(ClockedDevice):
        def __init__(self, level):
            super().__init__(moved=self.check)
            self.level, self.gone = level, False

        def check(self):
            if default[0] is None:
                raise OSError("no default output just now")
            return default[0] != self.level

        def record_stamped(self, _=None):
            if self.gone:
                raise RuntimeError("Error 0x88890004")
            data, t = super().record_stamped()
            return 0 * data + self.level, t

        def __exit__(self, *exc):
            if self.gone:
                raise RuntimeError("Error 0x88890004")      # as soundcard's does

    opened, logs, default = [], [], [0.1]

    def source():
        opened.append(Pulled(default[0]))
        return opened[-1], "hint"

    # 24. Windows takes a moment to name the next one: the capture goes on there
    saved, ac.UNPLUG_WAIT = ac.UNPLUG_WAIT, 1.0
    mon = AudioMonitor("loopback", sr=SR, keep=30, source=source, log=logs.append)
    try:
        mon.capture(0.1)
        got = []
        t = threading.Thread(target=lambda: got.append(mon.capture(0.5, start=mon.mark())[0]))
        t.start()
        time.sleep(0.1)
        default[0], opened[0].gone = None, True
        time.sleep(0.3)
        default[0] = 0.2
        t.join(5)
        assert got and np.allclose(got[0], 0.2) and len(opened) == 2, (got, len(opened))
        assert mon.running() and len(logs) == 1 and "gone (Error 0x88890004)" in logs[0], logs
        # with no other one to go to, it is an error, as before
        ac.UNPLUG_WAIT = 0.2
        opened[1].gone = True
        try:
            mon.capture(0.5, start=mon.mark(), timeout=3.0)
            raise AssertionError("a failed device was not reported")
        except RuntimeError as e:
            assert "0x88890004" in str(e), e
    finally:
        mon.stop()
        ac.UNPLUG_WAIT = saved
    print("unplugged: the capture in hand goes on at the new default output")


def com_test():
    """soundcard first used on a thread that then ends still works from the
    next one (Windows: COM went with the thread, "Error 0x800401f0")."""
    import os
    import subprocess
    import sys

    if sys.platform != "win32":
        return
    code = """
import threading, audio_capture as ac
got = []
def look():
    try:
        got.append(type(ac.list_speakers()))
    except Exception as e:
        got.append(str(e))
for _ in range(2):
    t = threading.Thread(target=look)
    t.start()
    t.join()
assert got[0] == got[1], got
"""
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60,
                   cwd=os.path.dirname(os.path.abspath(__file__)))
    print("soundcard: usable from a second thread after the first has ended")


def windows_source_tests():
    """Listen to on Windows opens a speaker's loopback through
    PlayoutRecorder; the host's microphone is opened as before."""
    import sys
    import types

    import audio_capture as ac

    class Dev:
        def __init__(self, name, loopback=False):
            self.name, self.loopback, self.id = name, loopback, "id of " + name

        def recorder(self, samplerate, blocksize=None):
            return FakeWasapi()

    speakers = [Dev("Speakers (Realtek(R) Audio)"), Dev("Headphones (Razer Nari)")]
    mics = [Dev("Microphone (Razer Nari)")]
    fake_sc = types.SimpleNamespace(
        all_speakers=lambda: list(speakers), default_speaker=lambda: speakers[0],
        all_microphones=lambda: list(mics), default_microphone=lambda: mics[0],
        get_microphone=lambda name, include_loopback=False: Dev(name, include_loopback))
    saved = sys.modules.get("soundcard"), ac.IS_MAC
    sys.modules["soundcard"] = fake_sc
    ac.IS_MAC = False
    try:
        src, hint = ac._open_source("loopback", "")
        assert isinstance(src, ac.LoopbackSource), src
        assert src.mic.loopback and src.name == "Speakers (Realtek(R) Audio)"
        assert "Realtek" in hint
        # the default output is followed; a device picked by name is kept
        moved = src.recorder(SR).moved
        assert moved() is False
        speakers.reverse()
        assert moved() is True
        speakers.reverse()
        src, _ = ac._open_source("loopback", "nari")
        assert isinstance(src, ac.LoopbackSource) and src.name == "Headphones (Razer Nari)"
        assert src.recorder(SR).moved is None
        src, _ = ac._open_source("mic", "")
        assert not isinstance(src, ac.LoopbackSource) and src.name.startswith("Microphone")
    finally:
        if saved[0] is not None:
            sys.modules["soundcard"] = saved[0]
        else:
            sys.modules.pop("soundcard", None)
        ac.IS_MAC = saved[1]
    print("listen-to on Windows: loopbacks dated by playout, the mic as before")


if __name__ == "__main__":
    main()
