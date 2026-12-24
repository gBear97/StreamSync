"""End-to-end relay test on localhost: rooms, passwords, caching for late
joiners, host->viewer broadcast, viewer->host routing, malformed input,
a host reconnecting with its token (also over its own stale socket), and
both ways a session ends. Plus the cache's keys on their own: one per
chunk number, however the number is spelt."""

import asyncio
import base64
import json
import os
import socket
import subprocess
import sys
import time

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect as _connect

import relay_server


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def connect(url):
    return _connect(url).__enter__()   # as session.Link does


def wait_for_relay(port, timeout=15, proc=None):
    """Until a relay just started accepts connections. A fixed 1.5 s
    sleep was not always enough on CI's Intel Mac runner, where Python
    can take longer than that to start and import websockets."""
    end = time.monotonic() + timeout
    while True:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"relay exited early with code {proc.returncode}")
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return
        except OSError:
            if time.monotonic() > end:
                raise
            time.sleep(0.1)


def stop_proc(proc):
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def send(ws, obj):
    ws.send(json.dumps(obj))


def recv(ws, timeout=5):
    return json.loads(ws.recv(timeout=timeout))


def quiet_link(obj, port):
    """A connection that goes quiet the way a half-open one does: it opens,
    sends `obj`, and never reads again - so it never answers the relay's
    close handshake. Raw socket, because a websockets client answers it."""
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall((f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n").encode())
    reply = b""
    while b"\r\n\r\n" not in reply:
        reply += s.recv(1024)
    assert b" 101 " in reply.split(b"\r\n")[0], reply
    data = json.dumps(obj).encode()
    assert len(data) < 126                   # one-byte length, masked text
    mask = os.urandom(4)
    s.sendall(bytes([0x81, 0x80 | len(data)]) + mask
              + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
    return s


def check_cache_keys():
    """A host fills one cache slot per chunk number, however it spells
    the number. Each spelling used to get a slot of its own, so one
    connection could grow the relay's memory without limit."""
    key = relay_server.cache_key
    chunk = lambda ck: key({"ck": ck}, "fp_chunk")
    # what session.py sends comes out unchanged
    for i in (0, 7, 42, relay_server.MAX_FP_CHUNKS - 1):
        assert chunk(f"fp_chunk_{i}") == f"fp_chunk_{i}", i
    assert key({}, "state") == "state"
    assert key({}, "fp_meta") == "fp_meta"
    # leading zeros name the same slot
    for ck in ("fp_chunk_01", "fp_chunk_001"):
        assert chunk(ck) == "fp_chunk_1", (ck, chunk(ck))
    assert chunk("fp_chunk_000") == "fp_chunk_0"
    # and anything else gets none: too many digits, out of range,
    # non-ASCII digits (Arabic-Indic, fullwidth, Devanagari), signs,
    # spaces, a trailing newline ($ allowed one), other prefixes
    for ck in ("fp_chunk_0001", "fp_chunk_" + "0" * 50 + "1",
               f"fp_chunk_{relay_server.MAX_FP_CHUNKS}", "fp_chunk_999",
               "fp_chunk_\u0661", "fp_chunk_\uff11", "fp_chunk_\u0967",
               "fp_chunk_1\u0660", "fp_chunk_-1", "fp_chunk_+1",
               "fp_chunk_ 1", "fp_chunk_1\n", "fp_chunk_", "xfp_chunk_1",
               "FP_CHUNK_1", "", None, 5):
        assert chunk(ck) is None, (ck, chunk(ck))
    # only the three message types are cached at all
    assert key({"ck": "fp_chunk_1"}, "hello") is None
    # so however many spellings a host sends, the slots stay bounded
    spellings = {chunk(f"fp_chunk_{z}{i}") for z in ("", "0", "00")
                 for i in range(1000)} - {None}
    assert len(spellings) == relay_server.MAX_FP_CHUNKS, len(spellings)
    print("cache keys: one slot per chunk number, however it is spelt")


def check_code_alphabet():
    for bad in ("0", "O", "1", "I"):
        assert bad not in relay_server.CODE_ALPHABET, bad
    state = relay_server.RelayState()
    for _ in range(200):
        code = relay_server.make_code(state)
        assert not any(c in code for c in "0O1I"), code
    print("code alphabet: excludes 0/O/1/I")


def check_in_process_hardening():
    """Unit-level checks against relay_server.handle() using an isolated
    RelayState: displaced-host frame rejection, end_room cleanup, cache byte
    cap, connection cap, handshake timeout, and MAX_ROOMS/MAX_VIEWERS."""
    class FakeWS:
        def __init__(self, incoming=None):
            self.q = asyncio.Queue()
            for item in (incoming or ()):
                self.q.put_nowait(item)
            self.sent = []
            self.closed = False

        async def recv(self):
            item = await self.q.get()
            if item is None:
                raise ConnectionClosed(None, None)
            return item

        async def send(self, text):
            self.sent.append(json.loads(text))

        async def close(self):
            self.closed = True
            self.q.put_nowait(None)

    async def scenario():
        # 1. Displaced host buffered frames cannot corrupt cache or end room
        state = relay_server.RelayState()
        real_bcast = relay_server.websockets.broadcast
        bcasts = []
        relay_server.websockets.broadcast = lambda targets, text: bcasts.append(
            (list(targets), json.loads(text)))
        try:
            h1 = FakeWS()
            # Keep h1 open across drop() to simulate buffered frames in flight
            async def slow_close():
                await asyncio.sleep(0.2)
                h1.closed = True
            h1.close = slow_close
            h1.q.put_nowait(json.dumps({"type": "create", "meta": {}}))
            task1 = asyncio.create_task(relay_server.handle(h1, state=state))
            await asyncio.sleep(0.02)
            c1, tok1 = h1.sent[0]["code"], h1.sent[0]["token"]
            r1 = state.rooms[c1]
            h1.q.put_nowait(json.dumps({
                "type": "state", "ck": "state", "seq": 1, "pos": 10.0}))
            await asyncio.sleep(0.02)
            assert "state" in r1.cached
            h2 = FakeWS([json.dumps({"type": "resume", "code": c1, "token": tok1})])
            task2 = asyncio.create_task(relay_server.handle(h2, state=state))
            await asyncio.sleep(0.02)
            assert r1.host is h2
            # Buffered stale state + end arrive on displaced h1 before close finishes
            h1.q.put_nowait(json.dumps({
                "type": "state", "ck": "state", "seq": 99, "pos": 999.0}))
            h1.q.put_nowait(json.dumps({"type": "end"}))
            await asyncio.wait_for(task1, timeout=1.0)
            assert c1 in state.rooms and state.rooms[c1] is r1, "displaced host ended room"
            assert json.loads(r1.cached["state"])["seq"] == 1, "displaced host overwrote cache"

            # Clean up tasks
            await h2.close()
            await asyncio.gather(task2, return_exceptions=True)

            # 2. end_room cancels expiry, clears cache/viewers, closes viewers
            state3 = relay_server.RelayState()
            v1, v2 = FakeWS(), FakeWS()
            r3 = relay_server.Room("ABCD-EFGH", None, {}, None)
            r3.viewers.update({v1, v2})
            r3.cached["state"] = '{"type":"state"}'
            r3.cached_bytes = len(r3.cached["state"])
            expiry_task = asyncio.create_task(asyncio.sleep(60))
            r3.expiry = expiry_task
            state3.rooms[r3.code] = r3
            bcasts.clear()
            relay_server.end_room(r3, state3)
            await asyncio.sleep(0.02)
            assert r3.code not in state3.rooms
            assert r3.cached == {} and r3.cached_bytes == 0
            assert r3.viewers == set()
            assert r3.expiry is None and expiry_task.cancelled()
            assert v1.closed and v2.closed
            assert bcasts and bcasts[-1][1] == {"type": "ended"}

            # 3. Per-room cache byte cap
            real_cap = relay_server.MAX_ROOM_CACHE_BYTES
            relay_server.MAX_ROOM_CACHE_BYTES = 1000
            try:
                state4 = relay_server.RelayState()
                h4 = FakeWS([json.dumps({"type": "create", "meta": {}})])
                t4 = asyncio.create_task(relay_server.handle(h4, state=state4))
                await asyncio.sleep(0.02)
                r4 = state4.rooms[h4.sent[0]["code"]]
                for i in range(6):
                    h4.q.put_nowait(json.dumps({
                        "type": "fp_chunk", "ck": f"fp_chunk_{i}",
                        "i": i, "data": "A" * 300}))
                h4.q.put_nowait(None)
                await asyncio.wait_for(t4, timeout=1.0)
                assert r4.cached_bytes <= 1000, r4.cached_bytes
                assert len(r4.cached) < 6, len(r4.cached)
            finally:
                relay_server.MAX_ROOM_CACHE_BYTES = real_cap

            # 4. Server-wide MAX_CONNS cap
            state5 = relay_server.RelayState()
            state5.conns = relay_server.MAX_CONNS
            busy_ws = FakeWS()
            await relay_server.handle(busy_ws, state=state5)
            assert busy_ws.sent == [{"type": "error", "reason": "relay busy"}]
            assert busy_ws.closed and state5.conns == relay_server.MAX_CONNS

            # 5. Unauthenticated handshake timeout
            state6 = relay_server.RelayState()
            idle_ws = FakeWS()
            t0 = time.monotonic()
            await relay_server.handle(idle_ws, state=state6, handshake_timeout=0.15)
            dt = time.monotonic() - t0
            assert 0.1 <= dt < 1.0, dt
            assert state6.conns == 0

            # 6. MAX_ROOMS and MAX_VIEWERS limits
            real_rooms, real_viewers = relay_server.MAX_ROOMS, relay_server.MAX_VIEWERS
            relay_server.MAX_ROOMS, relay_server.MAX_VIEWERS = 1, 1
            try:
                state7 = relay_server.RelayState()
                ha = FakeWS([json.dumps({"type": "create", "meta": {}})])
                ta = asyncio.create_task(relay_server.handle(ha, state=state7))
                await asyncio.sleep(0.02)
                c7 = ha.sent[0]["code"]
                hb = FakeWS([json.dumps({"type": "create", "meta": {}}), None])
                await relay_server.handle(hb, state=state7)
                assert hb.sent == [{"type": "error", "reason": "relay full"}]

                va = FakeWS([json.dumps({"type": "join", "code": c7})])
                tva = asyncio.create_task(relay_server.handle(va, state=state7))
                await asyncio.sleep(0.02)
                vb = FakeWS([json.dumps({"type": "join", "code": c7}), None])
                await relay_server.handle(vb, state=state7)
                assert vb.sent == [{"type": "error", "reason": "session full"}]

                await va.close()

                # 7. A viewer has one verdict to give, whatever it sends, and
                # is cut off if it does not stop; the host hears nothing of it
                relay_server.MAX_VIEWERS = 2
                vc = FakeWS([json.dumps({"type": "join", "code": c7})])
                tvc = asyncio.create_task(relay_server.handle(vc, state=state7))
                await asyncio.sleep(0.02)
                ha.sent.clear()
                vc.q.put_nowait('{"type": "hello", "a": ' + "[" * 100000 + "]" * 100000 + "}")
                for i in range(relay_server.MAX_VIEWER_MSGS + 50):
                    vc.q.put_nowait(json.dumps({"type": "verified", "ok": bool(i % 2)}))
                await asyncio.wait_for(tvc, timeout=5.0)
                await asyncio.sleep(0.02)
                assert vc.closed and ha.sent == [
                    {"type": "verified", "ok": False, "viewers": 1},
                    {"type": "viewers", "n": 0}], ha.sent

                # ...nor is what is not a message at all passed over free: every
                # frame counts, before it is read, joined or not
                for frame in ("[1, 2, 3]", "not JSON", '{"type": 7}', "x" * 100000):
                    for join in (True, False):
                        vd = FakeWS([json.dumps({"type": "join", "code": c7})] if join else [])
                        for _ in range(relay_server.MAX_VIEWER_MSGS + 5):
                            vd.q.put_nowait(frame)
                        await asyncio.wait_for(relay_server.handle(vd, state=state7), timeout=5.0)
                        assert vd.q.qsize() >= 3, f"read on past the limit: {frame[:9]}"
                # a host's are not counted: it has a whole party's to send
                for i in range(3 * relay_server.MAX_VIEWER_MSGS):
                    ha.q.put_nowait(json.dumps({"type": "state", "seq": i}))
                await asyncio.sleep(0.1)
                assert ha.q.empty() and not ha.closed and c7 in state7.rooms
                await ha.close()
                await asyncio.gather(ta, tva, return_exceptions=True)
            finally:
                relay_server.MAX_ROOMS, relay_server.MAX_VIEWERS = real_rooms, real_viewers
                for r in list(state.rooms.values()) + list(state4.rooms.values()) + list(state7.rooms.values()):
                    if r.expiry:
                        r.expiry.cancel()
        finally:
            relay_server.websockets.broadcast = real_bcast

    asyncio.run(scenario())
    print("hardening: displaced host, end_room cleanup, cache cap, MAX_CONNS, handshake timeout, "
          "limits, one verdict a viewer")


def check_viewer_cannot_drop_the_host(url):
    """A viewer's message for the host is written out again by the relay,
    with every character outside ASCII as an escape: a frame the relay took
    could leave it three times the size, over what the host's end reads -
    which then closed its own connection (1009). One message from any
    viewer put the host off the relay. Such a frame is not passed on now,
    and the host's end reads frames that large from a relay that does."""
    import queue
    import threading
    import session
    from websockets.sync.server import serve

    hin, vin = queue.Queue(), queue.Queue()
    host = session.Link(url, hin)
    host.send({"type": "create", "password": None, "meta": {}})
    code = hin.get(timeout=5)["code"]
    viewer = session.Link(url, vin)
    viewer.send({"type": "join", "code": code, "password": None})
    while vin.get(timeout=5).get("type") != "joined":
        pass
    while hin.get(timeout=5).get("type") != "viewers":
        pass
    big = json.dumps({"type": "verified", "ok": True, "note": "\u00e9" * 200000},
                     ensure_ascii=False)
    assert relay_server.MAX_VIEWER_MSG < len(big.encode()) < relay_server.MAX_MSG
    assert len(json.dumps(json.loads(big))) > session.MAX_MSG     # as the relay would write it
    viewer.ws.send(big)
    viewer.send({"type": "verified", "ok": True, "offset": 0.25})
    got = hin.get(timeout=5)
    assert got == {"type": "verified", "ok": True, "offset": 0.25, "viewers": 1}, \
        {k: (v if len(str(v)) < 60 else "...") for k, v in got.items()}
    assert host.alive and viewer.alive
    host.send({"type": "end"})
    host.close()
    viewer.close()

    # a relay that does pass such a frame on (every one before this): read, not fatal
    frames = [json.dumps({"type": "verified", "note": "\u00e9" * 200000}),
              # the most a relay can make of a frame it took: six times MAX_MSG
              json.dumps({"type": "longest", "note": "\x7f" * (session.MAX_MSG - 40)}),
              json.dumps({"type": "after"}),
              json.dumps({"type": "huge", "note": "x" * session.MAX_FRAME}),
              json.dumps({"type": "never"})]
    assert session.MAX_MSG < len(frames[0]) < len(frames[1]) < session.MAX_FRAME

    def old_relay(ws):
        try:
            for frame in frames:
                ws.send(frame)
            ws.recv()
        except Exception:
            pass

    with serve(old_relay, "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            inbox = queue.Queue()
            link = session.Link(f"ws://127.0.0.1:{server.socket.getsockname()[1]}", inbox)
            seen = [inbox.get(timeout=5)["type"] for _ in range(4)]
            # ...but not without limit: a frame over MAX_FRAME still ends the connection
            assert seen == ["verified", "longest", "after", "_closed"], seen
            link.close()
        finally:
            server.shutdown()
    print("a viewer's oversized message: not passed to the host, and the host's end reads "
          "what an older relay passes on")


def main():
    check_cache_keys()
    check_code_alphabet()
    check_in_process_hardening()
    port = free_port()
    url = f"ws://127.0.0.1:{port}"
    relay = subprocess.Popen([sys.executable, "relay_server.py",
                              "--port", str(port), "--host-grace", "2"])
    try:
        wait_for_relay(port, proc=relay)
        check_viewer_cannot_drop_the_host(url)

        host = connect(url)
        send(host, {"type": "create", "password": "swordfish",
                    "meta": {"title": "test film", "duration": 5400}})
        created = recv(host)
        assert created["type"] == "created", created
        code, token = created["code"], created["token"]
        print(f"room created: {code}")

        # host publishes fingerprint + first state BEFORE anyone joins
        send(host, {"type": "fp_meta", "ck": "fp_meta", "chunks": 1,
                    "words": 4, "duration": 5400, "title": "test film"})
        send(host, {"type": "fp_chunk", "ck": "fp_chunk_0", "i": 0,
                    "data": "AAABAAIAAwA="})
        send(host, {"type": "state", "ck": "state", "seq": 0, "pos": 100.0,
                    "utc": 123.0, "playing": True, "default_delay": 9})

        # wrong password rejected
        v_bad = connect(url)
        send(v_bad, {"type": "join", "code": code, "password": "nope"})
        assert recv(v_bad)["reason"] == "wrong password"
        v_bad.close()
        print("wrong password: rejected")

        # unknown room rejected
        v_lost = connect(url)
        send(v_lost, {"type": "join", "code": "XXXX-XXXX", "password": None})
        assert recv(v_lost)["reason"] == "no such session"
        v_lost.close()
        print("unknown room: rejected")

        # late joiner gets the cached fingerprint and state immediately
        viewer = connect(url)
        send(viewer, {"type": "join", "code": code, "password": "swordfish"})
        got = [recv(viewer) for _ in range(4)]
        kinds = sorted(m["type"] for m in got)
        assert kinds == ["fp_chunk", "fp_meta", "joined", "state"], kinds
        print("late joiner: received cached fp_meta, fp_chunk and state")
        assert recv(host)["type"] == "viewers"

        # live broadcast reaches the viewer
        send(host, {"type": "state", "ck": "state", "seq": 1, "pos": 130.0,
                    "utc": 153.0, "playing": False, "default_delay": 9})
        live = recv(viewer)
        assert live["seq"] == 1 and live["playing"] is False
        send(host, {"type": "voice", "t0": 150.0, "data": "AAAA"})
        assert recv(viewer)["type"] == "voice"
        print("live broadcast: state + voice reach the viewer")

        # viewer -> host routing (verified + hello)
        send(viewer, {"type": "verified", "ok": True, "offset": 0.25})
        routed = recv(host)
        assert routed["type"] == "verified" and routed["ok"] is True
        send(viewer, {"type": "hello", "name": "viewer-1"})
        hello = recv(host)
        assert hello["type"] == "hello" and hello["viewers"] == 1
        print("viewer->host routing: verified and hello messages delivered")

        # malformed input is ignored, not fatal to the host's handler
        host.send("[1, 2, 3]")
        send(host, {"no": "type"})
        send(host, {"type": 7})
        send(host, {"type": "fp_chunk", "ck": "anything-at-all", "i": 0,
                    "data": ""})
        # other spellings of chunk 0, which used to get slots of their own
        for ck in ("fp_chunk_00", "fp_chunk_000", "fp_chunk_\u0660",
                   "fp_chunk_0\n"):
            send(host, {"type": "fp_chunk", "ck": ck, "i": 0, "data": ""})
        send(host, {"type": "state", "ck": "state", "seq": 2, "pos": 131.0,
                    "utc": 154.0, "playing": True, "default_delay": 9})
        got = recv(viewer)
        while got["type"] != "state":        # the junk chunk still relays
            got = recv(viewer)
        assert got["seq"] == 2
        print("malformed messages: ignored; the room keeps working")

        # a dropped host is 'away', not gone, and can resume with its token
        host.close()
        assert recv(viewer)["type"] == "host_away"
        # a viewer joining while the host is away is told host_away=True
        v_away = connect(url)
        send(v_away, {"type": "join", "code": code, "password": "swordfish"})
        got_away = [recv(v_away) for _ in range(4)]
        joined_away = next(m for m in got_away if m["type"] == "joined")
        assert joined_away["host_away"] is True, joined_away
        v_away.close()
        thief = connect(url)
        send(thief, {"type": "resume", "code": code, "token": "guess"})
        assert recv(thief)["type"] == "error"
        thief.close()
        host = connect(url)
        send(host, {"type": "resume", "code": code, "token": token})
        assert recv(host)["type"] == "resumed"
        assert recv(viewer)["type"] == "host_back"
        assert recv(host) == {"type": "viewers", "n": 1}
        send(host, {"type": "state", "ck": "state", "seq": 3, "pos": 140.0,
                    "utc": 163.0, "playing": True, "default_delay": 9})
        assert recv(viewer)["seq"] == 3
        print("host reconnect: away -> resumed with token (not without)")

        # a host can reconnect while the relay still holds its old socket -
        # half-open after a network blip, which keepalive takes 40 s to
        # notice. The session ends on any refusal, so the token displaces
        # that socket; a wrong token is still refused.
        thief = connect(url)
        send(thief, {"type": "resume", "code": code, "token": "guess"})
        assert recv(thief) == {"type": "error", "reason": "cannot resume"}
        thief.close()
        stale = host
        host = connect(url)
        send(host, {"type": "resume", "code": code, "token": token})
        got = recv(host)
        assert got["type"] == "resumed", f"resume over a live socket: {got}"
        assert recv(viewer)["type"] == "host_back"
        assert recv(host) == {"type": "viewers", "n": 1}
        try:
            got = recv(stale)
            raise AssertionError(f"displaced socket still open: {got}")
        except TimeoutError:
            raise AssertionError("the relay never closed the displaced socket")
        except ConnectionClosed:
            pass
        time.sleep(0.3)                      # its handler has exited
        send(host, {"type": "state", "ck": "state", "seq": 4, "pos": 150.0,
                    "utc": 173.0, "playing": True, "default_delay": 9})
        got = recv(viewer)
        assert got.get("seq") == 4, got      # no host_away from the old one
        print("stale host socket: displaced by its token, and closed")

        # ...and one that never answers the relay's close must not hold up
        # the resume: a client gives up on an attempt after 10 s, which is
        # also the relay's close timeout
        quiet = quiet_link({"type": "resume", "code": code, "token": token}, port)
        assert recv(viewer)["type"] == "host_back"    # quiet holds the room
        host.close()
        host = connect(url)
        send(host, {"type": "resume", "code": code, "token": token})
        try:
            got = recv(host, timeout=3)
        except TimeoutError:
            raise AssertionError("resume waited on the dead socket's close")
        assert got["type"] == "resumed", got
        assert recv(viewer)["type"] == "host_back"
        assert recv(host) == {"type": "viewers", "n": 1}
        quiet.sendall(bytes([0x88, 0x80]) + os.urandom(4))  # answer at last
        while quiet.recv(4096):              # until the relay hangs up
            pass
        quiet.close()
        time.sleep(0.3)
        send(host, {"type": "state", "ck": "state", "seq": 5, "pos": 160.0,
                    "utc": 183.0, "playing": True, "default_delay": 9})
        got = recv(viewer)
        assert got.get("seq") == 5, got
        print("unresponsive host socket: displaced without waiting on it")

        # non-ASCII password/token must never crash handle() with TypeError
        v_uni = connect(url)
        send(v_uni, {"type": "join", "code": code, "password": "caf\u00e9"})
        assert recv(v_uni) == {"type": "error", "reason": "wrong password"}
        send(v_uni, {"type": "resume", "code": code, "token": "tok\u00e9n"})
        assert recv(v_uni) == {"type": "error", "reason": "cannot resume"}
        v_uni.close()

        h_uni = connect(url)
        send(h_uni, {"type": "create", "password": "caf\u00e9-\U0001f511", "meta": {}})
        c_uni = recv(h_uni)["code"]
        v_uni_bad = connect(url)
        send(v_uni_bad, {"type": "join", "code": c_uni, "password": "cafe"})
        assert recv(v_uni_bad) == {"type": "error", "reason": "wrong password"}
        v_uni_bad.close()
        v_uni_ok = connect(url)
        send(v_uni_ok, {"type": "join", "code": c_uni, "password": "caf\u00e9-\U0001f511"})
        assert recv(v_uni_ok)["type"] == "joined"
        send(h_uni, {"type": "end"})
        assert recv(v_uni_ok, timeout=2)["type"] == "ended"
        v_uni_ok.close()
        h_uni.close()
        print("non-ASCII auth: UTF-8 passwords and tokens handled without TypeError")

        # auth brute-force: MAX_AUTH_FAILS wrong guesses close the socket
        brute = connect(url)
        for _ in range(relay_server.MAX_AUTH_FAILS):
            send(brute, {"type": "join", "code": code, "password": "wrong"})
            assert recv(brute)["reason"] == "wrong password"
        try:
            extra = recv(brute, timeout=3)
            raise AssertionError(f"brute-force socket stayed open: {extra}")
        except ConnectionClosed:
            pass
        brute.close()
        print("auth brute-force: connection closed after MAX_AUTH_FAILS attempts")

        # a late joiner after all that: cache holds only the known keys
        late = connect(url)
        send(late, {"type": "join", "code": code, "password": "swordfish"})
        kinds = sorted(recv(late)["type"] for _ in range(4))
        assert kinds == ["fp_chunk", "fp_meta", "joined", "state"], kinds
        try:
            extra = recv(late, timeout=0.5)
            raise AssertionError(f"unexpected cached message: {extra}")
        except TimeoutError:
            pass
        late.close()
        recv(host)                           # viewers: 2
        recv(host)                           # viewers: 1
        print("cache: only state / fp_meta / fp_chunk_N are kept")

        # a host that leaves without coming back ends it after the grace
        host.close()
        assert recv(viewer)["type"] == "host_away"
        assert recv(viewer, timeout=6)["type"] == "ended"
        viewer.close()
        print("teardown: grace period expired -> viewers told it ended")

        # a host that says "end" ends it immediately and closes viewer sockets
        host = connect(url)
        send(host, {"type": "create", "password": None, "meta": {}})
        code2 = recv(host)["code"]
        v2 = connect(url)
        send(v2, {"type": "join", "code": code2, "password": None})
        assert recv(v2)["type"] == "joined"
        send(host, {"type": "end"})
        assert recv(v2, timeout=2)["type"] == "ended"
        try:
            extra = recv(v2, timeout=2)
            raise AssertionError(f"viewer socket stayed open after end: {extra}")
        except ConnectionClosed:
            pass
        v2.close()
        host.close()
        print("explicit end: viewers told at once and closed")

        print("RELAY TEST PASSED")
    finally:
        stop_proc(relay)


if __name__ == "__main__":
    main()
