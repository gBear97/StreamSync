"""Checks that HTTPS out of StreamSync has CA roots to verify against.

The bug this guards: a PyInstaller build shipped no certificate store, so
every HTTPS call from the installed .app died with CERTIFICATE_VERIFY_
FAILED and the updater never once reached GitHub. Running from a source
checkout hid it completely, because the system's own store was there.

So these tests do two things a source-checkout test can do:

  - exercise each root source on a context that starts empty, including
    with certifi made unavailable, which is the frozen app's situation;
  - refuse any new bare urlopen call across the source tree (including ui/),
    since bypassing netcerts is exactly how the bug comes back.

What they cannot do is prove the *built bundle* carries roots. That is
`StreamSync.app/Contents/MacOS/StreamSync --netcheck`, which CI runs
against the real app after building it.

    python3 test_netcerts.py
"""

import ast
import os
import ssl
import subprocess
import sys
import threading
import urllib.error
import urllib.request

import netcerts

# Used when no openssl CLI is at hand (Windows has none on PATH): a
# self-signed root made once for this test, in no real trust store either.
# Only loaded and counted, never used to verify, so its age is irrelevant.
EMBEDDED_ROOT = """\
-----BEGIN CERTIFICATE-----
MIIDNjCCAh6gAwIBAgITDY+NasOALKrkTCH3I/7ivSLMvTANBgkqhkiG9w0BAQsF
ADAqMSgwJgYDVQQDDB9TdHJlYW1TeW5jIHRlc3Qgcm9vdCAoZW1iZWRkZWQpMCAX
DTI2MDkyNDA1MTkzOVoYDzIxMjYwODMxMDUxOTM5WjAqMSgwJgYDVQQDDB9TdHJl
YW1TeW5jIHRlc3Qgcm9vdCAoZW1iZWRkZWQpMIIBIjANBgkqhkiG9w0BAQEFAAOC
AQ8AMIIBCgKCAQEA0RHN/5WPbNwydbjSF/GIstu3F/b3U0+0F2lcQTfkIp3CARtI
vEzDmtaurIUzLgxHlhf5/21/b1uM1pq4mRdynEpaCc9Y/Kx45SVWeCPRhk7yP7ds
JA5b+foubHl2K3K9Y6nyn/N5Nn1thdgxi4MELzTWtXr5BGLQ/ET10LvQKSsFDvgM
e0kqPQuq9gOHhd//qc1ZLKpnsgGH69xJLPvrdyNbf+BPepRcGOZjaW1Urtt7HzjV
8xZEscWZDBIHqP6dE8WolAyLqZ6GRientZ2/jUYVJokCqUbC6Joo4926zlQgB4Po
9LzWuBQl3ISPIgKCgXbewJr1U3RfpXkoj2VkYwIDAQABo1MwUTAdBgNVHQ4EFgQU
G/oBIYu0lYHeJ0B+kRew6aeC3EEwHwYDVR0jBBgwFoAUG/oBIYu0lYHeJ0B+kRew6
aeC3EEwDwYDVR0TAQH/BAUwAwEB/zANBgkqhkiG9w0BAQsFAAOCAQEAbf1FbDS3
6GyMI69fy32YnNqETZYh8+ecm0mfbTprXJ4KWtFjHJ33eR9aCg8nwXk9jc/qkOrT
6Ac3h1rFYptXF1lt8I+818EhuvYIT4e1iF16sOcJ8quEXnxC6TaMsAyY84qgso4e
tCC8JzdH2QSqJ9iEScTLYb2u1RHxVoPwaAnYdoe/+giBZYj1V1ULswYwYIcxBX9q
Jpqc0hC/KvELCp3kMbuLIlEAuawiXeH48qkSAleHWK7hUP8SC3Ls6+rxN/xCr9mx
1RDWai9Cau8Xk7iO0zwuH7v8Mar0yjionnRQUDm/qq7P4ie6hc/8LWU1ky/RLkBM
3J7bUGM7MAsIDA==
-----END CERTIFICATE-----
"""


def empty_context():
    """A context with no trust anchors, the way a frozen app starts out."""
    return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


class no_certifi:
    """Make `import certifi` fail, to stand in for a bundle without it."""

    def __enter__(self):
        self.saved = sys.modules.get("certifi", "absent")
        sys.modules["certifi"] = None  # import raises ImportError
        return self

    def __exit__(self, *exc):
        if self.saved == "absent":
            sys.modules.pop("certifi", None)
        else:
            sys.modules["certifi"] = self.saved


def throwaway_root():
    """A CA certificate that is certainly not in any real trust store."""
    try:
        r = subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-keyout", os.devnull, "-days", "1", "-subj",
             "/CN=StreamSync test root"],
            capture_output=True, text=True, timeout=60)
        if "BEGIN CERTIFICATE" in (r.stdout or ""):
            return r.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    return EMBEDDED_ROOT


def _attr_chain(node):
    """Dotted name for an Attribute/Name chain, or None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _bare_urlopen_lines(text, filename):
    """Line numbers where `text` calls urllib.request.urlopen (including via
    aliases or `from urllib.request import urlopen`)."""
    tree = ast.parse(text, filename=filename)
    req_modules = set()    # names bound to urllib.request
    urlopen_names = set()  # names bound to urllib.request.urlopen
    urllib_names = set()   # names bound to urllib

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name
                if alias.name == "urllib.request":
                    req_modules.add(alias.asname or "urllib.request")
                    if not alias.asname:
                        urllib_names.add("urllib")
                elif alias.name == "urllib":
                    urllib_names.add(bound)
        elif isinstance(node, ast.ImportFrom):
            if node.module == "urllib.request":
                for alias in node.names:
                    if alias.name == "urlopen":
                        urlopen_names.add(alias.asname or "urlopen")
            elif node.module == "urllib":
                for alias in node.names:
                    if alias.name == "request":
                        req_modules.add(alias.asname or "request")

    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Name) and fn.id in urlopen_names:
            hits.append(node.lineno)
        elif isinstance(fn, ast.Attribute) and fn.attr == "urlopen":
            owner = _attr_chain(fn.value)
            if owner in req_modules or (
                owner is not None
                and any(owner == f"{u}.request" for u in urllib_names)
            ):
                hits.append(node.lineno)
    return sorted(set(hits))


def _iter_source_files(here):
    """Yield (relpath, abspath) for top-level and ui/ Python files."""
    for name in sorted(os.listdir(here)):
        if name.endswith(".py"):
            yield name, os.path.join(here, name)
    ui_dir = os.path.join(here, "ui")
    if os.path.isdir(ui_dir):
        for root, dirs, files in os.walk(ui_dir):
            dirs[:] = sorted(d for d in dirs if d != "__pycache__")
            for name in sorted(files):
                if name.endswith(".py"):
                    full = os.path.join(root, name)
                    rel = os.path.relpath(full, here).replace(os.sep, "/")
                    yield rel, full


def main():
    fails = []

    def check(label, got, want):
        if got != want:
            fails.append(f"{label}: got {got!r}, wanted {want!r}")

    def ok(label, cond):
        if not cond:
            fails.append(label)

    # --- the context is actually verifying ----------------------------------
    # A context that trusts everything would make the whole updater pointless,
    # so assert the security properties, not just that a request succeeds.
    ctx = netcerts.context()
    check("verify mode", ctx.verify_mode, ssl.CERT_REQUIRED)
    check("hostname checking", ctx.check_hostname, True)
    ok("context is reused, not rebuilt per call", netcerts.context() is ctx)
    ok("the shared context has CA roots", netcerts._ca_count(ctx) > 0)

    # --- an empty context really is empty -----------------------------------
    ok("empty context has no roots", netcerts._ca_count(empty_context()) == 0)

    # --- certifi fills an empty context -------------------------------------
    c = empty_context()
    if netcerts._load_certifi(c):
        ok("certifi loaded roots", netcerts._ca_count(c) > 0)
    else:
        fails.append("certifi is not importable - it is in requirements.txt and "
                     "the build collects it, so this environment is missing it")

    with no_certifi():
        ok("certifi treated as absent when it cannot be imported",
           netcerts._load_certifi(empty_context()) is False)

    # --- the reported source is the one that actually supplied the roots ----
    # Two sources can yield the same certificate count, so the count alone
    # cannot tell CI which one carried the request.
    _saved_ctx, _saved_src = netcerts._ctx, netcerts._source
    _orig_default = ssl.create_default_context
    try:
        ssl.create_default_context = empty_context  # no roots from OpenSSL
        netcerts._ctx = None
        netcerts._build()
        check("source names certifi when OpenSSL has nothing",
              netcerts._source, "certifi")
    finally:
        ssl.create_default_context = _orig_default
        netcerts._ctx, netcerts._source = _saved_ctx, _saved_src

    # --- the keychain fallback, which needs nothing bundled -----------------
    if sys.platform == "darwin":
        c = empty_context()
        ok("keychain export loaded roots", netcerts._load_keychain(c))
        ok("keychain roots landed in the store", netcerts._ca_count(c) > 0)

        # The real point of the fallback: roots from the keychain when both
        # OpenSSL and certifi have none.
        _saved_ctx, _saved_src = netcerts._ctx, netcerts._source
        _orig_default = ssl.create_default_context
        try:
            ssl.create_default_context = empty_context
            with no_certifi():
                netcerts._ctx = None
                built = netcerts._build()
                ok("roots available with no certifi at all",
                   netcerts._ca_count(built) > 0)
                check("source names keychain when OpenSSL and certifi have none",
                      netcerts._source, "keychain")
        finally:
            ssl.create_default_context = _orig_default
            netcerts._ctx, netcerts._source = _saved_ctx, _saved_src
    else:
        ok("keychain paths are macOS-only",
           all(p.startswith("/System/") or p.startswith("/Library/")
               for p in netcerts._KEYCHAINS))

    # --- a verification failure widens the roots and retries once -----------
    # The case this covers is a Mac behind a TLS-inspecting proxy: the bundled
    # certifi roots reject that certificate correctly, and only the root IT put
    # in the system keychain can accept it. Stubbed so it runs anywhere.
    _real_keychain = netcerts._load_keychain
    _real_certifi = netcerts._load_certifi
    _real_urlopen = urllib.request.urlopen

    def _reset(widened=False):
        """Start over, with a shared context built from the real root sources.

        Built here rather than left for context() to build on first use: the
        loaders are stubbed below, and where OpenSSL has no roots of its own -
        a frozen app, or a python.org Python whose Install Certificates.command
        was never run - _build() went on to the stubs and took the throwaway
        root as its starting point, so widening had nothing left to add and
        the retry it gates never ran.
        """
        stubbed = netcerts._load_certifi, netcerts._load_keychain
        netcerts._load_certifi = _real_certifi
        netcerts._load_keychain = _real_keychain
        try:
            netcerts._ctx = netcerts._build()
        finally:
            netcerts._load_certifi, netcerts._load_keychain = stubbed
        netcerts._widened = widened

    try:
        extra = throwaway_root()
        netcerts._load_keychain = lambda ctx: (
            ctx.load_verify_locations(cadata=extra) or True)
        # Certifi is already in the shared context, so silence it here:
        # then the only thing that can add a root is the keychain, and the
        # assertions below are about that source specifically.
        netcerts._load_certifi = lambda ctx: False
        _reset()
        old_ctx = netcerts.context()
        base = netcerts._ca_count(old_ctx)
        ok("widening finds roots the bundle did not have",
           netcerts._widen() is True)
        ok("widening swaps in a fresh context without mutating the old one",
           netcerts.context() is not old_ctx and netcerts._ca_count(old_ctx) == base)
        ok("the widened roots are in the shared context",
           netcerts._ca_count(netcerts.context()) > base)
        ok("widening happens at most once", netcerts._widen() is False)

        # A verification failure is retried; anything else is not.
        calls = []

        def flaky(req, timeout=None, context=None):
            calls.append(1)
            if len(calls) == 1:
                raise urllib.error.URLError(
                    ssl.SSLCertVerificationError("certificate verify failed"))
            return "response"

        _reset()
        urllib.request.urlopen = flaky
        try:
            check("retried after widening", netcerts.urlopen("req"), "response")
        except Exception as e:
            fails.append(f"a verification failure was not retried: {e!r}")
        check("exactly one retry", len(calls), 2)

        # Non-verification SSLError (e.g. WRONG_VERSION_NUMBER, SSLEOFError)
        # must NOT widen or retry in either urlopen() or verified().
        calls.clear()

        def bad_tls(req, timeout=None, context=None):
            calls.append(1)
            raise urllib.error.URLError(ssl.SSLError("WRONG_VERSION_NUMBER"))

        _reset()
        urllib.request.urlopen = bad_tls
        try:
            netcerts.urlopen("req")
            fails.append("non-verification SSLError in urlopen should raise")
        except urllib.error.URLError:
            pass
        check("no retry or widening on non-verification SSLError (urlopen)",
              (len(calls), netcerts._widened), (1, False))

        calls.clear()

        def bad_tls_ws(ctx):
            calls.append(1)
            raise ssl.SSLError("WRONG_VERSION_NUMBER")

        _reset()
        try:
            netcerts.verified(bad_tls_ws)
            fails.append("non-verification SSLError in verified should raise")
        except ssl.SSLError:
            pass
        check("no retry or widening on non-verification SSLError (verified)",
              (len(calls), netcerts._widened), (1, False))

        # A non-TLS URLError is neither widened nor retried.
        calls.clear()

        def refused(req, timeout=None, context=None):
            calls.append(1)
            raise urllib.error.URLError(ConnectionRefusedError("nope"))

        _reset()
        urllib.request.urlopen = refused
        try:
            netcerts.urlopen("req")
            fails.append("a non-TLS failure should not be retried or swallowed")
        except urllib.error.URLError:
            pass
        check("no retry on a non-TLS failure", len(calls), 1)

        # Concurrent threads failing verification against the same un-widened
        # context: _widen builds the widened context once, and BOTH threads
        # retry with the new context and succeed.
        _reset()
        initial_ctx = netcerts.context()
        initial_count = netcerts._ca_count(initial_ctx)
        keychain_loads = []

        def load_once(ctx):
            keychain_loads.append(1)
            ctx.load_verify_locations(cadata=extra)
            return True

        netcerts._load_keychain = load_once
        netcerts._load_certifi = lambda ctx: False
        barrier = threading.Barrier(2)
        results = [None, None]
        errors = []

        def worker(idx):
            def open_with(c):
                if c is initial_ctx:
                    barrier.wait(timeout=5)
                    raise ssl.SSLCertVerificationError("certificate verify failed")
                return ("ok", c)

            try:
                results[idx] = netcerts.verified(open_with)
            except Exception as e:
                errors.append((idx, e))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        check("concurrent widen: no thread failed", errors, [])
        check("concurrent widen: both threads succeeded with the new context",
              [r[0] if r else None for r in results], ["ok", "ok"])
        ok("concurrent widen: both got the same widened context",
           results[0] is not None and results[1] is not None
           and results[0][1] is results[1][1]
           and results[0][1] is netcerts.context()
           and results[0][1] is not initial_ctx)
        check("concurrent widen: keychain loaded once", len(keychain_loads), 1)
        check("concurrent widen: initial context not mutated in place",
              netcerts._ca_count(initial_ctx), initial_count)
    finally:
        netcerts._load_keychain = _real_keychain
        netcerts._load_certifi = _real_certifi
        urllib.request.urlopen = _real_urlopen
        _reset()

    # --- an HTTP error is a verified connection, not a CA failure -----------
    # selfcheck used to treat any exception as failure, so GitHub answering
    # "403 rate limit exceeded" from a shared CI address failed the release -
    # even though receiving an HTTP status at all proves the certificate
    # verified.
    _real_urlopen2 = urllib.request.urlopen

    def _refusing(status):
        def f(req, timeout=None, context=None):
            raise urllib.error.HTTPError("https://x/", status, "nope", {}, None)
        return f

    try:
        urllib.request.urlopen = _refusing(403)
        lines = []
        try:
            check("an HTTP refusal still passes the check",
                  netcerts.selfcheck(out=lines.append), 0)
            ok("and it says the connection verified",
               any("verified" in ln for ln in lines))
        except Exception as e:
            fails.append(f"an HTTP refusal was not tolerated: {e!r}")

        def _tls_broken(req, timeout=None, context=None):
            raise urllib.error.URLError(
                ssl.SSLCertVerificationError("certificate verify failed"))

        _reset(widened=True)  # widened, so the retry cannot rescue it
        urllib.request.urlopen = _tls_broken
        check("a verification failure still fails the check",
              netcerts.selfcheck(out=lambda _: None), 1)
    finally:
        urllib.request.urlopen = _real_urlopen2
        _reset()

    # --- describe() reports enough to diagnose a repeat ---------------------
    info = netcerts.describe()
    for key in ("ca_certs", "source", "openssl_cafile", "certifi", "frozen"):
        ok(f"describe() reports {key}", key in info)

    # --- nothing bypasses netcerts (including ui/) --------------------------
    # The original bug was one bare urlopen in updater.py and another in
    # depcheck.py. Both are fine from source and both fail in the shipped app,
    # so review will not catch a third - this AST scan does, across top-level
    # modules and ui/.
    here = os.path.dirname(os.path.abspath(__file__))

    # Deliberate exemptions, each of which must stay plain HTTP to be one.
    ALLOWED = {
        "players.py": "plain HTTP to VLC's own interface on 127.0.0.1; there is "
                      "no TLS on that connection, so there is nothing to verify",
    }

    offenders = []
    scanned_ui = 0
    for rel, full in _iter_source_files(here):
        base = os.path.basename(rel)
        if base in ("netcerts.py", "test_netcerts.py") or base.startswith("test_"):
            continue
        if rel.startswith("ui/"):
            scanned_ui += 1
        with open(full, encoding="utf-8") as f:
            text = f.read()
        hits = _bare_urlopen_lines(text, rel)
        if not hits:
            continue
        if rel in ALLOWED:
            # The exemption holds only while the file really has no HTTPS in it.
            ok(f"{rel} is exempt but now contains an https:// URL - route it "
               "through netcerts or drop the exemption", "https://" not in text)
            continue
        offenders += [f"{rel}:{n}" for n in hits]
    ok("static guard scanned ui/ modules", scanned_ui >= 5)
    check("no bare urlopen outside netcerts", offenders, [])

    # Self-check the AST detector against aliased/imported urlopen forms.
    check("AST guard catches from-import urlopen",
          _bare_urlopen_lines("from urllib.request import urlopen as u\nu('x')\n", "t.py"),
          [2])
    check("AST guard catches aliased module urlopen",
          _bare_urlopen_lines("import urllib.request as ur\nur.urlopen('x')\n", "t.py"),
          [2])
    check("AST guard ignores netcerts.urlopen",
          _bare_urlopen_lines("import netcerts\nnetcerts.urlopen('x')\n", "t.py"),
          [])

    if fails:
        print("NETCERTS TEST FAILED")
        for f in fails:
            print("  -", f)
        raise SystemExit(1)
    print("NETCERTS TEST PASSED")


if __name__ == "__main__":
    main()
