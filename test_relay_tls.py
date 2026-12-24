"""A watch party relay at a wss:// address, verified the way the shipped
app verifies one.

The bug this guards: session.Link opened every relay with websockets'
defaults, so a wss:// relay - a Cloudflare tunnel's, say - was verified
with Python's default SSL context. In the shipped Mac app that context
has no CA roots at all (see netcerts.py), so the connection failed with
CERTIFICATE_VERIFY_FAILED and the watch party said only "could not reach
the relay". Run from a checkout whose Python has its own roots, nothing
showed.

  - which context each scheme gets, with websockets' connect stubbed:
    wss:// netcerts' shared one, ws:// none at all, as before;
  - the widen-and-retry netcerts.urlopen does, for a websocket;
  - a real round trip through relay_server.py behind a TLS front, as a
    tunnel puts one in front of it, with a throwaway CA standing in for
    the bundled roots and OpenSSL's own CA paths taken away - the shipped
    app's situation. Also the TLS-inspecting network, where only the
    keychain's roots can verify, and a certificate no root vouches for,
    which must still be refused;
  - what the watch party says when it gives up: what the last attempt
    ran into - a pasted https:// address, a certificate that did not
    verify, a web server or tunnel answering instead of a relay - where
    all of it used to read "could not reach the relay", like a relay
    that is simply down (which still reads just that).

The round trip needs the openssl command to make certificates; where
there is none (some Windows setups) it is skipped and says so.

    python3 test_relay_tls.py
"""

import ast
import asyncio
import http.server
import os
import queue
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time

import websockets.sync.client as wsclient

import netcerts
import session

fails = []


def check(label, got, want):
    if got != want:
        fails.append(f"{label}: got {got!r}, wanted {want!r}")


def ok(label, cond):
    if not cond:
        fails.append(label)


# --- which context each scheme gets -------------------------------------

class FakeWs:
    def __iter__(self):
        return iter(())        # the pump thread ends at once

    def send(self, data):
        pass

    def close(self):
        pass


class FakeConnect:
    """Stands in for websockets' connect; records what it was given."""

    def __init__(self, fail_first=None):
        self.calls = []
        self.fail_first = fail_first

    def __call__(self, url, **kw):
        self.calls.append((url, kw))
        if self.fail_first is not None and len(self.calls) == 1:
            raise self.fail_first
        return self

    def __enter__(self):
        return FakeWs()


def _find_ws_clients(source, rel):
    """AST scan for any websockets client connect import or call."""
    tree = ast.parse(source, filename=rel)
    ws_mods = set()        # imported aliases of websockets or websockets.*client*
    client_connects = set()
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "websockets" or (
                        alias.name.startswith("websockets.")
                        and "client" in alias.name.split(".")):
                    ws_mods.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            is_ws_client = (mod == "websockets" or (
                mod.startswith("websockets.") and "client" in mod.split(".")))
            for alias in node.names:
                if is_ws_client and alias.name == "connect":
                    hits.append(f"{rel}:{node.lineno}")
                    client_connects.add(alias.asname or alias.name)
                elif mod.startswith("websockets") and alias.name == "client":
                    ws_mods.add(alias.asname or alias.name)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Attribute) and fn.attr == "connect":
            cur = fn.value
            parts = []
            while isinstance(cur, ast.Attribute):
                parts.append(cur.attr)
                cur = cur.value
            if isinstance(cur, ast.Name) and cur.id in ws_mods:
                hits.append(f"{rel}:{node.lineno}")
    return sorted(set(hits))


def check_schemes_and_static_guard():
    real_connect = wsclient.connect
    real_widen = netcerts._widen
    try:
        for url in ("wss://relay.example", "WSS://relay.example:443/room",
                    "wss://birmingham-imagine.trycloudflare.com"):
            fake = wsclient.connect = FakeConnect()
            link = session.Link(url, queue.Queue())
            url_, kw = fake.calls[0]
            check(f"{url}: opened once", len(fake.calls), 1)
            ok(f"{url}: given netcerts' shared context",
               kw.get("ssl") is netcerts.context())
            check(f"{url}: max_size", kw.get("max_size", "absent"), session.MAX_FRAME)
            check(f"{url}: open_timeout", kw.get("open_timeout"), 10)
            link.close()

        # ws:// exactly as before: websockets refuses an ssl argument there.
        for url in ("ws://localhost:8765", "ws://203.0.113.7:8765",
                    "ws://birmingham-imagine.trycloudflare.com"):
            fake = wsclient.connect = FakeConnect()
            session.Link(url, queue.Queue()).close()
            check(f"{url}: arguments", fake.calls,
                  [(url, {"max_size": session.MAX_FRAME, "open_timeout": 10})])

        # A failure to verify widens the roots and tries once more ...
        widened = []
        netcerts._widen = lambda: widened.append(1) or True
        fake = wsclient.connect = FakeConnect(
            ssl.SSLCertVerificationError("certificate verify failed"))
        try:
            session._open("wss://relay.example")
        except Exception as e:
            fails.append(f"a verification failure was not retried: {e!r}")
        check("retried once after widening", (len(fake.calls), len(widened)),
              (2, 1))

        # ... but not when widening found nothing new ...
        netcerts._widen = lambda: False
        fake = wsclient.connect = FakeConnect(
            ssl.SSLCertVerificationError("certificate verify failed"))
        try:
            session._open("wss://relay.example")
            fails.append("a verification failure with nothing to widen passed")
        except ssl.SSLCertVerificationError:
            pass
        check("no retry with nothing new to trust", len(fake.calls), 1)

        # ... and a relay that is simply not there is not a TLS problem.
        netcerts._widen = lambda: widened.append(1) or True
        widened.clear()
        fake = wsclient.connect = FakeConnect(ConnectionRefusedError("nope"))
        try:
            session._open("wss://relay.example")
            fails.append("a refused connection was swallowed")
        except ConnectionRefusedError:
            pass
        check("no retry or widening on a refused connection",
              (len(fake.calls), len(widened)), (1, 0))
    finally:
        wsclient.connect = real_connect
        netcerts._widen = real_widen

    # --- nothing else opens a websocket ----------------------------------
    # session._open is the one place a relay connection gets its roots, so a
    # second client elsewhere (including inside ui/) would bring the bug back.
    here = os.path.dirname(os.path.abspath(__file__))
    offenders = []
    for root, dirs, files in os.walk(here):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".")
                         and d not in ("__pycache__", "venv", "build", "dist"))
        for name in sorted(files):
            if not name.endswith(".py") or name.startswith("test_"):
                continue
            full = os.path.join(root, name)
            rel = os.path.relpath(full, here).replace(os.sep, "/")
            if rel == "session.py":
                continue
            with open(full, encoding="utf-8") as f:
                offenders.extend(_find_ws_clients(f.read(), rel))
    check("no websocket client outside session._open", offenders, [])
    # Verify the AST detector itself flags real client imports/calls
    ok("AST guard catches websockets.connect",
       bool(_find_ws_clients("import websockets\nwebsockets.connect('wss://x')\n", "x.py")))
    ok("AST guard catches from websockets.sync.client import connect",
       bool(_find_ws_clients("from websockets.sync.client import connect\n", "x.py")))
    check("AST guard ignores websockets server",
          _find_ws_clients("from websockets.asyncio.server import serve\n", "x.py"), [])


# --- a real round trip over TLS ------------------------------------------

OPENSSL_CNF = """\
[req]
distinguished_name = dn
prompt = no
[dn]
CN = StreamSync test
[ca]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
[leaf]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = DNS:localhost, IP:127.0.0.1
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
"""


def make_certs(d):
    """A throwaway CA, a relay certificate it signed, and a self-signed
    one nobody vouches for. None of it is in any real trust store."""
    cnf = os.path.join(d, "openssl.cnf")
    with open(cnf, "w") as f:
        f.write(OPENSSL_CNF)
    p = {k: os.path.join(d, k) for k in
         ("ca.pem", "ca.key", "relay.csr", "relay.pem", "relay.key",
          "stranger.pem", "stranger.key")}
    steps = [
        ["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-subj", "/CN=StreamSync test CA", "-config", cnf,
         "-extensions", "ca", "-keyout", p["ca.key"], "-out", p["ca.pem"]],
        ["req", "-new", "-newkey", "rsa:2048", "-nodes",
         "-subj", "/CN=localhost", "-config", cnf,
         "-keyout", p["relay.key"], "-out", p["relay.csr"]],
        ["x509", "-req", "-in", p["relay.csr"], "-CA", p["ca.pem"],
         "-CAkey", p["ca.key"], "-set_serial", "2", "-days", "2",
         "-extfile", cnf, "-extensions", "leaf", "-out", p["relay.pem"]],
        ["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-subj", "/CN=localhost", "-config", cnf, "-extensions", "leaf",
         "-keyout", p["stranger.key"], "-out", p["stranger.pem"]],
    ]
    for args in steps:
        try:
            r = subprocess.run(["openssl"] + args, capture_output=True,
                               text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as e:
            return None, f"openssl could not run: {e}"
        if r.returncode != 0:
            return None, f"openssl {args[0]} failed: {r.stderr.strip()}"
    return p, None


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def tls_front(certfile, keyfile, backend_port):
    """Terminate TLS and pass the bytes through to the plain relay - what
    a tunnel does in front of one. Returns (port, stop_fn)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile, keyfile)
    # No TLS 1.3 session tickets. A server sends them as its handshake
    # ends, and over loopback they reach the client while it is still
    # writing its upgrade request - with websockets' reader thread already
    # reading the same TLS connection, which OpenSSL does not support. On
    # a busy machine about one connection in a hundred then lost its
    # request without a word and waited out open_timeout: "timed out while
    # waiting for handshake response". A real relay is a round trip away,
    # so its tickets come after the request has gone. Nothing here resumes
    # a session.
    ctx.num_tickets = 0
    ready, state = threading.Event(), {}

    async def pipe(r, w):
        try:
            while data := await r.read(65536):
                w.write(data)
                await w.drain()
        except Exception:
            pass
        finally:
            w.close()

    async def handle(cr, cw):
        try:
            br, bw = await asyncio.open_connection("127.0.0.1", backend_port)
        except OSError:
            cw.close()
            return
        await asyncio.gather(pipe(cr, bw), pipe(br, cw))

    async def serve():
        stop_ev = asyncio.Event()
        state["loop"] = asyncio.get_running_loop()
        state["stop"] = stop_ev
        srv = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=ctx)
        state["port"] = srv.sockets[0].getsockname()[1]
        ready.set()
        async with srv:
            await stop_ev.wait()

    th = threading.Thread(target=asyncio.run, args=(serve(),), daemon=True)
    th.start()
    if not ready.wait(10):
        raise RuntimeError("the TLS front did not start")

    def stop():
        loop, ev = state.get("loop"), state.get("stop")
        if loop is not None and ev is not None:
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass
        th.join(5)

    return state["port"], stop


def wait_for_port(port, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"nothing listening on {port}")


_REAL_CERTIFI = netcerts._load_certifi
_REAL_KEYCHAIN = netcerts._load_keychain


def rebuild(certifi=None, keychain=None, widened=False):
    """A fresh shared context from the given root sources (None: the real
    one), as the app builds it on first use."""
    netcerts._load_certifi = certifi or _REAL_CERTIFI
    netcerts._load_keychain = keychain or _REAL_KEYCHAIN
    netcerts._ctx = None
    netcerts._widened = widened
    netcerts.context()


def first(inbox, want, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            msg = inbox.get(timeout=0.5)
        except queue.Empty:
            continue
        if msg.get("type") == want:
            return msg
    raise AssertionError(f"no {want!r} from the relay")


def party(url):
    """Host and viewer through the relay, the way the sessions do it."""
    stop = threading.Event()
    deadline = time.monotonic() + 20
    hq, vq = queue.Queue(), queue.Queue()
    host, made = session._connect(
        url, hq, {"type": "create", "password": "swordfish",
                  "meta": {"title": "tls film"}},
        ("created",), stop, deadline)
    viewer, joined = session._connect(
        url, vq, {"type": "join", "code": made["code"],
                  "password": "swordfish"},
        ("joined",), stop, deadline)
    try:
        check("the viewer sees the host's film", joined["meta"],
              {"title": "tls film"})
        host.send({"type": "state", "ck": "state", "seq": 1, "pos": 42.5,
                   "utc": 1.0, "playing": True})
        check("host -> viewer", first(vq, "state")["pos"], 42.5)
        viewer.send({"type": "verified", "ok": True})
        ok("viewer -> host", first(hq, "verified")["ok"])
        host.send({"type": "end"})
        first(vq, "ended")
    finally:
        host.close()
        viewer.close()


REACH = "could not reach the relay"


def gives_up(url, within=0.5):
    """session._connect's message once it runs out of time - after one
    attempt, given half a second."""
    try:
        session._connect(url, queue.Queue(), {"type": "join", "code": "X"},
                         ("joined",), threading.Event(),
                         time.monotonic() + within)
    except RuntimeError as e:
        return str(e)
    return "connected"


class Answers(http.server.BaseHTTPRequestHandler):
    """A web server, not a relay: every request gets `status`."""
    status = 200
    protocol_version = "HTTP/1.1"     # websockets reads no status in 1.0

    def do_GET(self):
        self.send_response(self.status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


def hangs_up():
    """Reads the request and closes without a word. Returns (port, stop_fn)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    stop_ev = threading.Event()

    def serve():
        srv.settimeout(0.2)
        while not stop_ev.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    conn.recv(65536)
                except OSError:
                    pass

    th = threading.Thread(target=serve, daemon=True)
    th.start()

    def stop():
        stop_ev.set()
        try:
            srv.close()
        except OSError:
            pass
        th.join(5)

    return srv.getsockname()[1], stop


def main():
    fails.clear()
    check_schemes_and_static_guard()

    here = os.path.dirname(os.path.abspath(__file__))
    real_connect = wsclient.connect
    saved_env = {k: os.environ.get(k) for k in ("SSL_CERT_FILE", "SSL_CERT_DIR")}
    tmp = tempfile.mkdtemp(prefix="test_relay_tls-")
    stop_fronts = []
    try:
        certs, why = make_certs(tmp)
        stranger = None
        if certs is None:
            print(f"  TLS round trip SKIPPED: {why}")
            if sys.platform != "win32":
                fails.append(f"the TLS round trip could not run: {why}")
        else:
            relay_port = free_port()
            relay = subprocess.Popen([sys.executable, "relay_server.py",
                                      "--port", str(relay_port)], cwd=here)
            try:
                wait_for_port(relay_port)
                p_good, stop_good = tls_front(certs["relay.pem"], certs["relay.key"], relay_port)
                stop_fronts.append(stop_good)
                p_bad, stop_bad = tls_front(certs["stranger.pem"], certs["stranger.key"], relay_port)
                stop_fronts.append(stop_bad)
                url = f"wss://127.0.0.1:{p_good}"
                stranger = f"wss://127.0.0.1:{p_bad}"
                trust_ca = (lambda ctx: ctx.load_verify_locations(
                    cafile=certs["ca.pem"]) or True)

                # The shipped Mac app: OpenSSL's own CA paths lead nowhere, and
                # the roots it does have are the ones bundled with it - here the
                # throwaway CA, standing in for certifi.
                os.environ["SSL_CERT_FILE"] = os.path.join(tmp, "no-such-cert.pem")
                os.environ["SSL_CERT_DIR"] = os.path.join(tmp, "no-such-certs")

                # What session.Link did before: websockets' own default context,
                # which cannot verify the relay. If it could, the rest of this
                # would pass with or without the fix and prove nothing.
                try:
                    real_connect(url, open_timeout=5).__enter__().close()
                    fails.append("Python's default context verified the test relay "
                                 "by itself, so this test cannot see the bug")
                except ssl.SSLCertVerificationError:
                    print("  default context: CERTIFICATE_VERIFY_FAILED, as in the "
                          "shipped Mac app")

                rebuild(certifi=trust_ca, keychain=lambda ctx: False)
                try:
                    party(url)
                    print(f"  wss:// round trip through relay_server.py "
                          f"(roots from {netcerts._source}, "
                          f"widened={netcerts._widened})")
                except Exception as e:
                    fails.append(f"no wss:// watch party with the bundled roots: "
                                 f"{e!r}")

                # A network that inspects TLS: the bundled roots correctly reject
                # its certificate and only a root IT put in the keychain accepts
                # it. Real roots to start with, the CA reachable only by widening.
                rebuild()
                netcerts._load_certifi = lambda ctx: False
                netcerts._load_keychain = trust_ca
                try:
                    link = session.Link(url, queue.Queue())
                    link.close()
                    ok("got there by widening the roots", netcerts._widened)
                    print("  wss:// after widening to the keychain's roots")
                except Exception as e:
                    fails.append(f"widening did not rescue a wss:// relay: {e!r}")

                # Verification is still verification: a certificate no root
                # vouches for is refused, widened or not.
                try:
                    session.Link(stranger, queue.Queue()).close()
                    fails.append("a relay with an untrusted certificate was accepted")
                except ssl.SSLCertVerificationError:
                    print("  untrusted certificate refused")

                check("an untrusted certificate", gives_up(stranger),
                      f"{REACH} - its certificate did not verify")
                # ws:// to a TLS-only server - a tunnel's https side, say
                check("ws:// to a TLS server", gives_up("ws" + stranger[3:]),
                      f"{REACH} - it did not answer as a relay")
            finally:
                for fn in stop_fronts:
                    fn()
                stop_fronts.clear()
                relay.terminate()
                try:
                    relay.wait(10)
                except subprocess.TimeoutExpired:
                    relay.kill()
                    relay.wait(5)
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
                rebuild()

        # Addresses pasted from cloudflared, or typed without a scheme. websockets
        # refuses them before reaching for the network.
        for url in ("https://example-words-here.trycloudflare.com",
                    "http://example-words-here.trycloudflare.com", "localhost:8765"):
            check(f"{url}: says why", gives_up(url),
                  f"{REACH} - not a ws:// or wss:// address")

        # A relay that is not there reads as before.
        check("nothing listening", gives_up(f"ws://127.0.0.1:{free_port()}"), REACH)

        web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answers)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        try:
            for status, want in (
                    (200, "it answered HTTP 200, not as a relay"),
                    (404, "it answered HTTP 404, not as a relay"),
                    # a quick tunnel whose relay is not running ...
                    (502, "it answered HTTP 502; is the relay behind it running?"),
                    # ... and one whose cloudflared has stopped
                    (530, "it answered HTTP 530; is its tunnel still running?")):
                Answers.status = status
                check(f"a web server answering {status}",
                      gives_up(f"ws://127.0.0.1:{web.server_port}"),
                      f"{REACH} - {want}")
            # A quick tunnel whose 200 connections are taken answers 429. The relay
            # was reached, so not "could not reach" - just that the party is full.
            Answers.status = 429
            check("a full quick tunnel (429)",
                  gives_up(f"ws://127.0.0.1:{web.server_port}"),
                  "the party is full - a free Cloudflare tunnel takes about 200 people "
                  "at once (HTTP 429)")
            # wss:// to something that does not speak TLS - a plain relay, say
            check("wss:// to a plain server",
                  gives_up(f"wss://127.0.0.1:{web.server_port}"),
                  f"{REACH} - its TLS handshake failed")
        finally:
            web.shutdown()
            web.server_close()

        hang_port, stop_hang = hangs_up()
        try:
            check("a server that hangs up", gives_up(f"ws://127.0.0.1:{hang_port}"),
                  f"{REACH} - it did not answer as a relay")
        finally:
            stop_hang()

        # It still retries after a TLS failure, and only the last attempt counts:
        # a certificate that failed once and a relay then down reads as down.
        real_widen = netcerts._widen
        netcerts._widen = lambda: False
        try:
            tries = []

            def connect(url, **kw):
                tries.append(url)
                raise (ssl.SSLCertVerificationError("certificate verify failed")
                       if len(tries) == 1 else ConnectionRefusedError("down"))

            wsclient.connect = connect
            check("the last attempt is the one named",
                  (gives_up("wss://relay.example", within=1.5), len(tries)),
                  (REACH, 2))
        finally:
            wsclient.connect = real_connect
            netcerts._widen = real_widen
    finally:
        for fn in stop_fronts:
            fn()
        shutil.rmtree(tmp, ignore_errors=True)

    if fails:
        print("RELAY TLS TEST FAILED")
        for f in fails:
            print("  -", f)
        raise SystemExit(1)
    print("RELAY TLS TEST PASSED")


if __name__ == "__main__":
    main()
