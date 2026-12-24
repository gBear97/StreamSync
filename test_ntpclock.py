"""SNTP shared clock tests (ntpclock.py), with no internet access needed.

Drives _query() against a local loopback UDP fake NTP server to check valid
exchanges, random 64-bit transmit nonces, Era 1 (Feb 2036) rollover, IPv6,
and rejection of Kiss-o'-Death, alarm LI=3, non-server mode, wrong nonce,
zero/inverted timestamps, negative RTT, short packets, spoofed peer ports,
and timeouts. Also exercises SharedClock min-RTT selection, failover,
perf_counter conversion, and background resync_every()/stop().

Run: python3 test_ntpclock.py
"""

import math
import socket
import struct
import threading
import time
import types

import ntpclock


def _unix_to_ntp(t):
    ntp = t + ntpclock.NTP_EPOCH_DELTA
    sec = int(math.floor(ntp)) & 0xFFFFFFFF
    frac = int((ntp - math.floor(ntp)) * 2**32) & 0xFFFFFFFF
    return sec, frac


def build_reply(orig_nonce, t1_unix=None, t2_unix=None, *,
                li=0, vn=3, mode=4, stratum=2,
                sec1=None, frac1=0, sec2=None, frac2=0):
    if sec1 is None:
        sec1, frac1 = _unix_to_ntp(t1_unix)
    if sec2 is None:
        sec2, frac2 = _unix_to_ntp(t2_unix)
    b0 = ((li & 3) << 6) | ((vn & 7) << 3) | (mode & 7)
    header = struct.pack("!BBBBII4sII", b0, stratum & 0xFF, 0, 0, 0, 0, b"TEST", 0, 0)
    return header + orig_nonce + struct.pack("!IIII", sec1, frac1, sec2, frac2)


class FakeNTPServer:
    """Loopback UDP server returning whatever `handler(req, addr, sock)` builds."""

    def __init__(self, handler, af=socket.AF_INET):
        self._handler = handler
        self._sock = socket.socket(af, socket.SOCK_DGRAM)
        host = "::1" if af == socket.AF_INET6 else "127.0.0.1"
        self._sock.bind((host, 0))
        self.host = host
        self.port = self._sock.getsockname()[1]
        self.received = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        self._sock.settimeout(0.1)
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            self.received.append((data, addr))
            reply = self._handler(data, addr, self._sock)
            if reply is not None:
                try:
                    self._sock.sendto(reply, addr)
                except OSError:
                    break

    def stop(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(2)


def expect_error(label, fn):
    try:
        res = fn()
    except OSError:
        return
    raise AssertionError(f"{label}: expected OSError, got {res!r}")


def query_validation():
    true_offset = time.time() - time.perf_counter() + 7.25

    def valid_handler(req, addr, sock):
        now = time.perf_counter() + true_offset
        return build_reply(req[40:48], now, now)

    srv = FakeNTPServer(valid_handler)
    try:
        off1, rtt1 = ntpclock._query(srv.host, timeout=1.0, port=srv.port)
        off2, rtt2 = ntpclock._query(srv.host, timeout=1.0, port=srv.port)
        assert abs(off1 - true_offset) < 0.05, (off1, true_offset)
        assert 0.0 <= rtt1 < 0.5 and 0.0 <= rtt2 < 0.5, (rtt1, rtt2)
        assert len(srv.received) == 2
        req1, req2 = srv.received[0][0], srv.received[1][0]
        assert len(req1) == 48 and req1[0] == 0x1B
        assert req1[40:48] != b"\x00" * 8, "transmit nonce was zero"
        assert req1[40:48] != req2[40:48], "transmit nonces did not vary"
    finally:
        srv.stop()
    print("query: valid SNTP exchange with random 64-bit transmit nonce")

    # Reject malformed, KoD, alarm, wrong mode/nonce/timestamps, negative RTT
    now_s = lambda: time.time()
    bad_cases = [
        ("KoD stratum 0", lambda req, a, s: build_reply(
            req[40:48], sec1=0, sec2=0, stratum=0)),
        ("KoD stratum 0 with timestamps", lambda req, a, s: build_reply(
            req[40:48], now_s(), now_s(), stratum=0)),
        ("stratum 16", lambda req, a, s: build_reply(
            req[40:48], now_s(), now_s(), stratum=16)),
        ("LI=3 alarm", lambda req, a, s: build_reply(
            req[40:48], now_s(), now_s(), li=3)),
        ("mode 3 (client)", lambda req, a, s: build_reply(
            req[40:48], now_s(), now_s(), mode=3)),
        ("mode 5 (broadcast)", lambda req, a, s: build_reply(
            req[40:48], now_s(), now_s(), mode=5)),
        ("wrong originate nonce", lambda req, a, s: build_reply(
            bytes([req[40] ^ 0xFF]) + req[41:48], now_s(), now_s())),
        ("zero receive timestamp", lambda req, a, s: build_reply(
            req[40:48], t2_unix=now_s(), sec1=0)),
        ("zero transmit timestamp", lambda req, a, s: build_reply(
            req[40:48], t1_unix=now_s(), sec2=0)),
        ("t2 < t1", lambda req, a, s: build_reply(
            req[40:48], now_s(), now_s() - 0.5)),
        ("negative RTT", lambda req, a, s: build_reply(
            req[40:48], now_s(), now_s() + 10.0)),
        ("short packet", lambda req, a, s: b"\x1c" + 11 * b"\x00"),
        ("timeout (no reply)", lambda req, a, s: None),
    ]
    for label, handler in bad_cases:
        srv = FakeNTPServer(handler)
        try:
            expect_error(label, lambda: ntpclock._query(
                srv.host, timeout=0.15, port=srv.port))
        finally:
            srv.stop()
    print(f"query: rejected all {len(bad_cases)} invalid/malicious NTP responses")

    # Spoofed reply from a different UDP peer port is ignored by connected socket
    def spoof_handler(req, addr, sock):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as spoofer:
            spoofer.sendto(build_reply(req[40:48], now_s(), now_s()), addr)
        return None

    srv = FakeNTPServer(spoof_handler)
    try:
        expect_error("spoofed peer port", lambda: ntpclock._query(
            srv.host, timeout=0.15, port=srv.port))
    finally:
        srv.stop()
    print("query: spoofed reply from another UDP port ignored")


def era1_rollover():
    # RFC 4330 section 3: MSB 0 after Feb 7, 2036 maps to Era 1 (+2**32)
    before = ntpclock._ntp_to_unix(0xFFFFFFFF, 0)
    after = ntpclock._ntp_to_unix(1, 0)
    assert after - before == 2.0, (before, after)
    assert abs(before - (2**32 - 1 - ntpclock.NTP_EPOCH_DELTA)) < 1e-6

    want_unix = 2**32 + 100 - ntpclock.NTP_EPOCH_DELTA
    srv = FakeNTPServer(lambda req, a, s: build_reply(
        req[40:48], sec1=100, frac1=0, sec2=100, frac2=0))
    try:
        off, rtt = ntpclock._query(srv.host, timeout=1.0, port=srv.port)
        got_unix = time.perf_counter() + off
        assert abs(got_unix - want_unix) < 0.1, (got_unix, want_unix)
        assert rtt >= 0.0, rtt
    finally:
        srv.stop()
    print("era 1 rollover: Feb 2036 NTP wrap maps to 2036+, not 1900")


def ipv6_support():
    try:
        srv = FakeNTPServer(lambda req, a, s: build_reply(
            req[40:48], time.time(), time.time()), af=socket.AF_INET6)
    except OSError:
        print("ipv6: skipped (::1 UDP bind unavailable)")
        return
    try:
        off, rtt = ntpclock._query("::1", timeout=1.0, port=srv.port)
        assert abs((time.perf_counter() + off) - time.time()) < 0.1
        assert 0.0 <= rtt < 0.5
    finally:
        srv.stop()
    print("ipv6: _query works over ::1")


def shared_clock():
    # Min-RTT sample wins
    samples = iter([(100.0, 0.20), (100.5, 0.02), (101.0, 0.15), (99.0, 0.08)])
    clk = ntpclock.SharedClock(query=lambda server: next(samples))
    got = clk.sync(samples=4)
    assert got == 100.5 and clk.offset == 100.5
    assert clk.uncertainty == 0.01 and clk.synced is True
    print("SharedClock.sync: picks lowest-RTT sample")

    # Multi-server failover: first server fails, second succeeds, third untouched
    queried = []

    def failover(server):
        queried.append(server)
        if server == ntpclock.NTP_SERVERS[0]:
            raise OSError("unreachable")
        return (55.0, 0.04)

    clk2 = ntpclock.SharedClock(query=failover)
    clk2.sync(samples=3)
    assert clk2.offset == 55.0
    assert queried == [ntpclock.NTP_SERVERS[0]] + [ntpclock.NTP_SERVERS[1]] * 3, queried
    print("SharedClock.sync: fails over to next server")

    # All servers fail -> raises OSError, synced stays False
    clk3 = ntpclock.SharedClock(query=lambda s: (_ for _ in ()).throw(OSError("down")))
    expect_error("all NTP servers down", lambda: clk3.sync(samples=2))
    assert clk3.synced is False
    print("SharedClock.sync: raises OSError when all servers fail")

    # perf_to_utc / utc_to_perf are direct perf_counter shifts (no jitter)
    clk.offset = 1234.56789
    p = time.perf_counter()
    u1 = clk.perf_to_utc(p)
    u2 = clk.perf_to_utc(p)
    assert u1 == u2 and abs(u1 - (p + 1234.56789)) < 1e-12
    assert abs(clk.utc_to_perf(u1) - p) < 1e-12
    assert abs(clk.utc() - (time.perf_counter() + 1234.56789)) < 0.05
    print("SharedClock: perf_to_utc / utc_to_perf exact on perf_counter")

    # resync_every updates offset, survives errors keeping prior offset, stops cleanly
    phase = [0]
    calls = [0]
    updated = threading.Event()

    def scripted(server):
        calls[0] += 1
        if phase[0] == 0:
            return (50.0, 0.02)
        if phase[0] == 1:
            raise OSError("temporary blip")
        return (50.25, 0.02)

    clk4 = ntpclock.SharedClock(query=scripted)
    clk4.sync(samples=1)
    assert clk4.offset == 50.0
    phase[0] = 1
    clk4.resync_every(interval=0.04)
    try:
        # Let at least one failing resync run; offset must stay 50.0
        time.sleep(0.12)
        assert clk4.offset == 50.0, clk4.offset
        # Now let resync succeed
        phase[0] = 2
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if clk4.offset == 50.25:
                updated.set()
                break
            time.sleep(0.02)
        assert updated.is_set(), f"resync never updated offset ({clk4.offset})"
    finally:
        clk4.stop()
    time.sleep(0.05)
    after_stop = calls[0]
    time.sleep(0.15)
    assert calls[0] == after_stop, (after_stop, calls[0])
    print("SharedClock.resync_every: survives errors, updates, and stops cleanly")


def resync_keeps_the_better_clock():
    """A resync used to replace the clock whatever it was worth: one made
    over a busy uplink moved a good clock 60 ms, all at once."""
    real_time, now = ntpclock.time, [5000.0]
    ntpclock.time = types.SimpleNamespace(perf_counter=lambda: now[0], time=lambda: 1.7e9 + now[0],
                                          monotonic=lambda: now[0])
    try:
        answer = [(1000.002, 0.020)]
        clk = ntpclock.SharedClock(query=lambda server: answer[0])
        clk.sync()
        now[0] += 600.0
        answer[0] = (1000.060, 0.160)           # 80 ms at best, against 10 and 30 of drift
        assert clk.sync() == 1000.002 and clk.uncertainty == 0.010, clk.offset
        assert clk.utc() == now[0] + 1000.002

        # one as good as the clock has become is taken, a little at a time
        answer[0] = (1000.032, 0.060)
        assert clk.sync() == 1000.032 and clk.uncertainty == 0.030
        t0 = now[0]
        assert abs(clk.perf_to_utc(t0) - t0 - 1000.002) < 1e-9, "the clock stepped"
        assert abs(clk.perf_to_utc(t0 - 5.0) - t0 + 5.0 - 1000.002) < 1e-9, "the past moved"
        half = 0.015 / ntpclock.SLEW
        assert abs(clk.perf_to_utc(t0 + half) - t0 - half - 1000.017) < 1e-6
        for ahead in (-3.0, 1.0, half, 10 * half):
            perf = t0 + ahead
            assert abs(clk.utc_to_perf(clk.perf_to_utc(perf)) - perf) < 1e-8, ahead
        assert abs(clk.perf_to_utc(t0 + 10 * half) - t0 - 10 * half - 1000.032) < 1e-9

        # a clock that is wrong - the machine slept, and perf_counter() with
        # it - is put right by any measurement that says so, and at once
        now[0] += 1000.0
        answer[0] = (4600.0, 0.300)
        assert clk.sync() == 4600.0 and clk.utc() == now[0] + 4600.0
        assert clk.uncertainty == 0.150

        # ...unless a viewer has found the host's clock by it since (session
        # ._hear_clock): what it runs by is that the clock does not jump
        clk.steady = True
        answer[0] = (1000.0, 0.020)
        assert clk.sync() == 4600.0 and clk.utc() == now[0] + 4600.0
        answer[0] = (4600.1, 0.020)
        assert clk.sync() == 4600.1, "a steady clock is still corrected, gradually"

        # the relay's clock, good to half a second, gives way to a real one
        clk = ntpclock.SharedClock(query=lambda server: answer[0])
        assert clk.correct(1000.4, 0.55) and clk.synced and clk.utc() == now[0] + 1000.4
        answer[0] = (1000.0, 0.040)
        clk.sync()
        now[0] += 0.5 / ntpclock.SLEW
        assert abs(clk.utc() - now[0] - 1000.0) < 1e-6
    finally:
        ntpclock.time = real_time
    print("SharedClock: a worse resync is not taken, a better one is moved to gradually, "
          "a wrong clock is put right at once")


def multi_address_timeout_budget():
    # _order_addrs deduplicates and interleaves address families
    raw = [
        (socket.AF_INET6, socket.SOCK_DGRAM, 0, "", ("::1", 123, 0, 0)),
        (socket.AF_INET6, socket.SOCK_DGRAM, 0, "", ("::2", 123, 0, 0)),
        (socket.AF_INET6, socket.SOCK_DGRAM, 0, "", ("::1", 123, 0, 0)),  # dup
        (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("127.0.0.1", 123)),
        (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("127.0.0.2", 123)),
    ]
    ordered = ntpclock._order_addrs(raw)
    assert [x[4][0] for x in ordered] == ["::1", "127.0.0.1", "::2", "127.0.0.2"], ordered

    # 4 blackholed addresses share ONE timeout budget (~0.4 s, NOT 4 * 0.4 = 1.6 s),
    # the first two half of it each: no address is given less than that
    silent_srvs = [FakeNTPServer(lambda req, a, s: None) for _ in range(4)]
    good_srv = FakeNTPServer(lambda req, a, s: build_reply(
        req[40:48], time.time(), time.time()))
    real_getaddrinfo = ntpclock.socket.getaddrinfo
    try:
        blackholes = [
            (socket.AF_INET, socket.SOCK_DGRAM, 0, "", (s.host, s.port))
            for s in silent_srvs
        ]
        ntpclock.socket.getaddrinfo = lambda host, port, type=0: list(blackholes)
        t0 = time.monotonic()
        expect_error("all 4 blackholed", lambda: ntpclock._query("multi.test", timeout=0.4))
        dt = time.monotonic() - t0
        assert 0.3 <= dt < 0.85, f"multi-address timeout multiplied: {dt:.2f}s"
        assert [len(s.received) for s in silent_srvs] == [1, 1, 0, 0], \
            [len(s.received) for s in silent_srvs]

        # a blackholed address followed by a working address succeeds within one budget
        mixed = blackholes[:1] + [
            (socket.AF_INET, socket.SOCK_DGRAM, 0, "", (good_srv.host, good_srv.port))
        ]
        ntpclock.socket.getaddrinfo = lambda host, port, type=0: list(mixed)
        t0 = time.monotonic()
        off, rtt = ntpclock._query("multi.test", timeout=0.6)
        dt = time.monotonic() - t0
        assert dt < 0.65, dt
        assert abs((time.perf_counter() + off) - time.time()) < 0.1
        assert 0.0 <= rtt < 0.3

        # a slow link: the answer takes 0.45 s of a 1.0 s timeout, and the name has eight
        # addresses. An even share each (0.125 s) gave up on every one before it came.
        def slow(req, a, s):
            time.sleep(0.45)
            return build_reply(req[40:48], time.time(), time.time())
        slow_srv = FakeNTPServer(slow)
        silent_srvs.append(slow_srv)
        eight = [(socket.AF_INET, socket.SOCK_DGRAM, 0, "", (slow_srv.host, slow_srv.port))] \
            + 2 * blackholes[:3] + blackholes[3:]
        assert len(eight) == 8
        ntpclock.socket.getaddrinfo = lambda host, port, type=0: list(eight)
        t0 = time.monotonic()
        off, rtt = ntpclock._query("multi.test", timeout=1.0)
        assert 0.4 <= time.monotonic() - t0 < 0.9 and 0.4 <= rtt < 0.9, (time.monotonic() - t0, rtt)
    finally:
        ntpclock.socket.getaddrinfo = real_getaddrinfo
        for s in silent_srvs:
            s.stop()
        good_srv.stop()
    print("multi-address: overall timeout budget enforced, fallback succeeds, a slow answer is waited for")


def main():
    query_validation()
    era1_rollover()
    ipv6_support()
    multi_address_timeout_budget()
    shared_clock()
    resync_keeps_the_better_clock()
    print("NTPCLOCK TEST PASSED")


if __name__ == "__main__":
    main()
