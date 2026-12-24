"""A whole watch party on localhost: relay, host, viewer - end to end.

Real relay process, real HostSession and ViewerSession threads, real
fingerprints; only the edges are simulated. The host's microphone and
the viewer's loopback are fake devices playing the same synthetic voice,
the viewer's a known STREAM_DELAY later, both on the true perf_counter
clock. Internet time is skipped (both ends share this machine's clock).

Checks the things that only show up with everything running:
- the viewer verifies its copy and measures the stream delay from the
  host's voice, to within tens of milliseconds, at production settings;
- the viewer's player follows the host's timeline, delayed by that delay
  and shifted by the user's nudge;
- a dropped host connection resumes the same room, a dropped viewer
  connection rejoins it, and the session carries on;
- leaving stops everything (no microphone left open), and ends the room
  even when the host leaves in the middle of reconnecting.
"""

import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import wave

import numpy as np
import imageio_ffmpeg

import audio_capture
import audio_matcher
import fingerprint
import hosting
import matcher
import session
import test_fingerprint
import test_relay

SR = 16000
STREAM_DELAY = 3.37
FILM_START = 20.0


class Voice:
    """A synthetic voice as a function of absolute perf_counter time."""
    def __init__(self, seconds=400):
        self.t0 = time.perf_counter() - 30.0
        self.x = test_fingerprint.synth(seconds, seed=42)

    def at(self, t_first, n):
        i = int(round((t_first - self.t0) * SR))
        return self.x[i:i + n].copy()


class Device:
    """A capture device whose sample n was heard at t_open + n/SR."""
    def __init__(self, voice, delay, opened):
        self.voice, self.delay = voice, delay
        self.n = 0
        self.opened = opened

    def __enter__(self):
        self.t_open = time.perf_counter()
        self.opened.append(self)
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False

    def record(self, numframes):
        ready = self.t_open + (self.n + numframes) / SR
        wait = ready - time.perf_counter()
        if wait > 0:
            time.sleep(wait)
        out = self.voice.at(self.t_open + self.n / SR - self.delay, numframes)
        self.n += numframes
        return out


class Player:
    """Follows sync_seek exactly; records what it was told."""
    def __init__(self):
        self.anchor = None
        self.playing = False
        self.lock = threading.Lock()

    def pos_at(self, perf):
        with self.lock:
            if self.anchor is None:
                return None
            p, t = self.anchor
            return p + (perf - t if self.playing else 0.0)

    def time(self):
        return self.pos_at(time.perf_counter())

    def clock(self):
        now = time.perf_counter()
        return None if not self.playing else (self.pos_at(now), now)

    def heading(self, at):
        return None             # it gets where it is told at once

    def is_playing(self):
        return self.playing

    def sync_seek(self, match_t, t0, offset, waiting=None):
        now = time.perf_counter()
        with self.lock:
            self.anchor = (match_t + (now - t0) + offset, now)
            self.playing = True

    def pause(self):
        now = time.perf_counter()
        p = self.pos_at(now)
        with self.lock:
            self.anchor, self.playing = (p, now), False

    def seek(self, t):
        with self.lock:
            self.anchor = (t, time.perf_counter())

    def set_mute(self, m):
        pass


class LocalClock(session.SharedClock):
    """Both ends on this machine already share a clock - no NTP."""
    def sync(self, samples=4):
        self.synced = True
        return self.offset


def make_film(path):
    x = test_fingerprint.synth(90, seed=11)
    wav = path + ".wav"
    with wave.open(wav, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(SR)
        f.writeframes((x * 32767).astype(np.int16).tobytes())
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-y",
                    "-i", wav, "-c:a", "aac", "-b:a", "96k", path],
                   check=True, capture_output=True)


def wait(cond, timeout, what):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


def check_unit_regressions():
    """Focused fast regression checks for session.py fixes:
    trailing silence, verify_media clamping/errors, self-ended link closing,
    _listen_loop shutdown race, _voice_loop restart, _connect stop/early-leave,
    and malformed host inbox messages."""
    # 1. trailing_silence_start / silence_start
    loud = np.full(int(1.0 * SR), 0.2, np.float32)
    zero = np.zeros(int(1.0 * SR), np.float32)
    half_zero = np.zeros(int(0.5 * SR), np.float32)
    half_loud = np.full(int(0.5 * SR), 0.2, np.float32)
    # all silent -> 0.0
    assert session.trailing_silence_start(np.zeros(int(4.0 * SR), np.float32), SR) == 0.0
    assert session.silence_start(np.zeros(int(4.0 * SR), np.float32), SR) == 0.0
    # leading 1.5 s silence + 2.5 s sound (resumed!) -> None
    resumed = np.concatenate([zero, half_zero, loud, loud, half_loud])
    assert session.trailing_silence_start(resumed, SR) is None
    # mid-clip 1.5 s silence surrounded by sound -> None
    mid = np.concatenate([loud, zero, half_zero, loud, half_loud])
    assert session.trailing_silence_start(mid, SR) is None
    # 2.0 s sound + 2.0 s trailing silence -> 2.0
    paused = np.concatenate([loud, loud, zero, zero])
    assert session.trailing_silence_start(paused, SR) == 2.0
    # 3.5 s sound + 0.5 s trailing silence (< min_run 1.0) -> None
    short_tail = np.concatenate([loud, loud, loud, half_loud, half_zero])
    assert session.trailing_silence_start(short_tail, SR) is None
    # partial loud remainder at end cancels trailing silence
    with_tail = np.concatenate([np.zeros(int(4.0 * SR), np.float32),
                                np.full(100, 0.2, np.float32)])
    assert session.trailing_silence_start(with_tail, SR) is None
    print("silence_start: trailing scan preserves resumed audio and ignores mid-clip silence")

    # 2. verify_media short-clip non-negative seek, duration mismatch, inconsistent offset
    real_probe = audio_matcher.probe
    real_decode = audio_matcher.decode_audio
    real_align = fingerprint.fine_align
    try:
        seeks = []
        audio_matcher.probe = lambda path: (30.0, 24.0)   # shorter than VERIFY_WINDOW (45 s)
        def rec_decode(path, t0, dur):
            seeks.append(t0)
            return np.zeros(int(dur * SR), np.float32)
        audio_matcher.decode_audio = rec_decode
        fingerprint.fine_align = lambda hw, x, sr: (0.0, 0.05, 0.45)
        delta, ber = session.verify_media(np.zeros(100, np.uint16), "short.m4a")
        assert all(t >= 0.0 for t in seeks), seeks
        assert abs(delta) < 1e-6 and abs(ber - 0.05) < 1e-6

        # Duration mismatch > 600 s
        try:
            session.verify_media(np.zeros(100, np.uint16), "short.m4a", duration=3600.0)
            raise AssertionError("duration mismatch passed")
        except matcher.MatchError as e:
            assert "different cuts" in str(e), e

        # Inconsistent offsets > 1.0 s
        audio_matcher.probe = lambda path: (1000.0, 24.0)
        offsets = iter([10.0, 15.0, 10.0])
        audio_matcher.decode_audio = lambda path, t0, dur: np.zeros(100, np.float32)
        fingerprint.fine_align = lambda hw, x, sr: (next(offsets), 0.05, 0.45)
        try:
            session.verify_media(np.zeros(100, np.uint16), "cut.m4a")
            raise AssertionError("inconsistent offsets passed")
        except matcher.MatchError as e:
            assert "inconsistent offsets" in str(e), e
    finally:
        audio_matcher.probe = real_probe
        audio_matcher.decode_audio = real_decode
        fingerprint.fine_align = real_align
    print("verify_media: clamps short-clip seeks >= 0 and rejects mismatched/inconsistent cuts")

    # 3. Self-ended ViewerSession and HostSession close self.link
    class SpyLink:
        def __init__(self):
            self.sent = []
            self.closed = False

        def send(self, obj):
            self.sent.append(obj)

        def close(self):
            self.closed = True

    real_verify = session.verify_media
    try:
        spy_v = SpyLink()
        v = session.ViewerSession("ws://unused", "CODE", "film.m4a", Player(), queue.Queue())
        v.clock = LocalClock()
        v._join = lambda deadline: (spy_v, {"type": "joined"})
        # Queue fp_meta + fp_chunk so _run reaches verify_media
        words = np.array([1, 2, 3, 4], dtype=np.uint16)
        v.inbox.put({"type": "fp_meta", "chunks": 1, "words": 4, "duration": 100.0})
        v.inbox.put({"type": "fp_chunk", "i": 0, "data": session._b64(words)})
        session.verify_media = lambda *a: (_ for _ in ()).throw(
            matcher.MatchError("wrong copy"))
        v._run()
        assert spy_v.closed, "self-ended ViewerSession left link open"
        assert any(m.get("type") == "verified" and m.get("ok") is False for m in spy_v.sent)
    finally:
        session.verify_media = real_verify

    spy_h = SpyLink()
    h = session.HostSession("ws://unused", "film.m4a", queue.Queue())
    h.link = spy_h
    h._shutdown()
    assert spy_h.closed, "HostSession._shutdown left link open"
    print("self-ended sessions: _shutdown closes self.link")

    # 4. _listen_loop shutdown race: stopping during capture_span must NOT re-call mark()
    real_mon = session.audio_capture.AudioMonitor
    try:
        entered = threading.Event()
        stopped_ev = threading.Event()
        marks, stops = [0], [0]

        class BlockingMonitor:
            sr = SR
            def mark(self):
                marks[0] += 1
                return 0

            def capture_span(self, *a, **kw):
                entered.set()
                stopped_ev.wait(5.0)
                raise RuntimeError("stopped")

            def last_stamp(self):
                return None

            def stop(self):
                stops[0] += 1
                stopped_ev.set()

        session.audio_capture.AudioMonitor = lambda *a, **kw: BlockingMonitor()
        host_r = session.HostSession("ws://unused", "film.m4a", queue.Queue())
        host_r.clock = LocalClock()
        th = threading.Thread(target=host_r._listen_loop, daemon=True)
        th.start()
        assert entered.wait(2.0)
        host_r.stop()
        th.join(2.0)
        assert not th.is_alive()
        assert marks[0] == 1, f"mark() called again after stop: {marks[0]}"
        assert stops[0] >= 1
        assert host_r._register_monitor("loopback", None) is None
    finally:
        session.audio_capture.AudioMonitor = real_mon
    print("_listen_loop shutdown: no monitor re-open after stop()")

    # 5. _voice_loop restart when k is None and mon._total > 0 waits for mark, not 0
    real_mon = session.audio_capture.AudioMonitor
    try:
        sent_voice = []
        sent_ev = threading.Event()
        rng = np.random.default_rng(3)

        class FastDevice:
            def __enter__(self):
                self.t0 = time.perf_counter()
                self.n = 0
                return self

            def __exit__(self, *a):
                return False

            def record_stamped(self, numframes):
                # dated by the device: by arrival, a busy computer's late
                # blocks were a gap in the recording. And four times as fast
                # as it plays, by the clock: a sleep of 5 ms a block can take
                # 40 on a Mac, and was then slower than it plays
                self.n += numframes
                time.sleep(max(0.0, self.t0 + self.n / (4.0 * SR) - time.perf_counter()))
                hiss = 0.001 * rng.standard_normal(numframes).astype(np.float32)
                return hiss, self.t0 + self.n / SR

        pre_mon = real_mon("mic", None, sr=SR, keep=30,
                           source=lambda: (FastDevice(), None))
        pre_mon.mark()
        assert pre_mon.wait_for(0, 2.0)
        pre_mon.stop()
        assert pre_mon._total > 0 and not pre_mon.running()
        waited_for = []
        orig_wait_for = pre_mon.wait_for

        def spy_wait_for(frame, timeout):
            waited_for.append(frame)
            return orig_wait_for(frame, timeout)

        pre_mon.wait_for = spy_wait_for
        session.audio_capture.AudioMonitor = lambda *a, **kw: pre_mon
        real_vc = session.VOICE_CHUNK
        session.VOICE_CHUNK = 0.5
        try:
            vh = session.HostSession("ws://unused", "film.m4a", queue.Queue())
            vh.clock = LocalClock()
            stamped = []            # each block's t0, and the clock as it came
            def fake_send(obj):
                sent_voice.append(obj)
                stamped.append((obj["t0"], vh.clock.utc()))
                if len(sent_voice) == 1:
                    vh.clock.offset += 900.0        # the clock is put right
                    return
                sent_ev.set()
                vh.stop_flag.set()
            vh._send = fake_send
            th = threading.Thread(target=vh._voice_loop, daemon=True)
            th.start()
            assert sent_ev.wait(5.0), "restarted _voice_loop failed to emit voice"
            vh.stop()
            th.join(2.0)
            assert waited_for and waited_for[0] > 0, f"wait_for got {waited_for} instead of mark > 0"
            # the microphone heard its own hiss: that goes out as nothing heard
            words = np.concatenate([session._unb64(m["data"]) for m in sent_voice])
            assert len(words) == 4 and not words.any(), words
            # and a clock stepped 15 minutes does not have 15 minutes of
            # voice made up for it, out of what the monitor still holds
            for t0, utc in stamped:
                assert abs(utc - t0) < 10.0, stamped
        finally:
            session.VOICE_CHUNK = real_vc
    finally:
        session.audio_capture.AudioMonitor = real_mon
    print("_voice_loop restart: waits on mark (not 0) when _total > 0")

    # 6. _connect respects stop promptly during reply wait; early Leave suppresses bogus error
    real_link = session.Link
    try:
        class SilentLink:
            def __init__(self, url, inbox):
                self.closed = False
            def send(self, obj):
                pass
            def close(self):
                self.closed = True
        session.Link = SilentLink
        stop_ev = threading.Event()
        threading.Timer(0.1, stop_ev.set).start()
        t0 = time.monotonic()
        try:
            session._connect("ws://unused", queue.Queue(), {"type": "join"},
                             ("joined",), stop_ev, time.monotonic() + 20)
            raise AssertionError("_connect succeeded unexpectedly")
        except RuntimeError:
            pass
        dt = time.monotonic() - t0
        assert dt < 1.5, f"_connect stalled during reply wait: {dt:.2f}s"
    finally:
        session.Link = real_link

    q_early = queue.Queue()
    he = session.HostSession("ws://127.0.0.1:1", "film.m4a", q_early)
    he.clock = LocalClock()
    he.clock.sync = lambda *a: he.stop_flag.set() or 0.0
    he._run()
    msgs = drain(q_early)
    assert not any("could not reach" in m or "Host session error" in m for m in msgs), msgs
    print("_connect & early Leave: prompt cancel and no spurious relay error")

    # 7. HostSession._run ignores malformed viewers message without dying
    real_fp = fingerprint.fingerprint_file
    real_probe2 = audio_matcher.probe
    real_conn = session._connect
    real_mon2 = session.audio_capture.AudioMonitor
    try:
        fingerprint.fingerprint_file = lambda path: np.array([1, 2, 3, 4], np.uint16)
        audio_matcher.probe = lambda path: (100.0, 24.0)
        spy_link = SpyLink()
        session._connect = lambda *a, **kw: (spy_link, {"type": "created", "code": "ABCD-EFGH", "token": "t"})
        class NoopMon:
            sr = SR
            def running(self): return False
            def stop(self): pass
        session.audio_capture.AudioMonitor = lambda *a, **kw: NoopMon()
        hq2 = queue.Queue()
        hm = session.HostSession("ws://unused", "film.m4a", hq2,
                                 position_source=lambda: (0.0, False))
        hm.clock = LocalClock()
        hm.inbox.put({"type": "viewers", "n": "not-a-number"})
        hm.inbox.put({"type": "viewers", "n": 3})
        th = threading.Thread(target=hm._run, daemon=True)
        th.start()
        wait(lambda: hm.viewers == 3, 3.0, "valid viewers count after malformed one")
        hm.stop()
        th.join(2.0)
        assert not any("Host session error" in m for m in drain(hq2))
    finally:
        fingerprint.fingerprint_file = real_fp
        audio_matcher.probe = real_probe2
        session._connect = real_conn
        session.audio_capture.AudioMonitor = real_mon2
    print("HostSession._run: ignores malformed viewers message")
    check_viewer_news_is_paced(SpyLink)
    check_relay_date()
    check_no_internet_time()


def check_viewer_news_is_paced(SpyLink):
    """A relay from before viewers were held to one verdict passes on all a
    viewer sends: one put 6,700 lines a second into the window's queue. The
    host says the latest, once a second."""
    real = fingerprint.fingerprint_file, audio_matcher.probe, session._connect, \
        session.audio_capture.AudioMonitor
    try:
        fingerprint.fingerprint_file = lambda path: np.array([1, 2, 3, 4], np.uint16)
        audio_matcher.probe = lambda path: (100.0, 24.0)
        session._connect = lambda *a, **kw: (SpyLink(), {
            "type": "created", "code": "ABCD-EFGH", "token": "t"})

        def no_mic(*a, **kw):
            raise RuntimeError("no microphone in this test")
        session.audio_capture.AudioMonitor = no_mic
        q = queue.Queue()
        h = session.HostSession("ws://unused", "film.m4a", q, position_source=lambda: (0.0, False))
        h.clock = LocalClock()
        h._voice_loop = lambda: None
        t0 = time.monotonic()
        threading.Thread(target=h._run, daemon=True).start()
        for i in range(20000):
            h.inbox.put({"type": "verified", "ok": False, "viewers": 3})
        h.inbox.put({"type": "viewers", "n": 7})
        wait(lambda: any("7 viewer(s)" in m for m in drain(q)), 20, "the last of the news")
        lines = [m for m in drain(q) if "iewer" in m and "Waiting" not in m]
        assert len(lines) <= 2 + (time.monotonic() - t0) / session.VIEWER_LINE_EVERY, len(lines)
        assert h.viewers == 7
        h.stop()
        print(f"host: 20,001 messages from viewers, {len(lines)} lines for the window")
    finally:
        (fingerprint.fingerprint_file, audio_matcher.probe, session._connect,
         session.audio_capture.AudioMonitor) = real


def check_relay_date():
    """The relay's Date is whole seconds, cut short, so on average half a
    second behind; it was made somewhere between asking and being answered."""
    date = types.SimpleNamespace(response=types.SimpleNamespace(
        headers={"Date": "Wed, 23 Dec 2026 10:00:00 GMT"}))
    offset, give = session._dated(date, 100.0, 100.4)
    assert abs(offset + 100.2 - (1798020000 + 0.5)) < 1e-6, offset + 100.2
    assert abs(give - 0.7) < 1e-9, give
    for bad in ({}, {"Date": "yesterday"}):
        date.response.headers = bad
        assert session._dated(date, 100.0, 100.4) is None, bad


def check_no_internet_time():
    """Where UDP port 123 is blocked there was no party at all. The relay's
    answer to the websocket's opening carries the time, on every relay
    released, and both ends go by it."""
    def blocked(server):
        raise OSError("blocked")

    real = fingerprint.fingerprint_file, audio_matcher.probe, session.diagnostics.log
    relay = hosting.LocalRelay()
    host = viewer = None
    logged = []
    try:
        session.diagnostics.log = lambda message, echo=True: logged.append(message)
        fingerprint.fingerprint_file = lambda path: np.array([1, 2, 3, 4], np.uint16)
        audio_matcher.probe = lambda path: (100.0, 24.0)
        url = f"ws://127.0.0.1:{relay.start()}"
        hq, vq = queue.Queue(), queue.Queue()
        host = session.HostSession(url, "film.m4a", hq, position_source=lambda: (0.0, False))
        host.clock = session.SharedClock(query=blocked)
        host._voice_loop = lambda: None
        host.start()
        wait(lambda: any("Session live" in m for m in drain(hq)), 20, "the room")
        viewer = session.ViewerSession(url, host.code, "film.m4a", Player(), vq)
        viewer.clock = session.SharedClock(query=blocked)
        viewer.start()
        wait(lambda: any("Waiting for session data" in m for m in drain(vq)), 20, "the join")
        for who, q in ((host, hq), (viewer, vq)):
            off = who.clock.utc() - time.time()
            assert who.clock.synced and abs(off) < 0.5 + who.clock.uncertainty, off
            assert any("UDP port 123" in m and "relay's clock" in m for m in drain(q)), drain(q)

        # a relay that gives no time: what is wrong is said, not "Host session error"
        real_dated, session._dated = session._dated, lambda *a: None
        try:
            v2 = session.ViewerSession(url, host.code, "film.m4a", Player(), queue.Queue())
            v2.clock = session.SharedClock(query=blocked)
            v2._run()
            assert "UDP port 123" in v2.last_said, v2.last_said
            assert len(logged) == 2 and "relay's clock" in logged[0], logged
        finally:
            session._dated = real_dated
        print("no internet time: host and viewer go by the relay's clock, and say so")
    finally:
        for s in (viewer, host):
            if s is not None:
                s.stop()
        relay.stop()
        fingerprint.fingerprint_file, audio_matcher.probe, session.diagnostics.log = real


def main():
    check_unit_regressions()

    tmp = tempfile.mkdtemp(prefix="test_session-")
    port = test_relay.free_port()
    url = f"ws://127.0.0.1:{port}"
    real_monitor = audio_capture.AudioMonitor
    real_clock = session.SharedClock
    real_verify_win = session.VERIFY_WINDOW
    relay = None
    host = viewer = None
    try:
        film = os.path.join(tmp, "film.m4a")
        make_film(film)

        voice = Voice()
        opened = []

        def monitor(kind, name=None, sr=None, keep=90.0, **kw):
            delay = 0.0 if kind == "mic" else STREAM_DELAY
            return real_monitor(
                kind, name, sr=SR, keep=keep,
                source=lambda: (Device(voice, delay, opened), None))

        session.audio_capture.AudioMonitor = monitor
        session.SharedClock = LocalClock
        # MEASURE_* stay at production values: a shorter probe and look-back
        # here once hid that no viewer under ~5 s behind, or in its first
        # ~80 s of a session, ever measured its delay
        session.VERIFY_WINDOW = 20.0

        relay = subprocess.Popen([sys.executable, "relay_server.py",
                                  "--port", str(port), "--host-grace", "20"],
                                 stdout=subprocess.DEVNULL)
        test_relay.wait_for_relay(port, proc=relay)
        # the host plays its film from FILM_START, in its own player
        t_start = time.perf_counter()

        def host_position():
            now = time.perf_counter()
            return FILM_START + (now - t_start), True, now

        hq, vq = queue.Queue(), queue.Queue()
        host = session.HostSession(url, film, hq, position_source=host_position,
                                   mic_name="fake", default_delay=8.0)
        host.start()
        wait(lambda: host.code is not None, 60, "the room")
        print(f"host: room {host.code}")

        player = Player()
        viewer = session.ViewerSession(url, host.code, film, player, vq)
        viewer.start()
        wait(lambda: viewer.verified, 60, "verification")
        print(f"viewer: verified, file offset {viewer.delta:+.3f}s")
        assert abs(viewer.delta) < 0.05, viewer.delta

        # the first probe starts about when the viewer's voice does,
        # usually too soon to reach 3.37 s back; and a young viewer uses
        # a delay only once a second probe agrees - ~50 s in all
        wait(lambda: viewer.delay is not None, 90, "a delay measurement")
        print(f"viewer: stream delay {viewer.delay:.3f}s (true {STREAM_DELAY}s)")
        assert abs(viewer.delay - STREAM_DELAY) < 0.05, viewer.delay

        # the player follows the host, STREAM_DELAY behind, plus a nudge
        viewer.offset = 0.4
        time.sleep(2.5)
        now = time.perf_counter()
        want = FILM_START + (now - t_start) - viewer.effective_delay() + 0.4
        got = player.pos_at(now)
        print(f"viewer: player at {got:.3f}, host-delayed target {want:.3f}")
        assert abs(got - want) < session.DRIFT_TOLERANCE + 0.05, (got, want)

        # connections drop; both ends come back to the same room
        code = host.code
        host.link.ws.close()
        wait(lambda: any("reconnected" in m for m in drain(hq)), 30,
             "the host to resume")
        viewer.link.ws.close()
        wait(lambda: any("Reconnected" in m for m in drain(vq)), 30,
             "the viewer to rejoin")
        assert host.code == code and not viewer.stop_flag.is_set()
        n_before = len(viewer.voice.blocks)
        wait(lambda: len(viewer.voice.blocks) > n_before, 15,
             "voice to flow again after reconnecting")
        print("reconnect: host resumed and viewer rejoined the same room")

        # leaving closes every device and ends the viewer's session - even
        # a Leave that lands while the host is reconnecting: the resume
        # already on its way still gets the room, on a link nothing else
        # would close, and viewers would wait on a host that had left
        real_send = session.Link.send

        def send(link, obj):
            real_send(link, obj)
            if obj.get("type") == "resume":
                session.Link.send = real_send
                host.stop()                 # Leave, before the relay answers

        session.Link.send = send
        try:
            host.link.ws.close()
            wait(lambda: viewer.stop_flag.is_set(), 10,
                 "the viewer to hear it ended")
        finally:
            session.Link.send = real_send
        viewer.stop()
        wait(lambda: all(getattr(d, "closed", False) for d in opened), 10,
             "every capture device to close")
        print(f"teardown: session ended, all {len(opened)} devices closed")
        print("SESSION TEST PASSED")
    finally:
        for s in (host, viewer):
            if s is not None:
                s.stop()
        if relay is not None:
            test_relay.stop_proc(relay)
        session.audio_capture.AudioMonitor = real_monitor
        session.SharedClock = real_clock
        session.VERIFY_WINDOW = real_verify_win
        shutil.rmtree(tmp, ignore_errors=True)


_seen = {}


def drain(q):
    """All session messages so far on q (kept, so repeated waits see them)."""
    seen = _seen.setdefault(q, [])      # (q itself: a new one can get an old one's id)
    while not q.empty():
        kind, *payload = q.get()
        if kind == "session":
            seen.append(payload[0])
    return seen


if __name__ == "__main__":
    main()
