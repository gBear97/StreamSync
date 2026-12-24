"""StreamSync session relay.

A tiny WebSocket room broker: one host per room, many viewers. Everything
that passes through is session metadata - positions, timestamps and
non-invertible fingerprint hashes. No media content exists anywhere in
this protocol, so the relay stores and forwards nothing copyrighted.

Run:  python relay_server.py [--port 8765] [--host 127.0.0.1]
--host 127.0.0.1 listens to this computer alone - all a tunnel on the same
computer needs, and no firewall asks about it. StreamSync's Watch party
runs this same relay inside the app that way (hosting.LocalRelay).
It's a single asyncio process; MAX_CONNS people on one instance is fine
because traffic is a few small messages per second per room, and fan-out
never waits on any one viewer: a slow connection drops its own messages
instead of stalling the room.

A host whose connection drops keeps its room for --host-grace seconds
(viewers are told the host is away) and can reclaim it with the token it
was given at creation - also before the relay has noticed the old
connection is dead, which the token displaces. A host that means to
leave says "end".
"""

import argparse
import asyncio
import json
import re
import secrets
import time

import websockets

MAX_MSG = 512 * 1024          # largest single frame (film fingerprint chunk)
MAX_VIEWER_MSG = 4096         # ...and the largest a viewer has for the host (a verification
                              # result is a few dozen bytes): it is written out again for the
                              # host, and can leave up to three times the size it came in at
MAX_VIEWER_MSGS = 100         # ...and the most of them: a viewer has one verdict to give,
                              # and one that keeps on talking is cut off
MAX_VIEWERS = 5000
MAX_ROOMS = 10000
MAX_CONNS = 2000              # server-wide active connection cap
MAX_FP_CHUNKS = 256           # 256 x 16384 words is a 290-hour film
MAX_ROOM_CACHE_BYTES = 16 * 1024 * 1024  # 256 x 44 KB base64 chunks is ~11.5 MB
HANDSHAKE_TIMEOUT = 15.0      # seconds to create, join, or resume
MAX_AUTH_FAILS = 5            # failed join/resume attempts before closing
AUTH_FAIL_DELAY = 0.1         # brief backoff step per failed auth attempt
HOST_GRACE = 60.0
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
# ASCII digits only, at most three of them: \d would also take Unicode
# digits, and an unbounded run lets leading zeros spell one chunk number
# endlessly many ways.
_CHUNK_KEY = re.compile(r"fp_chunk_([0-9]{1,3})")


class RelayState:
    """Mutable state for one relay instance (rooms, in-flight closes, and
    active connection count), kept separate per server so overlapping
    LocalRelay threads never share or wipe each other's rooms."""

    def __init__(self):
        self.rooms = {}          # code -> Room
        self.closing = set()     # close handshakes of displaced/ended sockets
        self.conns = 0


_default_state = RelayState()
rooms = _default_state.rooms
closing = _default_state.closing


class Room:
    def __init__(self, code, password, meta, host_ws):
        self.code = code
        self.password = password
        self.meta = meta
        self.host = host_ws
        self.token = secrets.token_urlsafe(18)
        self.viewers = set()
        self.cached = {}   # last state / film-fingerprint msgs for late joiners
        self.cached_bytes = 0
        self.expiry = None


def _raw_bytes(raw):
    return len(raw.encode("utf-8")) if isinstance(raw, str) else len(raw)


def _same_secret(a, b):
    """Constant-time string comparison safe for non-ASCII UTF-8 strings
    (secrets.compare_digest rejects non-ASCII str with TypeError)."""
    return secrets.compare_digest(
        a.encode("utf-8", "surrogatepass"),
        b.encode("utf-8", "surrogatepass"),
    )


def make_code(state=None):
    state = _default_state if state is None else state
    while True:
        code = "-".join("".join(secrets.choice(CODE_ALPHABET) for _ in range(4))
                        for _ in range(2))
        if code not in state.rooms:
            return code


async def send(ws, obj):
    if ws is None:
        return
    try:
        await ws.send(json.dumps(obj))
    except websockets.ConnectionClosed:
        pass


def broadcast(room, text):
    websockets.broadcast(room.viewers, text)


def cache_key(msg, t):
    """Which late-joiner cache slot a host message fills, or None. Only a
    fixed set of keys, so a host cannot grow the relay's memory at will:
    state, fp_meta and fp_chunk_0 to fp_chunk_{MAX_FP_CHUNKS - 1}.

    A chunk's key is rebuilt from its number rather than kept as sent.
    Kept as sent, "fp_chunk_01", "fp_chunk_001" and so on - and the same
    in Unicode digits - each took a slot of their own, so one connection
    could fill the relay's memory however far it liked. The client sends
    f"fp_chunk_{i}" (session.py), which comes out unchanged."""
    if t in ("state", "fp_meta"):
        return t
    if t == "fp_chunk":
        m = _CHUNK_KEY.fullmatch(str(msg.get("ck", "")))
        if m and int(m.group(1)) < MAX_FP_CHUNKS:
            return f"fp_chunk_{int(m.group(1))}"
    return None


def end_room(room, state=None):
    state = _default_state if state is None else state
    if state.rooms.get(room.code) is room:
        del state.rooms[room.code]
    if room.expiry is not None:
        try:
            cur = asyncio.current_task()
        except RuntimeError:
            cur = None
        if room.expiry is not cur:
            room.expiry.cancel()
        room.expiry = None
    viewers = list(room.viewers)
    room.viewers.clear()
    room.cached.clear()
    room.cached_bytes = 0
    if viewers:
        websockets.broadcast(viewers, json.dumps({"type": "ended"}))
        for v in viewers:
            drop(v, state)


async def expire(room, grace, state=None):
    await asyncio.sleep(grace)
    if room.host is None:
        end_room(room, state)


def drop(ws, state=None):
    """Close a socket without waiting for it. A dead peer never answers
    the close handshake, so awaiting it would hold up a new host's resume
    for the whole close timeout (10 s) - as long as the client waits for
    that reply before giving up on the attempt."""
    state = _default_state if state is None else state
    task = asyncio.ensure_future(ws.close())
    state.closing.add(task)            # the loop only holds tasks weakly
    task.add_done_callback(state.closing.discard)


async def handle(ws, grace=HOST_GRACE, state=None,
                 handshake_timeout=HANDSHAKE_TIMEOUT):
    state = _default_state if state is None else state
    if state.conns >= MAX_CONNS:
        await send(ws, {"type": "error", "reason": "relay busy"})
        await ws.close()
        return
    state.conns += 1
    role, room = None, None
    auth_fails = 0
    told, heard = set(), 0      # what it has told the host, and its messages so far (not a host's)
    handshake_deadline = time.monotonic() + handshake_timeout
    try:
        while True:
            try:
                if role is None:
                    left = handshake_deadline - time.monotonic()
                    if left <= 0:
                        break
                    raw = await asyncio.wait_for(ws.recv(), timeout=left)
                else:
                    raw = await ws.recv()
            except (websockets.ConnectionClosed, asyncio.TimeoutError):
                break

            # Counted before anything is made of it: a frame that was not a
            # JSON object was passed over uncounted, and 280,000 of them in
            # four seconds held an honest viewer's states up by 0.8 s.
            raw_size = _raw_bytes(raw)
            if role != "host":
                heard += 1
                if heard > MAX_VIEWER_MSGS:
                    drop(ws, state)
                    break
            if raw_size > (MAX_VIEWER_MSG if role == "viewer" else MAX_MSG):
                continue
            try:
                msg = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if not isinstance(msg, dict):
                continue
            t = msg.get("type")
            if not isinstance(t, str):
                continue

            if t == "create" and role is None:
                if len(state.rooms) >= MAX_ROOMS:
                    await send(ws, {"type": "error", "reason": "relay full"})
                    continue
                meta = msg.get("meta")
                raw_pw = msg.get("password")
                password = str(raw_pw) if raw_pw else None
                room = Room(make_code(state), password,
                            meta if isinstance(meta, dict) else {}, ws)
                state.rooms[room.code] = room
                role = "host"
                await send(ws, {"type": "created", "code": room.code,
                                "token": room.token})

            elif t == "resume" and role is None:
                r = state.rooms.get(str(msg.get("code", "")).strip().upper())
                if r is None or not _same_secret(
                        str(msg.get("token", "")), r.token):
                    auth_fails += 1
                    await send(ws, {"type": "error", "reason": "cannot resume"})
                    if auth_fails >= MAX_AUTH_FAILS:
                        break
                    await asyncio.sleep(AUTH_FAIL_DELAY * auth_fails)
                else:
                    # A host socket still registered here is stale: the
                    # host has reconnected, typically after a blip left the
                    # old one half-open, which keepalive takes 40 s to
                    # notice. Refusing would end the session (the client
                    # treats any error as fatal), so the token displaces
                    # it. Rebind first, so the old handler's finally sees
                    # room.host is not its socket and leaves the room be.
                    old, room, role = r.host, r, "host"
                    room.host = ws
                    if room.expiry:
                        room.expiry.cancel()
                        room.expiry = None
                    if old is not None and old is not ws:
                        drop(old, state)
                    await send(ws, {"type": "resumed", "code": room.code})
                    broadcast(room, json.dumps({"type": "host_back"}))
                    await send(ws, {"type": "viewers", "n": len(room.viewers)})

            elif t == "join" and role is None:
                code = str(msg.get("code", "")).strip().upper()
                r = state.rooms.get(code)
                raw_pw = msg.get("password")
                given_pw = str(raw_pw) if raw_pw is not None else ""
                if r is None:
                    auth_fails += 1
                    await send(ws, {"type": "error", "reason": "no such session"})
                    if auth_fails >= MAX_AUTH_FAILS:
                        break
                    await asyncio.sleep(AUTH_FAIL_DELAY * auth_fails)
                elif r.password and not _same_secret(given_pw, r.password):
                    auth_fails += 1
                    await send(ws, {"type": "error", "reason": "wrong password"})
                    if auth_fails >= MAX_AUTH_FAILS:
                        break
                    await asyncio.sleep(AUTH_FAIL_DELAY * auth_fails)
                elif len(r.viewers) >= MAX_VIEWERS:
                    await send(ws, {"type": "error", "reason": "session full"})
                else:
                    room, role = r, "viewer"
                    room.viewers.add(ws)
                    await send(ws, {"type": "joined", "meta": room.meta,
                                    "viewers": len(room.viewers),
                                    "host_away": room.host is None})
                    try:
                        for cached in list(room.cached.values()):
                            await ws.send(cached)
                    except websockets.ConnectionClosed:
                        break
                    await send(room.host, {"type": "viewers",
                                           "n": len(room.viewers)})

            elif role == "host" and room is not None and room.host is ws:
                if t == "end":
                    end_room(room, state)
                    room = None
                    break
                # host messages flow to every viewer; cache the ones a late
                # joiner needs (current state, film fingerprint chunks)
                key = cache_key(msg, t)
                if key:
                    old_raw = room.cached.get(key)
                    old_size = 0 if old_raw is None else _raw_bytes(old_raw)
                    if room.cached_bytes - old_size + raw_size <= MAX_ROOM_CACHE_BYTES:
                        room.cached[key] = raw
                        room.cached_bytes += raw_size - old_size
                broadcast(room, raw)

            elif role == "host" and room is not None:
                break

            elif role == "viewer" and room is not None:
                if state.rooms.get(room.code) is not room:
                    break
                # viewer -> host only (verification results, hellos), and
                # each once: one viewer sending verdicts without end put
                # 6,700 lines a second into the host's window
                if t in ("verified", "hello") and t not in told:
                    told.add(t)
                    await send(room.host, msg | {"viewers": len(room.viewers)})
    finally:
        state.conns -= 1
        if room is not None:
            if role == "host" and room.host is ws:
                room.host = None
                if state.rooms.get(room.code) is room:
                    broadcast(room, json.dumps({"type": "host_away"}))
                    room.expiry = asyncio.ensure_future(expire(room, grace, state))
            elif role == "viewer":
                was_in = ws in room.viewers
                room.viewers.discard(ws)
                if was_in and state.rooms.get(room.code) is room:
                    await send(room.host, {"type": "viewers",
                                           "n": len(room.viewers)})


async def main(port, grace=HOST_GRACE, host="0.0.0.0", state=None):
    state = _default_state if state is None else state

    async def handler(ws):
        await handle(ws, grace, state=state)

    async with websockets.serve(handler, host, port, max_size=MAX_MSG):
        print(f"StreamSync relay listening on {'' if host == '0.0.0.0' else host}:{port}")
        await asyncio.Future()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="0.0.0.0",
                    help="address to listen on: 127.0.0.1 for a tunnel on this "
                         "computer (default: every network)")
    ap.add_argument("--host-grace", type=float, default=HOST_GRACE,
                    help="seconds a disconnected host may take to resume")
    args = ap.parse_args()
    asyncio.run(main(args.port, args.host_grace, args.host))
