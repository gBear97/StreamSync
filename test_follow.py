"""Watch-party following, without a relay: what the host sends when its
film plays, pauses or jumps, and what a viewer's player is told.

Found on 2026-10-22, with the PC hosting through a Cloudflare tunnel and
the Mac following:
- the host sent its state only on the 2 s heartbeat, so a viewer played
  on ~2 s past every pause and stepped back, and a jump landed as late;
- a viewer's loop woke once a second, adding up to a second more;
- a jump the host made while paused reached no viewer until it played;
- a film that would not start (2.0.6 could not restart one that had
  played to its end) left the viewer silent, "Following the session"
  while it stood still.

Still open after 2.0.8, and checked here with the real EmbeddedPlayer over
test_players' fake of libvlc 3 as measured:
- a host whose film had not played yet sent no state at all, so viewers
  got nothing until the host's first Play;
- a viewer whose film had not played showed 0:00 for a paused host, and
  for every jump it made while paused: libvlc 3 ignores a seek until a
  film has played.

Found on 2026-12-23, by simulating hours of a party, and checked here:
- an error under 0.35 s was never corrected: a host's nudge of a quarter
  of a second left every viewer that far off for the rest of the film;
- tolerances of a few hundredths alone cost each viewer ten seeks per host
  nudge, each step of it interrupting the correction for the last;
- a new viewer's film started a whole stream delay after it joined;
- one stamp from the far future silenced the host's voice, or emptied the
  timeline, for good.

The host's _state_loop and the viewer's _follow_loop run in threads over
fakes on this machine's clock (UTC = perf_counter here).
"""

import queue
import threading
import time
import types

import numpy as np

import ntpclock
import players
import session
import test_players


class Clock:
    """One machine and no NTP: UTC is perf_counter."""
    def perf_to_utc(self, perf):
        return perf

    def utc(self):
        return time.perf_counter()


class Source:
    """A host's player, as clock_state reads it: (pos, playing, perf)."""
    def __init__(self, pos=100.0):
        self.lock = threading.Lock()
        self.pos, self.at, self.playing = pos, time.perf_counter(), True

    def __call__(self):
        now = time.perf_counter()
        with self.lock:
            return self.pos + (now - self.at if self.playing else 0.0), self.playing, now

    def _set(self, pos=None, playing=None):
        now = time.perf_counter()
        with self.lock:
            here = self.pos + (now - self.at if self.playing else 0.0)
            self.pos, self.at = (here if pos is None else pos), now
            if playing is not None:
                self.playing = playing
        return now

    def pause(self):
        return self._set(playing=False)

    def play(self):
        return self._set(playing=True)

    def seek(self, pos):
        return self._set(pos=pos)


class Link:
    """What the host sends, and when."""
    def __init__(self):
        self.sent = []
        self.lock = threading.Lock()

    def send(self, obj):
        with self.lock:
            self.sent.append((time.perf_counter(), obj))

    def states(self):
        with self.lock:
            return [(t, m) for t, m in self.sent if m.get("type") == "state"]

    def first_after(self, since, pred, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for t, m in self.states():
                if t >= since and pred(m):
                    return t, m
            time.sleep(0.01)
        raise AssertionError("the host never sent it")


class VLCError(RuntimeError):
    pass


class Player:
    """A viewer's player: does what it is told and notes when."""
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []           # (perf, name, arg)
        self.anchor = None        # (pos, perf)
        self.playing = False
        self.fail = None          # raised by sync_seek while set
        self.line = None          # (pos, perf) it is still correcting toward

    def _note(self, name, arg=None):
        with self.lock:
            self.calls.append((time.perf_counter(), name, arg))

    def pos_at(self, perf):
        with self.lock:
            if self.anchor is None:
                return None
            p, t = self.anchor
            return p + (perf - t if self.playing else 0.0)

    def clock(self):
        now = time.perf_counter()
        return (self.pos_at(now), now) if self.playing and self.anchor else None

    def heading(self, at):
        with self.lock:
            return None if self.line is None else self.line[0] + (at - self.line[1])

    def sync_seek(self, match_t, t0, offset, waiting=None):
        self._note("sync_seek", match_t)
        if self.fail is not None:
            raise self.fail
        now = time.perf_counter()
        with self.lock:
            self.anchor, self.playing = (match_t + (now - t0) + offset, now), True

    def pause_at(self, t, waiting=None):
        self._note("pause_at", t)
        with self.lock:
            self.anchor, self.playing = (t, time.perf_counter()), False

    def called(self, name):
        with self.lock:
            return [(t, a) for t, n, a in self.calls if n == name]


def wait(cond, timeout, what):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {what}")


def viewer(delay, *states, player=None):
    """A viewer `delay` behind, holding `states` already, its receive and
    follow loops running."""
    v = session.ViewerSession("ws://unused", "ROOM", None, player or Player(),
                              queue.Queue())
    v.clock, v.delay = Clock(), delay
    for s in states:
        v.timeline.add(s)
    for loop in (v._recv_loop, v._follow_loop):
        threading.Thread(target=loop, daemon=True).start()
    return v


def arrives(v, pos, utc, playing):
    """A host state, as the relay hands it to the viewer."""
    v.inbox.put({"type": "state", "pos": pos, "utc": utc, "playing": playing})


def end(v):
    v.stop_flag.set()
    v._wake.set()


def said(v, seen=None):
    seen = [] if seen is None else seen
    while not v.events.empty():
        kind, text = v.events.get()
        if kind == "session":
            seen.append(text)
    return seen


def changed():
    """state_changed: a flip of playing, or a position off the last line."""
    f = session.state_changed
    assert f(None, (5.0, 0.0, True))
    assert not f((100.0, 10.0, True), (102.0, 12.0, True)), "steady play is no change"
    assert not f((100.0, 10.0, True), (102.1, 12.0, True)), "0.1 s of wobble is no jump"
    nudged = lambda pos: f((100.0, 10.0, True), (pos, 12.0, True), session.NUDGE_TOLERANCE)
    assert nudged(102.05) and not nudged(102.02), "50 ms is a nudge, 20 ms is wobble"
    assert f((100.0, 10.0, True), (102.0, 12.0, False)), "a pause"
    assert f((100.0, 10.0, False), (100.0, 12.0, True)), "a play"
    assert f((100.0, 10.0, True), (400.0, 12.0, True)), "a jump while playing"
    assert f((100.0, 10.0, False), (40.0, 12.0, False)), "a jump while paused"
    assert not f((100.0, 10.0, False), (100.0, 99.0, False)), "a long pause is no change"
    tl = session.StateTimeline()
    tl.add({"pos": 1.0, "utc": 10.0, "playing": True})
    tl.add({"pos": 5.0, "utc": 14.0, "playing": False})
    assert (tl.next_after(9.0), tl.next_after(10.0), tl.next_after(14.0)) == (10.0, 14.0, None)
    print("state_changed: plays, pauses and jumps are changes; steady play, "
          "wobble and a long pause are not")


def host_sends_changes_at_once():
    src = Source(100.0)
    host = session.HostSession("ws://unused", None, queue.Queue(), position_source=src)
    host.clock = Clock()
    host.link = link = Link()
    threading.Thread(target=host._state_loop, daemon=True).start()
    try:
        link.first_after(0, lambda m: True)
        time.sleep(2.5)                     # playing steadily: the heartbeat only
        n = len(link.states())
        assert 2 <= n <= 3, f"{n} states in 2.5 s of steady play"

        t = src.pause()
        at, m = link.first_after(t, lambda m: not m["playing"])
        print(f"host: a pause went out after {(at - t) * 1000:.0f} ms")
        assert at - t < 0.4, at - t
        assert abs(m["pos"] - src()[0]) < 0.01, m

        t = src.seek(500.0)                 # a jump while paused
        at, m = link.first_after(t, lambda m: abs(m["pos"] - 500.0) < 0.01)
        assert at - t < 0.4 and not m["playing"], (at - t, m)

        t = src.play()
        at, m = link.first_after(t, lambda m: m["playing"])
        assert at - t < 0.4, at - t

        t = src.seek(20.0)                  # a jump while playing
        at, m = link.first_after(t, lambda m: m["pos"] < 21.0)
        assert at - t < 0.4, at - t

        # a nudge, 25 ms every 0.1 s: the first of it goes out at once, the
        # rest no faster than the heartbeat (released viewers seek at each)
        time.sleep(session.STATE_INTERVAL + 0.2)
        n, t = len(link.states()), time.perf_counter()
        for _ in range(10):
            src.seek(src()[0] + 0.025)
            time.sleep(0.1)
        sent = link.states()[n:]
        line = lambda m: m["pos"] - m["utc"]
        was = line(link.states()[n - 1][1])
        assert any(0.03 < line(m) - was < 0.15 for _, m in sent), sent
        assert len(sent) <= 2, sent
        link.first_after(t, lambda m: abs(line(m) - was - 0.25) < 0.01)
        print("host: a pause, a play and jumps go out within "
              f"{session.STATE_CHECK:.1f} s, not on the next heartbeat")
    finally:
        host.stop_flag.set()


def pause_lands_when_it_reaches_the_viewer():
    """A viewer 1.3 s behind: the old loop came round once a second and
    applied a pause up to a second after it reached them - here, about
    0.4 s."""
    start = time.perf_counter()
    v = viewer(1.3, {"pos": 100.0, "utc": start - 5.0, "playing": True})
    try:
        wait(lambda: v.player.called("sync_seek"), 2, "the film to play")
        pause_utc = time.perf_counter() + 0.3
        arrives(v, 100.0 + (pause_utc - (start - 5.0)), pause_utc, False)
        wait(lambda: v.player.called("pause_at"), 4, "the pause")
        at, frame = v.player.called("pause_at")[0]
        late = at - (pause_utc + 1.3)
        print(f"viewer: paused {late * 1000:+.0f} ms from when it reached them")
        assert -0.05 < late < 0.15, late
        assert abs(frame - (pause_utc - start + 105.0)) < 1e-6, frame
    finally:
        end(v)


def paused_jump_reaches_the_viewer():
    now = time.perf_counter()
    v = viewer(0.5, {"pos": 100.0, "utc": now - 5.0, "playing": False})
    try:
        wait(lambda: v.player.called("pause_at"), 2, "the paused frame")
        # this viewer's own nudge: the player has made it, and the loop
        # leaves it be - the host has not moved
        v.offset = 0.5
        time.sleep(1.2)
        assert [a for _, a in v.player.called("pause_at")] == [100.0], v.player.calls

        jump = time.perf_counter()
        arrives(v, 500.0, jump, False)
        wait(lambda: len(v.player.called("pause_at")) == 2, 3, "the jump")
        at, to = v.player.called("pause_at")[1]
        assert abs(to - 500.5) < 1e-6, to
        assert abs(at - (jump + 0.5)) < 0.15, at - jump
        assert not v.player.called("sync_seek"), "it played the film to move it"
        print("viewer: a host's jump while paused moves the paused film, "
              "nudge kept, as it reaches them")
    finally:
        end(v)


def libvlc3_film(**kw):
    """The real EmbeddedPlayer over test_players' libvlc 3, a film loaded
    and not played. players.vlc must be the fake's while it is used."""
    mp = test_players.Libvlc3MP(**kw)
    film = players.EmbeddedPlayer._around(None, mp)
    film.has_media = True
    return film, mp


def host_sends_its_start_before_play():
    """A host whose film has not played yet: libvlc has no time for it,
    and the host sent viewers nothing at all until its first Play. The
    film is at its start, paused, and that goes out at once; the Play
    goes out as it lands."""
    saved = players.vlc
    players.vlc = test_players.FAKE_VLC
    film, _mp = libvlc3_film(opens_after=0.1)
    host = session.HostSession("ws://unused", None, queue.Queue(),
                               position_source=film.clock_state)
    host.clock = Clock()
    host.link = link = Link()
    began = time.perf_counter()
    threading.Thread(target=host._state_loop, daemon=True).start()
    try:
        first, m = link.first_after(0, lambda m: True)
        assert (m["pos"], m["playing"]) == (0.0, False), m
        assert first - began < 0.3, first - began
        t = time.perf_counter()
        film.ensure_playing()
        _at, m = link.first_after(t, lambda m: m["playing"])
        assert 0.0 <= m["pos"] < 0.5, m
        print(f"host: a film not played yet goes out at 0:00, paused, "
              f"{(first - began) * 1000:.0f} ms in; its first Play as it lands")
    finally:
        host.stop_flag.set()
        players.vlc = saved


def small_errors_are_put_right():
    """The host nudges its film a quarter of a second. It reaches a viewer
    as one correction, made once the steps of it have come - and an error
    of a few hundredths, as one the player is already correcting, is let
    be."""
    start = time.perf_counter()
    base = start - 5.0
    v = viewer(0.5, {"pos": 100.0, "utc": base, "playing": True})
    p = v.player
    line = lambda t: 100.0 + (t - base)
    try:
        wait(lambda: p.called("sync_seek"), 2, "the film to play")
        with p.lock:                            # 25 ms out: close enough
            p.anchor = (p.anchor[0] + 0.025, p.anchor[1])
        time.sleep(1.3)
        assert len(p.called("sync_seek")) == 1, p.calls
        with p.lock:                            # 60 ms out: not
            p.anchor = (p.anchor[0] + 0.035, p.anchor[1])
        wait(lambda: len(p.called("sync_seek")) == 2, 3, "a 60 ms correction")

        # the nudge, as a host's player makes it: 30 ms at a time
        now = time.perf_counter()
        steps = [now + 0.1 * i for i in range(1, 9)]
        for i, utc in enumerate(steps):
            arrives(v, line(utc) + 0.03 * (i + 1), utc, True)
        wait(lambda: len(p.called("sync_seek")) >= 3, 3, "the host's nudge")
        time.sleep(max(0.0, steps[-1] + 0.5 + 0.7 - time.perf_counter()))
        at = time.perf_counter()
        off = p.pos_at(at) - line(at - 0.5)
        assert len(p.called("sync_seek")) == 3, p.calls
        assert abs(off - 0.24) < 1e-6, off

        # a correction under way ends where the film belongs, near enough:
        # it is not started over. A jump further than it can go is made.
        with p.lock:
            p.line, p.anchor = p.anchor, (p.anchor[0] - 0.3, p.anchor[1])
        time.sleep(1.3)
        assert len(p.called("sync_seek")) == 3, "it interrupted the player's correction"
        utc = time.perf_counter()
        arrives(v, 900.0, utc, True)
        wait(lambda: len(p.called("sync_seek")) >= 4, 3, "the jump")
        assert abs(p.called("sync_seek")[3][1] - 900.0) < 0.2, p.calls[-1]
        print("viewer: 60 ms off is put right, 25 ms let be; a host's nudge is one "
              "correction, and one under way is not interrupted but by a jump")
    finally:
        end(v)


def where_a_nudge_ends():
    """StateTimeline.settled: the line the steps to come end on, but not
    past a pause, a jump, or further ahead than TRIM_LOOK."""
    tl = session.StateTimeline()
    for utc, off, playing in ((100, 0.0, True), (102, 0.1, True), (103, 0.25, True),
                              (104, 0.25, True), (105, 60.0, True)):
        tl.add({"pos": utc + off, "utc": float(utc), "playing": playing})
    assert abs(tl.settled(101.0) - 101.25) < 1e-9, tl.settled(101.0)
    assert tl.at(101.0) == (101.0, True), "where the host was is another matter"
    assert abs(tl.settled(106.0) - 166.0) < 1e-9
    tl = session.StateTimeline()
    for utc, off in ((100, 0.0), (102, 0.0), (104, 0.3)):
        tl.add({"pos": utc + off, "utc": float(utc), "playing": True})
    assert tl.settled(100.5) == 100.5, "a nudge not begun was made early"
    assert abs(tl.settled(102.5) - 102.8) < 1e-9
    tl = session.StateTimeline()
    tl.add({"pos": 100.0, "utc": 100.0, "playing": True})
    tl.add({"pos": 101.1, "utc": 101.0, "playing": False})
    tl.add({"pos": 101.2, "utc": 102.0, "playing": True})
    assert tl.settled(100.5) == 100.5 and tl.settled(101.5) == 101.1
    tl.add({"pos": 200.3, "utc": 102.0 + 99.0, "playing": True})
    assert abs(tl.settled(102.0) - 101.2) < 1e-9, "a step beyond TRIM_LOOK"
    print("timeline: a viewer heads for where the host's nudge ends")


def joins_a_playing_host_at_once():
    """The relay hands a new viewer the host's latest state only. The film
    used to stay dark until that one came round, a whole delay later."""
    now = time.perf_counter()
    v = viewer(20.0, {"pos": 500.0, "utc": now - 1.0, "playing": True})
    try:
        wait(lambda: v.player.called("sync_seek"), 1, "the film to play")
        at = time.perf_counter()
        want = 500.0 + (at - 20.0) - (now - 1.0)
        assert abs(v.player.pos_at(at) - want) < 1e-6, (v.player.pos_at(at), want)
    finally:
        end(v)
    tl = session.StateTimeline()
    tl.add({"pos": 3.0, "utc": 100.0, "playing": True})     # it has just begun
    assert tl.at(98.0) == (1.0, True) and tl.at(90.0) == (0.0, False)
    assert tl.next_after(90.0) == 100.0
    tl = session.StateTimeline()
    assert tl.at(98.0) == (None, False)
    tl.add({"pos": 3.0, "utc": 100.0, "playing": False})    # paused since who knows when
    assert tl.at(98.0) == (None, False)
    print("viewer: a new one's film starts at once, where the host was a delay ago")


def own_film_is_where_it_was():
    """Whether a recording's sound is the stream's or this viewer's own
    film's is judged by where the film was then: a nudge made while the
    recording was being measured had it looked for in the wrong place."""
    now = time.perf_counter()
    v = viewer(0.5, {"pos": 100.0, "utc": now - 5.0, "playing": True})
    p = v.player
    try:
        assert v._own_film(now - 5.0, now) is False, "it had not played yet"
        wait(lambda: p.called("sync_seek"), 2, "the film to play")
        a = time.perf_counter()
        time.sleep(2.2)
        b = time.perf_counter()
        with p.lock:                    # the viewer's nudge, as controller.nudge makes it
            p.anchor, v.offset = (p.anchor[0] + 0.3, p.anchor[1]), 0.3
        time.sleep(3.2)
        c = time.perf_counter()
        assert abs(v._own_film(a + 1.6, b) - 0.5) < 0.005, v._own_film(a + 1.6, b)
        assert abs(v._own_film(b + 1.8, c) - 0.2) < 0.005, v._own_film(b + 1.8, c)
        assert v._own_film(a + 1.6, c) is None, "it moved meanwhile"
        p.line = (p.pos_at(c), c)       # the player is making a correction
        time.sleep(1.2)
        assert v._own_film(c + 0.01, time.perf_counter()) is None
        p.line, p._muted = None, True
        time.sleep(2.8)
        d = time.perf_counter()
        assert v._own_film(d - 0.1, d) is False, "muted, there is nothing to hear"
        print("viewer: its own film is looked for where it was, not where it is")
    finally:
        end(v)


def stamps_from_the_future():
    """One voice block dated far ahead emptied the voice buffer and kept
    every later one out; 3,000 such states emptied the timeline."""
    words = np.arange(1, 17, dtype=np.uint16)
    vb = session.VoiceBuffer()
    vb.add(1000.0, words, now=1005.0)
    for bad in ((9e9, words), (1005.0 + session.STAMP_AHEAD + 1, words),
                (1004.0, np.ones(session.MAX_VOICE_WORDS + 1, np.uint16))):
        try:
            vb.add(*bad, now=1005.0)
            raise AssertionError(f"voice accepted: {bad[0]}")
        except ValueError:
            pass
    vb.add(1004.0, words, now=1009.0)
    assert [b[0] for b in vb.blocks] == [1000.0, 1004.0], vb.blocks

    now = time.perf_counter()
    v = viewer(0.3, {"pos": 100.0, "utc": now - 5.0, "playing": True})
    try:
        for i in range(session.TIMELINE_STATES + 50):
            v.inbox.put({"type": "state", "pos": 1.0, "utc": now + 1000.0 + i, "playing": False})
        v.inbox.put({"type": "voice", "t0": now + 1e6, "data": session._b64(words)})
        v.inbox.put({"type": "voice", "t0": now - 5.0, "data": session._b64(words)})
        wait(lambda: v.voice.blocks, 10, "the voice after it")
        assert v.voice.first_utc() == now - 5.0 and v._skew == 0.0
        assert len(v.timeline.states) == 1, len(v.timeline.states)
        assert v.player.playing and not v.player.called("pause_at")
    finally:
        end(v)
    print("viewer: states and voice stamped far ahead are refused, and harm nothing")


def a_host_whose_clock_is_out():
    """A host with no internet time goes by its own computer's clock, and
    here that is 40 s fast: nothing it sent had happened yet. Its voice
    says so, block after block, and the viewer goes by its clock."""
    v = session.ViewerSession("ws://unused", "ROOM", None, Player(), queue.Queue())
    v.clock = Clock()
    logged = []
    real_log, session.diagnostics.log = session.diagnostics.log, \
        lambda message, echo=True: logged.append(message)
    try:
        def block(ahead):
            v._hear_clock(time.perf_counter() + ahead)
        block(40.0); block(40.1)
        assert v._skew == 0.0, "two blocks settled it"
        block(40.1)
        assert abs(v._skew - 40.1) < 0.05 and len(logged) == 1, (v._skew, logged)
        perf = time.perf_counter()
        assert abs(v._host_time(perf) - perf - 40.1) < 0.05
        for late in (-0.2, -0.3, 2000.0, -0.2, -3.0, -0.3):  # a rogue stamp, a slow link
            block(late)
        assert abs(v._skew - 40.1) < 0.05, "no three in a row agreed"

        # The host gets internet time after all: its stamps are 40 s earlier
        # from then on, and what is known of the stream is as true as before.
        # The delay was once moved as well, and the film with it.
        for _ in range(3):
            block(40.0)
        v._take_delay(5.0)
        v._take_delay(5.0)
        v._settled = True
        utc = time.perf_counter()
        v.timeline.add({"pos": 700.0, "utc": utc + 39.0, "playing": True})
        v.timeline.add({"pos": 701.0, "utc": utc, "playing": True})
        for _ in range(3):
            block(-0.1)
        assert abs(v._skew) < 0.05 and v.delay == 5.0, (v._skew, v.delay)
        assert not v._settled and v._measured == [], "the delay is not looked at again"
        assert [s["pos"] for s in v.timeline.states] == [701.0], \
            "states stamped by the clock it had were kept"

        # A little out, by an amount that comes and goes either side of the
        # limit with the link: allowed for once, not over and over
        w = session.ViewerSession("ws://unused", "ROOM", None, Player(), queue.Queue())
        w.clock, logged[:] = Clock(), []
        for i in range(40):
            w._hear_clock(time.perf_counter() + session.CLOCK_AHEAD + (0.06, 0.05, 0.04, -0.04,
                                                                       -0.05, -0.06)[i % 6])
        assert len(logged) == 1 and 0.2 < w._skew < 0.3, (w._skew, logged)
        # and an offset that is in the delay already is not taken out of it
        x = session.ViewerSession("ws://unused", "ROOM", None, Player(), queue.Queue())
        x.clock, x.delay = Clock(), 28.0
        for _ in range(4):
            x._hear_clock(time.perf_counter() - 20.0)
        assert (x._skew, x.delay) == (0.0, 28.0), (x._skew, x.delay)
        print("viewer: a host's clock 40 s fast is noticed in three voice blocks, "
              "and followed, there and back")
    finally:
        session.diagnostics.log = real_log
        end(v)


def a_viewer_that_slept():
    """A Mac's perf_counter() stands still while it sleeps, so the clock is
    out by the nap until the next resync, up to ten minutes later. The
    host's voice says so in three blocks, and the resync, which puts the
    clock right, must not put the film out by as much."""
    now, utc = [5000.0], [1.7e9]
    fake = types.SimpleNamespace(perf_counter=lambda: now[0], monotonic=lambda: now[0],
                                 time=lambda: utc[0], sleep=time.sleep)
    real = ntpclock.time, session.time, session.diagnostics.log
    ntpclock.time = session.time = fake
    session.diagnostics.log = lambda message, echo=True: None
    try:
        v = session.ViewerSession("ws://unused", "ROOM", None, Player(), queue.Queue())
        v.clock = session.SharedClock(query=lambda server: (utc[0] - now[0], 0.02))
        v.clock.sync()

        def blocks(n):
            for _ in range(n):
                now[0] += 4.0
                utc[0] += 4.0
                v._hear_clock(utc[0] - 0.1)
        ago = lambda: utc[0] - (v._host_time(now[0]) - v.effective_delay())
        blocks(3)
        v._take_delay(8.0)
        v._take_delay(8.0)
        assert abs(ago() - 8.0) < 0.01, ago()
        utc[0] += 900.0                         # asleep
        blocks(1)
        v._take_delay(8.0)                      # measured from before it slept
        blocks(2)
        assert abs(ago() - 8.0) < 0.2, f"{ago():.1f} s behind the host, not 8"
        now[0] += 500.0
        utc[0] += 500.0
        for _ in range(2):
            v.clock.sync()                      # the resync, and the one after
            assert abs(ago() - 8.0) < 0.2, f"{ago():.1f} s behind the host, not 8"
            blocks(4)
        assert abs(ago() - 8.0) < 0.2 and v.delay == 8.0, (ago(), v.delay)
        print("viewer: a computer that slept 15 minutes is back in step in three voice "
              "blocks, and stays there when its clock is put right")
    finally:
        ntpclock.time, session.time, session.diagnostics.log = real


def unplayed_viewer_meets_a_paused_host():
    """A viewer whose film had never played showed 0:00 for a paused host,
    and for each jump the host made while paused, until the host played:
    libvlc 3 ignores a seek until a film has played. The film now shows
    the host's paused frame - started for a moment to get there, muted -
    and a paused jump moves it."""
    S = test_players.FAKE_VLC.State
    saved = players.vlc
    players.vlc = test_players.FAKE_VLC
    film, mp = libvlc3_film(opens_after=0.15)
    film.set_mute(False)                 # this viewer has the film's sound on
    v = viewer(0.5, {"pos": 100.0, "utc": time.perf_counter() - 5.0, "playing": False},
               player=film)
    try:
        wait(lambda: mp.get_time() == 100000, 3, "the host's paused frame")
        assert mp.get_state() == S.Paused and not mp.heard(), mp.log
        arrives(v, 500.0, time.perf_counter(), False)
        wait(lambda: mp.get_time() == 500000, 3, "the paused jump")
        assert mp.get_state() == S.Paused and mp.muted is False, mp.log
        assert mp.calls("play") == [("play", S.NothingSpecial)], mp.log
        assert said(v) == [], "the viewer reported trouble"
        print("viewer: a film that never played shows a paused host's frame and "
              "its paused jumps, started once, muted till paused")
    finally:
        end(v)
        players.vlc = saved


def why_it_ended_is_kept():
    """The Watch party window shows why a session ended from last_said,
    read once the stop flag is up. A line a loop says while it winds down
    after that - a stream delay measured just then - must not replace it;
    the main window's status still gets every line."""
    v = viewer(0.5)
    try:
        v._say("Verified (bit error 0.11, file offset +1.12s). Following the session.")
        v.inbox.put({"type": "ended"})
        wait(lambda: v.stop_flag.is_set(), 2, "the end")
        v._say("Your stream delay: 2.00s (updated).")
        assert v.last_said == "The host ended the session.", v.last_said
        seen = said(v)
        assert seen[-2:] == ["The host ended the session.",
                             "Your stream delay: 2.00s (updated)."], seen
    finally:
        end(v)
    host = session.HostSession("ws://unused", None, queue.Queue())
    host._say("Relay connection lost (could not reach the relay). Session ended.")
    host.stop_flag.set()
    host._say("A viewer verified their copy (2 connected).")
    assert host.last_said.startswith("Relay connection lost"), host.last_said
    print("why a session ended: kept for the window, whatever is said after the end")


def failures_are_said_once():
    logged = []
    real_log = session.diagnostics.log
    session.diagnostics.log = lambda message, echo=True: logged.append(message)
    v = None
    try:
        why = ("VLC could not play the film - is it still where it was? "
               "Open it again to check.")
        player = Player()
        player.fail = VLCError(why)
        v = viewer(0.2, {"pos": 100.0, "utc": time.perf_counter() - 5.0,
                         "playing": True}, player=player)
        wait(lambda: len(v.player.called("sync_seek")) >= 3, 5, "three tries")
        seen = said(v)
        assert seen == [f"Could not follow the host: {why}"], seen

        v.player.fail = None
        wait(lambda: "Following the session again." in said(v, seen), 3, "the recovery")
        assert seen[-1] == "Following the session again." and v.player.playing, seen
        assert len(logged) == 2 and "could not follow" in logged[0], logged
        print("viewer: a film that will not start is said once, tried again, "
              "and its recovery said")
    finally:
        session.diagnostics.log = real_log
        if v is not None:
            end(v)


def untrusted_messages_rejected():
    """NaN/Inf state or voice messages and invalid fp_meta/fp_chunk messages
    must be rejected without poisoning StateTimeline, VoiceBuffer, or
    ViewerSession._recv_loop."""
    tl = session.StateTimeline()
    tl.add({"pos": 50.0, "utc": 100.0, "playing": True, "default_delay": 12.0})
    for bad in (
            {"pos": float("nan"), "utc": 105.0, "playing": True},
            {"pos": float("inf"), "utc": 105.0, "playing": True},
            {"pos": 55.0, "utc": float("nan"), "playing": True},
            {"pos": 55.0, "utc": float("-inf"), "playing": True},
            {"pos": 55.0, "utc": 105.0, "playing": True, "default_delay": float("nan")},
            {"pos": 55.0, "utc": 105.0, "playing": True, "default_delay": float("inf")}):
        try:
            tl.add(bad)
            raise AssertionError(f"StateTimeline accepted {bad!r}")
        except ValueError:
            pass
    assert len(tl.states) == 1 and tl.default_delay == 12.0
    assert tl.at(105.0) == (55.0, True)

    # Out-of-range finite default_delay is clamped
    tl.add({"pos": 60.0, "utc": 110.0, "playing": True, "default_delay": -5.0})
    assert tl.default_delay == 0.0
    tl.add({"pos": 65.0, "utc": 115.0, "playing": True, "default_delay": 9999.0})
    assert tl.default_delay == session.MAX_DEFAULT_DELAY

    vb = session.VoiceBuffer()
    good_words = np.array([1, 2, 3, 4], dtype=np.uint16)
    vb.add(1000.0, good_words)
    for bad_t0 in (float("nan"), float("inf"), float("-inf")):
        try:
            vb.add(bad_t0, good_words)
            raise AssertionError(f"VoiceBuffer accepted t0={bad_t0!r}")
        except ValueError:
            pass
    assert len(vb.blocks) == 1 and vb.first_utc() == 1000.0

    # ViewerSession._recv_loop drops bad fp_meta, bad fp_chunk, bad state/voice
    # and keeps valid data intact
    now = time.perf_counter()
    v = viewer(0.2, {"pos": 10.0, "utc": now - 5.0, "playing": True})
    try:
        valid_b64 = session._b64(good_words)
        for bad_msg in (
                {"type": "state", "pos": float("nan"), "utc": now, "playing": True},
                {"type": "voice", "t0": float("inf"), "data": valid_b64},
                {"type": "fp_meta", "chunks": 0, "duration": 100.0},
                {"type": "fp_meta", "chunks": -1, "duration": 100.0},
                {"type": "fp_meta", "chunks": session.MAX_FP_CHUNKS + 1, "duration": 100.0},
                {"type": "fp_meta", "chunks": True, "duration": 100.0},
                {"type": "fp_chunk", "i": -1, "data": valid_b64},
                {"type": "fp_chunk", "i": session.MAX_FP_CHUNKS, "data": valid_b64},
                {"type": "fp_chunk", "i": True, "data": valid_b64},
                {"type": "fp_chunk", "i": 0, "data": "!!!not-base64!!!"}):
            v.inbox.put(bad_msg)
        # a length that cannot be used (a host whose file gives none sends 0) is no
        # length, and the header stands: dropped, the viewer failed a minute later
        for n, odd in enumerate((0, 0.0, -5.0, float("nan"), float("inf"), "long", None, True, [7])):
            v.inbox.put({"type": "fp_meta", "chunks": 3 + n, "duration": odd})
            wait(lambda: v._fp_meta is not None and v._fp_meta["chunks"] == 3 + n, 2.0,
                 f"fp_meta kept with duration {odd!r}")
            assert v._fp_meta["duration"] is None, (odd, v._fp_meta)
        v.inbox.put({"type": "fp_meta", "chunks": 1})
        wait(lambda: v._fp_meta["chunks"] == 1, 2.0, "fp_meta kept without a duration")
        assert v._fp_meta["duration"] is None
        # Valid fp_meta (2 chunks) + chunks 0, 1 + out-of-range chunk 2
        v.inbox.put({"type": "fp_meta", "chunks": 2, "duration": 120.0})
        v.inbox.put({"type": "fp_chunk", "i": 0, "data": valid_b64})
        v.inbox.put({"type": "fp_chunk", "i": 2, "data": valid_b64})
        v.inbox.put({"type": "fp_chunk", "i": 1, "data": valid_b64})
        v.inbox.put({"type": "state", "pos": 250.0, "utc": now, "playing": False})

        wait(lambda: sorted(v._fp_chunks) == [0, 1], 2.0, "valid fp_chunks only")
        assert v._fp_meta["chunks"] == 2 and 2 not in v._fp_chunks
        assert v._fp_meta["duration"] == 120.0
        wait(lambda: v.player.called("pause_at"), 2.0, "valid state after bad frames")
    finally:
        end(v)
    print("untrusted messages: NaN/Inf and malformed fp_meta/fp_chunk rejected")


def main():
    changed()
    untrusted_messages_rejected()
    host_sends_changes_at_once()
    host_sends_its_start_before_play()
    pause_lands_when_it_reaches_the_viewer()
    paused_jump_reaches_the_viewer()
    where_a_nudge_ends()
    small_errors_are_put_right()
    joins_a_playing_host_at_once()
    own_film_is_where_it_was()
    stamps_from_the_future()
    a_host_whose_clock_is_out()
    a_viewer_that_slept()
    unplayed_viewer_meets_a_paused_host()
    why_it_ended_is_kept()
    failures_are_said_once()
    print("FOLLOW TEST PASSED")


if __name__ == "__main__":
    main()
