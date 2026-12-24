"""Shared wall clock via SNTP.

Both session ends measure their offset against internet time servers and
timestamp everything in corrected UTC, so a host hint like "position
5017.2 at T" means the same instant on every machine. The system clock is
never changed - we only measure how far off it is.

The correction is measured against time.perf_counter(), not time.time():
the OS's own time service steps the system clock whenever it decides it
has drifted, and a correction measured against the old system time was
wrong by exactly that step for the rest of the session. perf_counter()
never steps and avoids Windows' 15.6 ms monotonic() quantization, so
audio and player timestamps convert directly without jitter. Its rate is
only as good as the machine's crystal (tens of ppm - a few hundred ms
over a two-hour film), so sessions call resync_every() to re-measure
periodically. A later measurement replaces the one in use only if it is
the better of the two by then, and the change is made gradually: a party's
films are placed by this clock, and a step in it is a jump in all of them.
"""

import os
import socket
import struct
import threading
import time

NTP_SERVERS = ["time.google.com", "pool.ntp.org", "time.windows.com"]
NTP_EPOCH_DELTA = 2208988800  # seconds between 1900 (NTP) and 1970 (Unix)
RESYNC_INTERVAL = 600.0
DRIFT_PPM = 50e-6           # how fast a correction goes stale: a poor crystal's error
# A correction moves to a new measurement this fast (0.2 ms a second), so that
# a viewer's stream delay, measured against the same clock every 25 s, keeps
# up with it. Further off than STEP_OVER it steps: that is not drift but a
# machine that slept, whose perf_counter() may have stopped meanwhile.
SLEW = 2e-4
STEP_OVER = 1.0


def _ntp_to_unix(sec, frac):
    """Convert a 32.32 NTP timestamp to Unix seconds, handling the RFC 4330
    Era 0 -> Era 1 rollover (Feb 2036: MSB 0 maps to 2036-2104)."""
    if sec < 0x80000000:
        sec += 2**32
    return sec - NTP_EPOCH_DELTA + frac / 2**32


def _order_addrs(infos):
    """Deduplicate and interleave address families (e.g. IPv6 and IPv4),
    preserving resolver order within each family so a blackholed family
    still reaches the other within the same query timeout."""
    seen, buckets = set(), {}
    for info in infos:
        key = (info[0], info[4])
        if key in seen:
            continue
        seen.add(key)
        buckets.setdefault(info[0], []).append(info)
    ordered = []
    groups = list(buckets.values())
    while groups:
        nxt = []
        for g in groups:
            ordered.append(g.pop(0))
            if g:
                nxt.append(g)
        groups = nxt
    return ordered


def _query(server, timeout=2.0, port=123):
    """One SNTP exchange. Returns (offset_s, roundtrip_s), where offset
    maps time.perf_counter() to UTC: utc = perf_counter() + offset."""
    infos = _order_addrs(socket.getaddrinfo(server, port, type=socket.SOCK_DGRAM))
    if not infos:
        raise OSError(f"could not resolve NTP server {server!r}")
    deadline = time.monotonic() + timeout
    last_err = TimeoutError("NTP query timed out")
    for i, (af, socktype, proto, _, sockaddr) in enumerate(infos):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        # An even share of the time that is left, but never under half the
        # whole: a name can have eight addresses, and an even share of 2 s
        # was a quarter of a second each - a slow link's answer, which one
        # address used to be given the whole 2 s for, came after every one
        # of them had been given up on. So an address that swallows the
        # request leaves time for one more - the other family's, as they
        # are ordered - and an address that fails at once costs nothing.
        per_try = max(left / (len(infos) - i), min(left, timeout / 2))
        tx_nonce = os.urandom(8)
        packet = b"\x1b" + 39 * b"\x00" + tx_nonce
        try:
            with socket.socket(af, socktype, proto) as s:
                s.settimeout(per_try)
                s.connect(sockaddr)
                t0 = time.perf_counter()
                s.send(packet)
                data = s.recv(512)
                t3 = time.perf_counter()
            if len(data) < 48:
                raise OSError("short NTP response")
            li = data[0] >> 6
            mode = data[0] & 7
            stratum = data[1]
            if li == 3:
                raise OSError("NTP server unsynchronized")
            if mode != 4:
                raise OSError(f"unexpected NTP mode {mode}")
            if stratum == 0 or stratum > 15:
                raise OSError(f"invalid NTP stratum {stratum}")
            if data[24:32] != tx_nonce:
                raise OSError("NTP originate timestamp mismatch")
            # receive (t1) and transmit (t2) timestamps from the server
            sec1, frac1 = struct.unpack("!II", data[32:40])
            sec2, frac2 = struct.unpack("!II", data[40:48])
            if sec1 == 0 or sec2 == 0:
                raise OSError("zero NTP server timestamp")
            t1 = _ntp_to_unix(sec1, frac1)
            t2 = _ntp_to_unix(sec2, frac2)
            if t2 < t1:
                raise OSError("NTP transmit timestamp precedes receive")
            rtt = (t3 - t0) - (t2 - t1)
            if rtt < 0:
                raise OSError("negative NTP roundtrip time")
            offset = ((t1 - t0) + (t2 - t3)) / 2
            return offset, rtt
        except OSError as e:
            last_err = e
    raise last_err


class SharedClock:
    """UTC with a measured correction. utc() is comparable across machines
    that each ran sync() - typically within a few tens of milliseconds."""

    def __init__(self, query=_query):
        self._query = query
        self.offset = time.time() - time.perf_counter()   # until measured
        self.synced = False
        self.uncertainty = None
        self._at = None             # perf_counter() of the measurement in use
        # Set by a party's viewer once it keeps to the host's clock by what
        # the host sends (session._hear_clock): a step here would then throw
        # its film as far, and what it runs by is that the clock is even.
        self.steady = False
        self._stop = threading.Event()

    @property
    def offset(self):
        """What the clock is being corrected to: the measurement in use."""
        return self._line[2]

    @offset.setter
    def offset(self, value):
        self._line = (0.0, value, value)

    def _offset_at(self, perf):
        """The correction at a perf_counter() reading. _line is (perf when
        the last change began, the correction then, the one it moves to)."""
        since, start, goal = self._line
        moved = SLEW * max(0.0, perf - since)
        return start + max(-moved, min(moved, goal - start))

    def sync(self, samples=4):
        results = []
        for server in NTP_SERVERS:
            for _ in range(samples):
                try:
                    results.append(self._query(server))
                except OSError:
                    break
            if len(results) >= samples:
                break
        if not results:
            raise OSError("No NTP server reachable - check the connection.")
        # the lowest-roundtrip sample has the least asymmetric-path error
        offset, rtt = min(results, key=lambda r: r[1])
        self.correct(offset, rtt / 2)
        return self.offset

    def correct(self, offset, uncertainty):
        """Take a measurement, good to +-uncertainty seconds, if it is better
        than the one in use has become. Returns whether it was taken.

        A resync used to replace the last whatever it was worth. Measured
        over an uplink busy with the stream itself (180 ms roundtrips, all
        of the wait on one side) it moved a good clock 60 ms off, and every
        film with it. One that contradicts the clock is taken all the same:
        no drift explains the two, so what is in use is wrong by now."""
        now = time.perf_counter()
        if not self.synced:
            self.offset = offset
        else:
            stale = self.uncertainty + DRIFT_PPM * (now - self._at)
            here = self._offset_at(now)
            if uncertainty > stale and abs(offset - here) <= uncertainty + stale:
                return False
            if abs(offset - here) > STEP_OVER:
                if self.steady:
                    return False
                here = offset
            self._line = (now, here, offset)
        self.uncertainty, self._at, self.synced = uncertainty, now, True
        return True

    def resync_every(self, interval=RESYNC_INTERVAL):
        """Re-measure in the background until stop(); a failed attempt, or a
        worse measurement, keeps the last good correction."""
        def loop():
            while not self._stop.wait(interval):
                try:
                    self.sync()
                except OSError:
                    pass
        threading.Thread(target=loop, daemon=True).start()

    def stop(self):
        self._stop.set()

    def utc(self):
        return self.perf_to_utc(time.perf_counter())

    def perf_to_utc(self, perf):
        """UTC of a time.perf_counter() reading - how audio and player
        timestamps, which are perf_counter-based, join the shared clock."""
        return perf + self._offset_at(perf)

    def utc_to_perf(self, utc):
        # the correction moves too slowly for the second look to be wrong by
        # more than a nanosecond or so
        return utc - self._offset_at(utc - self._offset_at(utc - self.offset))
