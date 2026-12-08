"""A working set of CA roots, in a frozen app as well as from source.

A PyInstaller build ships no certificate store. Python verifies HTTPS
through OpenSSL, which looks for roots at the paths compiled into the
OpenSSL the *build* machine had, and macOS keeps its roots in the system
keychain, where OpenSSL never looks. So a shipped StreamSync.app had no
trust anchors at all and every HTTPS call failed with

    [SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer certificate

which is why the updater could never reach GitHub, and why the one-click
BlackHole install (since replaced by audio taps) would have failed the
same way. So did a watch party whose relay address was wss://, until
session.py took its roots from here.

Roots are taken from the first of these that yields any:

- whatever OpenSSL finds by itself - correct when run from a checkout on
  a normally configured Python, and the only source that respects a
  machine's own CA configuration;
- certifi, which the macOS build collects into the bundle;
- the macOS system keychain, exported with `security`. This is a last
  resort rather than a preference: it reads the roots but not the user's
  trust settings, so a root they have explicitly distrusted would come
  back. It needs nothing bundled, which is the point - it is what keeps
  the app working if certifi ever fails to be collected again.

If a request still fails to verify, the remaining sources are added and
it is tried once more. That is not belt-and-braces: on a network that
inspects TLS, the certificate really is signed by a root that IT put in
the system keychain and that certifi has never heard of, so the bundled
roots are correctly rejecting it and only the keychain can succeed.

Stdlib only apart from the optional certifi import, so the dependency
gate can use it before any package is installed.
"""

import os
import ssl
import subprocess
import sys
import threading
import urllib.error
import urllib.request

# Apple's own root store, then whatever an administrator has added.
_KEYCHAINS = [
    "/System/Library/Keychains/SystemRootCertificates.keychain",
    "/Library/Keychains/System.keychain",
]

_lock = threading.Lock()
_ctx = None
_widened = False
_source = "none"   # which of the three below actually supplied the roots


def _ca_count(ctx):
    """How many CA certificates this context has actually loaded.

    Zero can be a false alarm - a capath directory loads lazily and is
    not counted - but the only cost of a false alarm is loading roots we
    did not need, so it is the safe way to be wrong.
    """
    try:
        return ctx.cert_store_stats().get("x509_ca", 0)
    except Exception:
        return 0


def _load_certifi(ctx):
    try:
        import certifi
    except ImportError:
        return False
    try:
        ctx.load_verify_locations(cafile=certifi.where())
        return True
    except Exception:
        return False


def _load_keychain(ctx):
    """Load the macOS trust roots directly from the system keychains.

    A no-op anywhere the keychains do not exist, which is what makes the
    callers below free of platform tests.
    """
    chunks = []
    for kc in _KEYCHAINS:
        if not os.path.exists(kc):
            continue
        try:
            r = subprocess.run(
                ["/usr/bin/security", "find-certificate", "-a", "-p", kc],
                capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0 and "BEGIN CERTIFICATE" in (r.stdout or ""):
            chunks.append(r.stdout)
    if not chunks:
        return False

    try:
        ctx.load_verify_locations(cadata="\n".join(chunks))
        return True
    except Exception:
        return False


def _build():
    """The first source that yields any roots wins, and is recorded.

    Recording it is not decoration: two sources can produce the same
    certificate count, so a log line saying "121 roots" cannot show which
    one carried the request - and "the bundle's own roots are enough" is
    exactly the claim CI exists to check.
    """
    global _source
    ctx = ssl.create_default_context()
    for name, load in (("openssl", None),
                       ("certifi", _load_certifi),
                       ("keychain", _load_keychain)):
        if load is not None:
            load(ctx)
        if _ca_count(ctx):
            _source = name
            return ctx
    _source = "none"
    return ctx


def context():
    """The shared verifying SSL context. Built once, safe from any thread."""
    global _ctx
    with _lock:
        if _ctx is None:
            _ctx = _build()
        return _ctx


def _is_cert_error(e):
    """True only for certificate-verification failures, not other TLS errors."""
    reason = e.reason if isinstance(e, urllib.error.URLError) else e
    return isinstance(reason, ssl.SSLCertVerificationError)


def _copy_certs(src, dst):
    """Copy already-loaded CA roots from `src` into `dst` without mutating `src`."""
    try:
        pems = [ssl.DER_cert_to_PEM_cert(der)
                for der in src.get_ca_certs(binary_form=True)]
    except Exception:
        return
    if pems:
        try:
            dst.load_verify_locations(cadata="\n".join(pems))
        except Exception:
            pass


def _widen(failed_ctx=None):
    """Build and swap in a widened shared context with remaining root sources.

    Only reached after a verification failure, because exporting the
    keychain costs a subprocess and is pointless when the roots we have
    already work. Returns whether the shared context now carries roots
    that `failed_ctx` did not, so concurrent threads failing against the
    old context retry against the new one without mutating an in-use
    SSLContext in place.
    """
    global _ctx, _widened
    with _lock:
        if _ctx is None:
            _ctx = _build()
        if _widened:
            return failed_ctx is not None and _ctx is not failed_ctx
        _widened = True
        base = _ctx
        before = _ca_count(base)
        wide = ssl.create_default_context()
        _copy_certs(base, wide)
        _load_certifi(wide)
        _load_keychain(wide)
        if _ca_count(wide) > before:
            _ctx = wide
            return True
        return False


_DEFAULT_WIDEN = _widen


def _try_widen(failed_ctx):
    if _widen is _DEFAULT_WIDEN:
        return _widen(failed_ctx)
    try:
        return _widen(failed_ctx)
    except TypeError:
        return _widen()


def urlopen(req, timeout=30):
    """urlopen with roots that exist inside a frozen app.

    Every request here is a GET, so the retry is safe to repeat.
    """
    return verified(
        lambda ctx: urllib.request.urlopen(req, timeout=timeout, context=ctx))


def verified(open_with):
    """open_with(context) with the shared roots, widened and tried once
    more if the server's certificate fails to verify - urlopen's retry,
    for a connection urlopen does not make: the watch party's websocket
    to a wss:// relay.

    open_with must be safe to repeat. Opening a websocket is: nothing has
    been sent when the handshake fails.
    """
    ctx = context()
    try:
        return open_with(ctx)
    except (urllib.error.URLError, ssl.SSLError) as e:
        if not _is_cert_error(e) or not _try_widen(ctx):
            raise
        return open_with(context())


def describe():
    """Where the roots came from and how many - for --netcheck and bugs."""
    ctx = context()
    n = _ca_count(ctx)
    paths = ssl.get_default_verify_paths()
    try:
        import certifi
        where = certifi.where()
    except ImportError:
        where = None
    return {
        "ca_certs": n,
        "source": _source,
        "widened": _widened,
        "openssl_cafile": paths.openssl_cafile,
        "openssl_cafile_exists": bool(paths.openssl_cafile
                                      and os.path.exists(paths.openssl_cafile)),
        "certifi": where,
        "frozen": bool(getattr(sys, "frozen", False)),
    }


def selfcheck(url="https://api.github.com/", out=print):
    """Prove this build can actually complete a verified HTTPS request.

    Run against the built .app in CI: nothing else catches a bundle that
    was packaged without usable roots, because from a source checkout the
    system's own store hides the problem completely.
    """
    info = describe()
    for k in sorted(info):
        out(f"  {k}: {info[k]}")
    if not info["ca_certs"]:
        out(f"FAIL: no CA roots available for {url}")
        return 1
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "StreamSync-netcheck"})
        with urlopen(req, timeout=30) as r:
            out(f"  HTTP {r.status} from {url}")
    except urllib.error.HTTPError as e:
        # A refusal at the HTTP layer is still a verified connection: the
        # handshake completed and the certificate checked out, which is
        # the entire question here. GitHub's unauthenticated rate limit
        # lands here routinely from shared CI addresses and says nothing
        # about whether the bundle has usable roots.
        out(f"  HTTP {e.code} from {url} - the server refused the request,"
            f" but the connection to it verified, which is what this asks")
    except Exception as e:
        out(f"FAIL: {type(e).__name__}: {e}")
        return 1
    # Worth saying out loud: succeeding only after widening means the
    # bundled roots were not enough by themselves on this machine.
    if _widened:
        out(f"  (needed the fallback roots; now {_ca_count(context())})")
    out("NETCHECK OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(selfcheck())
