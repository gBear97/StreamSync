"""Checks the update logic that can be exercised without a Mac.

Covers version comparison (including prereleases and build metadata),
picking each platform's build, rollback/downgrade refusal, the checksum
lookup (including GNU sha256sum binary-mode `*filename`), the release
signature (against RFC 8032's own test vectors and every malformed key,
message, R and length it must refuse, then a whole download served from
memory and refused every way it should be), macOS codesign requirement
pinning, staging cleanup, and where a Windows install may update itself
from. Last, the sweep each launch makes of old downloads and swap scripts.

    python3 test_updater.py
"""

import atexit
import hashlib
import http.client
import os
import plistlib
import shutil
import subprocess as _sp
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import sigcheck
import updater


def _compress(point):
    zi = sigcheck._inv(point[2])
    x, y = point[0] * zi % sigcheck.P, point[1] * zi % sigcheck.P
    return (y | (x & 1) << 255).to_bytes(32, "little")


def _keypair(seed):
    """RFC 8032 signing, for these tests only - the app never signs."""
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little") & ((1 << 254) - 8) | (1 << 254)
    pub = _compress(sigcheck._mul(a, sigcheck.G))

    def sign(msg, as_key=None, big_r=None):
        """`as_key` hashes other bytes in the public key's place, and
        `big_r` puts in a given R with no nonce behind it (r = 0): both
        only to make signatures the verifier has to turn away."""
        key = pub if as_key is None else as_key
        if big_r is None:
            r = int.from_bytes(hashlib.sha512(h[32:] + msg).digest(),
                               "little") % sigcheck.L
            big_r = _compress(sigcheck._mul(r, sigcheck.G))
        else:
            r = 0
        k = int.from_bytes(hashlib.sha512(big_r + key + msg).digest(),
                           "little") % sigcheck.L
        return big_r + ((r + k * a) % sigcheck.L).to_bytes(32, "little")
    return pub, sign


class _Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class _Response:
    def __init__(self, data, url=None, fail_after=None):
        self.data, self.at = data, 0
        self._url = url
        self._fail_after = fail_after

    def geturl(self):
        return self._url

    def read(self, n=-1):
        if self._fail_after is not None and self.at >= self._fail_after:
            raise http.client.IncompleteRead(self.data[:self.at], len(self.data) - self.at)
        chunk = self.data[self.at:] if n < 0 else self.data[self.at:self.at + n]
        self.at += len(chunk)
        return chunk

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def main():
    fails = []

    def check(label, got, want):
        if got != want:
            fails.append(f"{label}: got {got!r}, wanted {want!r}")

    # --- version parsing and ordering ---------------------------------------
    check("plain", updater.parse_version("1.2.3"), (1, 2, 3, 1, ()))
    check("v prefix", updater.parse_version("v1.2.3"), (1, 2, 3, 1, ()))
    check("short", updater.parse_version("2.1"), (2, 1, 0, 1, ()))
    check("empty", updater.parse_version(""), (0, 0, 0, 1, ()))
    check("build metadata ignored",
          updater.parse_version("v2.0.11+20261207"),
          updater.parse_version("2.0.11"))

    check("newer patch", updater.is_newer("1.0.1", "1.0.0"), True)
    check("newer minor", updater.is_newer("1.1.0", "1.0.9"), True)
    check("newer major", updater.is_newer("2.0.0", "1.9.9"), True)
    check("same", updater.is_newer("1.0.0", "1.0.0"), False)
    check("older", updater.is_newer("0.9.9", "1.0.0"), False)
    check("v-prefixed tag vs bare", updater.is_newer("v1.0.1", "1.0.0"), True)
    # 10 must sort above 9, which a string compare would get wrong.
    check("double digit", updater.is_newer("1.10.0", "1.9.0"), True)

    # Prereleases sort *before* their corresponding final release.
    check("rc1 is older than final", updater.is_newer("v2.0.11-rc1", "2.0.11"), False)
    check("final is newer than rc1", updater.is_newer("2.0.11", "v2.0.11-rc1"), True)
    check("beta2 is older than final", updater.is_newer("v1.0.0-beta2", "1.0.0"), False)
    check("final is newer than beta2", updater.is_newer("1.0.0", "v1.0.0-beta2"), True)
    check("beta10 is newer than beta2", updater.is_newer("1.0.0-beta10", "1.0.0-beta2"), True)
    check("rc1 is newer than beta2", updater.is_newer("1.0.0-rc1", "1.0.0-beta2"), True)
    check("beta1 is newer than alpha9", updater.is_newer("1.0.0-beta1", "1.0.0-alpha9"), True)
    check("build metadata is not newer", updater.is_newer("2.0.11+20261207", "2.0.11"), False)
    check("numeric vs alpha prerelease compares cleanly",
          updater.is_newer("1.0.0-alpha", "1.0.0-1"), True)

    # --- asset version extraction -------------------------------------------
    check("asset_version mac arm64",
          updater.asset_version("StreamSync-1.1.0-arm64-abc1234.dmg"), "1.1.0")
    check("asset_version mac x86_64",
          updater.asset_version("StreamSync-2.0.11-x86_64-abc1234.dmg"), "2.0.11")
    check("asset_version windows",
          updater.asset_version("StreamSync-2.0.0-windows-x64-abc1234-setup.exe"),
          "2.0.0")
    check("asset_version prerelease",
          updater.asset_version("StreamSync-2.0.12-rc1-arm64-abc1234.dmg"),
          "2.0.12-rc1")
    check("asset_version prerelease windows",
          updater.asset_version("StreamSync-2.0.12-beta.2-windows-x64-abc1234-setup.exe"),
          "2.0.12-beta.2")
    check("asset_version non-release file", updater.asset_version("notes.txt"), None)
    check("asset_version rejects path traversal",
          updater.asset_version("../StreamSync-9.9.9-arm64-abc.dmg"), None)

    # --- asset selection -----------------------------------------------------
    ASSETS = [
        {"name": "StreamSync-1.1.0-arm64-abc1234.dmg"},
        {"name": "StreamSync-1.1.0-x86_64-abc1234.dmg"},
        {"name": "SHA256SUMS"},
    ]
    check("arm64", updater.pick_asset(ASSETS, "arm64", "mac")["name"],
          "StreamSync-1.1.0-arm64-abc1234.dmg")
    check("x86_64", updater.pick_asset(ASSETS, "x86_64", "mac")["name"],
          "StreamSync-1.1.0-x86_64-abc1234.dmg")

    try:
        updater.pick_asset([{"name": "notes.txt"}], "arm64", "mac")
        fails.append("missing asset: should have raised UpdateError")
    except updater.UpdateError:
        pass

    # x86_64 must not be matched by an arm64 lookup, and vice versa.
    try:
        updater.pick_asset([{"name": "StreamSync-1.1.0-x86_64-abc.dmg"}], "arm64",
                           "mac")
        fails.append("wrong arch: should have raised rather than cross-match")
    except updater.UpdateError:
        pass

    # Windows takes the installer, and each platform refuses the other's build
    WIN = {"name": "StreamSync-9.9.9-windows-x64-abc1234-setup.exe"}
    RELEASE = ASSETS + [WIN, {"name": "StreamSync-9.9.9-windows-x64-abc1234.zip"}]
    check("windows installer", updater.pick_asset(RELEASE, plat="windows"), WIN)
    for arch in ("arm64", "x86_64"):
        try:
            updater.pick_asset([WIN], arch, "mac")
            fails.append(f"a {arch} Mac picked the Windows installer")
        except updater.UpdateError:
            pass
    try:
        updater.pick_asset(ASSETS, plat="windows")
        fails.append("Windows picked a disk image")
    except updater.UpdateError:
        pass
    check("platform here", updater.current_platform(),
          "windows" if updater.sys.platform == "win32" else "mac")

    # --- checksum lookup -----------------------------------------------------
    SUMS = (
        "aaaa1111  StreamSync-1.1.0-arm64-abc1234.dmg\n"
        "bbbb2222  StreamSync-1.1.0-x86_64-abc1234.dmg\n"
    )
    check("sha arm64", updater.expected_sha256(SUMS, "StreamSync-1.1.0-arm64-abc1234.dmg"),
          "aaaa1111")
    check("sha x86_64", updater.expected_sha256(SUMS, "StreamSync-1.1.0-x86_64-abc1234.dmg"),
          "bbbb2222")
    check("sha absent", updater.expected_sha256(SUMS, "StreamSync-9.9.9-arm64-zzz.dmg"), None)
    # sha256sum writes "*name" for binary mode, and paths may be prefixed.
    check("sha with dir", updater.expected_sha256(
        "cccc3333  dist/StreamSync-1.1.0-arm64-abc1234.dmg\n",
        "StreamSync-1.1.0-arm64-abc1234.dmg"), "cccc3333")
    check("sha binary mode *name", updater.expected_sha256(
        "cccc3333 *StreamSync-1.1.0-arm64-abc1234.dmg\n",
        "StreamSync-1.1.0-arm64-abc1234.dmg"), "cccc3333")
    check("sha binary mode *dir/name", updater.expected_sha256(
        "dddd4444 *dist/StreamSync-1.1.0-arm64-abc1234.dmg\n",
        "StreamSync-1.1.0-arm64-abc1234.dmg"), "dddd4444")

    # --- running from source or App Translocation must never self-replace ----
    check("source checkout is not a bundle", updater.installed_app_path(), None)
    if os.sep != "/":
        # A bundle's path is a Mac's. Windows turns it into D:\Applications\...
        # before it is looked at, so nothing in it is found - and the
        # translocated one would come out None for that reason, not its own.
        print("  .app bundle path checks SKIPPED: a Mac's paths")
    else:
        _real_exe = updater.sys.executable
        try:
            updater.sys.executable = "/Applications/StreamSync.app/Contents/MacOS/StreamSync"
            check("installed .app bundle path",
                  updater.installed_app_path(), "/Applications/StreamSync.app")
            updater.sys.executable = (
                "/private/var/folders/aa/bb/T/AppTranslocation/1234-5678/d/"
                "StreamSync.app/Contents/MacOS/StreamSync"
            )
            check("AppTranslocation bundle returns None",
                  updater.installed_app_path(), None)
        finally:
            updater.sys.executable = _real_exe

    # --- signature verification ---------------------------------------------
    # codesign is macOS-only, so stub it out and check the exact /usr/bin/codesign
    # invocation including the -R designated requirement pinning Apple's trust
    # anchor, Developer ID OIDs, and our Team ID.
    _real_run = _sp.run

    def _fake_codesign(verify_rc=0, team="52T7L6ZVY8", verify_err="", dv_rc=0,
                       seen=None):
        def run(cmd, *a, **kw):
            if os.path.basename(cmd[0]) != "codesign":
                return _real_run(cmd, *a, **kw)
            if seen is not None:
                seen.append(cmd)
            if "--verify" in cmd:
                return _Result(verify_rc, "", verify_err)
            # the -dv identity probe; codesign reports on stderr
            body = "Identifier=StreamSync\n"
            if team is not None:
                body += f"TeamIdentifier={team}\n"
            else:
                body += "TeamIdentifier=not set\n"
            return _Result(dv_rc, "", body)
        return run

    def _expect_refusal(label, **kw):
        _sp.run = _fake_codesign(**kw)
        try:
            updater.verify_signature("/tmp/whatever.app")
            fails.append(f"{label}: should have raised UpdateError")
        except updater.UpdateError:
            pass
        finally:
            _sp.run = _real_run

    seen_cmds = []
    _sp.run = _fake_codesign(seen=seen_cmds)
    try:
        check("intact signature from our team is accepted",
              updater.verify_signature("/tmp/whatever.app"), True)
    finally:
        _sp.run = _real_run

    check("verify_signature runs a single codesign invocation on success",
          len(seen_cmds), 1)
    check("verify_signature uses /usr/bin/codesign explicitly",
          seen_cmds[0][0], "/usr/bin/codesign")
    req_args = [a for a in seen_cmds[0] if a.startswith("-R=")]
    check("verify_signature passes -R requirement", len(req_args), 1)
    if req_args:
        req_text = req_args[0]
        for snippet in (
            "anchor apple generic",
            "certificate 1[field.1.2.840.113635.100.6.2.6]",
            "certificate leaf[field.1.2.840.113635.100.6.1.13]",
            f'certificate leaf[subject.OU] = "{updater.TEAM_ID}"',
        ):
            check(f"codesign -R pins {snippet}", snippet in req_text, True)

    # A broken or tampered signature.
    _expect_refusal("broken signature", verify_rc=1,
                    verify_err="a sealed resource is missing or invalid")
    # Signed by another team (fails -R requirement).
    _expect_refusal("signed by another team", verify_rc=1, team="ABCDE12345",
                    verify_err="test-requirement: code failed to satisfy specified code requirement(s)")
    # Ad-hoc signed with spoofed TeamIdentifier=52T7L6ZVY8: -R refuses it!
    _expect_refusal("ad-hoc / spoofed team", verify_rc=1, team="52T7L6ZVY8",
                    verify_err="test-requirement: code failed to satisfy specified code requirement(s)")
    # Ad-hoc / unsigned.
    _expect_refusal("ad-hoc / unsigned", verify_rc=1, team=None,
                    verify_err="code object is not signed at all")

    seen_dv = []
    _sp.run = _fake_codesign(team="ABCDE12345", seen=seen_dv)
    try:
        check("signing_team reads the team out", updater.signing_team("/tmp/x.app"),
              "ABCDE12345")
        check("signing_team uses /usr/bin/codesign", seen_dv[0][0], "/usr/bin/codesign")
    finally:
        _sp.run = _real_run

    _sp.run = _fake_codesign(team="ABCDE12345", dv_rc=1)
    try:
        check("signing_team ignores stderr on non-zero returncode",
              updater.signing_team("/tmp/x.app"), None)
    finally:
        _sp.run = _real_run

    # --- the release signature (sigcheck) -----------------------------------
    # RFC 8032 section 7.1, tests 1-3: public key, message, signature
    RFC = [
        ("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
         "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
         "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
        ("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
         "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
         "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
        ("fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
         "af82",
         "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
         "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
    ]
    for i, (pk, msg, sig) in enumerate(RFC, 1):
        pk, msg, sig = bytes.fromhex(pk), bytes.fromhex(msg), bytes.fromhex(sig)
        check(f"RFC 8032 test {i}", sigcheck.verify(pk, msg, sig), True)
        check(f"RFC test {i}, message changed",
              sigcheck.verify(pk, msg + b"x", sig), False)
        bad = bytearray(sig)
        bad[40] ^= 1
        check(f"RFC test {i}, signature changed",
              sigcheck.verify(pk, msg, bytes(bad)), False)
    pk1, sig1 = bytes.fromhex(RFC[0][0]), bytes.fromhex(RFC[0][2])
    check("another key's signature", sigcheck.verify(
        bytes.fromhex(RFC[1][0]), b"", sig1), False)
    for label, args in (("short key", (pk1[:31], b"", sig1)),
                        ("short signature", (pk1, b"", sig1[:63])),
                        ("not bytes key", ("key", b"", sig1)),
                        ("s = L", (pk1, b"", sig1[:32]
                                   + sigcheck.L.to_bytes(32, "little"))),
                        ("s all ones", (pk1, b"", sig1[:32] + b"\xff" * 32))):
        check(label, sigcheck.verify(*args), False)

    # Malleability (RFC 8032 5.1.7)
    for i, (pk, msg, sig) in enumerate(RFC, 1):
        pk, msg, sig = bytes.fromhex(pk), bytes.fromhex(msg), bytes.fromhex(sig)
        s_plus_l = int.from_bytes(sig[32:], "little") + sigcheck.L
        check(f"RFC test {i}, s + L still fits in 32 bytes",
              s_plus_l < 2 ** 256, True)
        malleated = sig[:32] + s_plus_l.to_bytes(32, "little")
        h = int.from_bytes(hashlib.sha512(sig[:32] + pk + msg).digest(),
                           "little") % sigcheck.L
        check(f"RFC test {i}, s + L passes the group equation",
              sigcheck._equal(sigcheck._mul(s_plus_l, sigcheck.G),
                              sigcheck._add(sigcheck._decompress(sig[:32]),
                                            sigcheck._mul(h, sigcheck._decompress(pk)))),
              True)
        check(f"RFC test {i}, s + L rejected", sigcheck.verify(pk, msg, malleated),
              False)

    # the app's own release key must at least be a point on the curve
    check("release key length", len(updater.RELEASE_KEY), 32)
    check("release key is a curve point",
          sigcheck._decompress(updater.RELEASE_KEY) is not None, True)

    # the signer reproduces RFC test 2 exactly, so its signatures are real ones
    _pub2, _sign2 = _keypair(bytes.fromhex(
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb"))
    check("test signer matches RFC", (_pub2.hex(), _sign2(b"\x72").hex()),
          (RFC[1][0], RFC[1][2]))

    # --- how a key or an R is decoded (RFC 8032 5.1.3) ----------------------
    IDENTITY = (0, 1, 1, 0)

    def _encode(y, sign=0):
        return (y | sign << 255).to_bytes(32, "little")

    def _on_curve(point):
        zi = sigcheck._inv(point[2])
        x, y = point[0] * zi % sigcheck.P, point[1] * zi % sigcheck.P
        return (y * y - x * x - 1 - sigcheck.D * x * x * y * y) % sigcheck.P == 0

    def _verify(*args):
        """sigcheck.verify, with anything it raises reported, not raised: it
        promises never to raise on bad input."""
        try:
            return sigcheck.verify(*args)
        except Exception as e:
            return f"raised {type(e).__name__}"

    def _needs_sqrt_m1(enc):
        y = int.from_bytes(enc, "little") & ((1 << 255) - 1)
        x2 = (y * y - 1) * sigcheck._inv(sigcheck.D * y * y + 1) % sigcheck.P
        x = pow(x2, (sigcheck.P + 3) // 8, sigcheck.P)
        return (x * x - x2) % sigcheck.P != 0

    for i, (pk, _, sig) in enumerate(RFC, 1):
        for what, enc in (("key", pk), ("R", sig[:64])):
            point = sigcheck._decompress(bytes.fromhex(enc))
            check(f"RFC test {i} {what} decodes onto the curve",
                  point is not None and _on_curve(point)
                  and _compress(point).hex(), enc)
    check("RFC keys that need sqrt(-1)",
          [i for i, (pk, _, _) in enumerate(RFC, 1)
           if _needs_sqrt_m1(bytes.fromhex(pk))], [1, 3])

    SMALL_ORDER = {
        "0100000000000000000000000000000000000000000000000000000000000000": 1,
        "ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f": 2,
        "0000000000000000000000000000000000000000000000000000000000000000": 4,
        "0000000000000000000000000000000000000000000000000000000000000080": 4,
        "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a": 8,
        "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac03fa": 8,
        "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05": 8,
        "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc85": 8,
    }
    orders = []
    for enc, order in SMALL_ORDER.items():
        t = sigcheck._decompress(bytes.fromhex(enc))
        ok = t is not None and _on_curve(t) and _compress(t).hex() == enc
        check(f"order-{order} point {enc[:4]}..{enc[-2:]} decodes", ok, True)
        orders.append(ok and next((k for k in (1, 2, 4, 8) if sigcheck._equal(
            sigcheck._mul(k, t), IDENTITY)), None))
    check("small-order points' orders", orders, list(SMALL_ORDER.values()))
    check("(+-sqrt(-1), 0) needs sqrt(-1)", _needs_sqrt_m1(bytes(32)), True)

    release_a = sigcheck._decompress(updater.RELEASE_KEY)
    check("release key has order L", release_a is not None
          and (sigcheck._equal(sigcheck._mul(sigcheck.L, release_a), IDENTITY),
               sigcheck._equal(release_a, IDENTITY)), (True, False))

    b_one = _compress(sigcheck.G) + (1).to_bytes(32, "little")
    for enc in ("01" + "00" * 30 + "80", "ec" + "ff" * 31):
        check(f"x = 0 with the sign bit set ({enc[:4]}..{enc[-2:]})",
              sigcheck._decompress(bytes.fromhex(enc)), None)
    check("identity key as -0, forgery refused",
          _verify(_encode(1, 1), b"any", b_one), False)

    non_canonical = [(y - sigcheck.P, sign) for y in range(sigcheck.P, 2 ** 255)
                     for sign in (0, 1)]
    check("non-canonical encodings that name a point once reduced",
          sum(sigcheck._decompress(_encode(k, sign)) is not None
              for k, sign in non_canonical), 23)
    check("non-canonical encodings decoded (as (y - P, sign))",
          [(k, sign) for k, sign in non_canonical
           if sigcheck._decompress(_encode(sigcheck.P + k, sign)) is not None],
          [])
    check("identity key as y = P + 1, forgery refused",
          _verify(_encode(sigcheck.P + 1), b"any", b_one), False)

    x2 = 3 * sigcheck._inv(4 * sigcheck.D + 1) % sigcheck.P
    check("y = 2 has no x", pow(x2, (sigcheck.P - 1) // 2, sigcheck.P),
          sigcheck.P - 1)
    for sign in (0, 1):
        check(f"off-curve y = 2, sign {sign}",
              sigcheck._decompress(_encode(2, sign)), None)
    check("off-curve key", _verify(_encode(2), b"", sig1), False)
    check("off-curve R", _verify(pk1, b"", _encode(2) + sig1[32:]), False)

    a2 = sigcheck._decompress(_pub2)
    for enc, order in SMALL_ORDER.items():
        if order == 1:
            continue
        sig = _sign2(b"\x72", big_r=bytes.fromhex(enc))
        s = int.from_bytes(sig[32:], "little")
        k = int.from_bytes(hashlib.sha512(sig[:32] + _pub2 + b"\x72").digest(),
                           "little") % sigcheck.L
        t = sigcheck._decompress(sig[:32])
        if t is not None:
            check(f"order-{order} R {enc[:4]}..{enc[-2:]} passes the cofactored"
                  " check", sigcheck._equal(
                      sigcheck._mul(8, sigcheck._mul(s, sigcheck.G)),
                      sigcheck._mul(8, sigcheck._add(t, sigcheck._mul(k, a2)))),
                  True)
        check(f"order-{order} R {enc[:4]}..{enc[-2:]} refused",
              _verify(_pub2, b"\x72", sig), False)

    pk2, sig2 = bytes.fromhex(RFC[1][0]), bytes.fromhex(RFC[1][2])
    check("RFC test 2's signature ends in a zero byte", sig2[63], 0)
    check("signature one byte short", _verify(pk2, b"\x72", sig2[:63]), False)
    check("signature one byte long", _verify(pk1, b"", sig1 + b"\x00"), False)
    pub74, sign74 = _keypair((74).to_bytes(32, "little"))
    check("seed 74's key ends in a zero byte", pub74[31], 0)
    for label, key in (("key one byte short", pub74[:31]),
                       ("key one byte long", pub74 + b"\x00")):
        check(label, _verify(key, b"m", sign74(b"m", as_key=key)), False)

    # Non-bytes inputs (including message) must return False and never raise.
    check("key as a list", _verify(list(pk1), b"", sig1), False)
    check("signature as a list", _verify(pk1, b"", list(sig1)), False)
    check("signature as text", _verify(pk1, b"", "x" * 64), False)
    check("message as text", _verify(pk1, "hello", sig1), False)
    check("message as None", _verify(pk1, None, sig1), False)
    check("message as huge int", _verify(pk1, 10 ** 12, sig1), False)
    check("message as list", _verify(pk1, [1, 2, 3], sig1), False)
    check("bytearray key, message and signature",
          _verify(bytearray(pk1), bytearray(b""), bytearray(sig1)), True)

    # --- a whole verified download, served from memory ----------------------
    PUB, SIGN = _keypair(b"\x01" * 32)
    BUILD = b"pretend installer bytes " * 4096
    NAME = WIN["name"]

    def _release(sums, sig, build=BUILD, name=NAME, tag="v9.9.9",
                 build_url="https://x/build", size=None):
        served = {"https://x/sums": sums, build_url: build}
        if sig is not None:
            served["https://x/sig"] = sig
        assets = [{"name": name, "size": len(build) if size is None else size,
                   "browser_download_url": build_url},
                  {"name": updater.SUMS_ASSET,
                   "browser_download_url": "https://x/sums"}]
        if sig is not None:
            assets.append({"name": updater.SIG_ASSET,
                           "browser_download_url": "https://x/sig"})
        rel = {"assets": assets}
        if tag is not None:
            rel["tag_name"] = tag
        return rel, served

    def _download(release, served, response_factory=None, **kw):
        """download_verified against `served`, with PUB as the release key."""
        real = (updater._get, updater.netcerts.urlopen, updater.RELEASE_KEY)
        updater._get = lambda url, timeout=30: served[url]
        factory = response_factory or (lambda req: _Response(
            served[req.full_url], url=req.full_url))
        updater.netcerts.urlopen = lambda req, timeout=60: factory(req)
        updater.RELEASE_KEY = PUB
        try:
            with tempfile.TemporaryDirectory() as tmp:
                try:
                    path = updater.download_verified(
                        release["assets"][0], release, tmp, **kw)
                    return open(path, "rb").read()
                except BaseException:
                    # Any error must leave no partial file behind in dest_dir.
                    leftover = os.listdir(tmp)
                    if leftover:
                        fails.append(f"download_verified left partial file(s): {leftover}")
                    raise
        finally:
            updater._get, updater.netcerts.urlopen, updater.RELEASE_KEY = real

    def _expect_refused(label, release, served, says, **kw):
        try:
            _download(release, served, **kw)
            fails.append(f"{label}: should have been refused")
        except updater.UpdateError as e:
            if says not in str(e):
                fails.append(f"{label}: refused for the wrong reason: {e}")

    SUMS_OK = (f"{hashlib.sha256(BUILD).hexdigest()}  {NAME}\n"
               "aaaa1111  StreamSync-9.9.9-arm64-abc1234.dmg\n").encode()
    rel, served = _release(SUMS_OK, SIGN(SUMS_OK))
    check("signed, matching download installs", _download(rel, served) == BUILD,
          True)

    # the checksums edited after signing: nothing in them can be trusted
    forged = SUMS_OK.replace(SUMS_OK[:4], b"0000")
    _expect_refused("sums altered after signing", *_release(forged, SIGN(SUMS_OK)),
                    "not signed by StreamSync's release key")
    # signed by somebody else's key
    _, other_sign = _keypair(b"\x02" * 32)
    _expect_refused("signed with another key",
                    *_release(SUMS_OK, other_sign(SUMS_OK)),
                    "not signed by StreamSync's release key")
    # a release with no signature at all, as every release before this had
    _expect_refused("unsigned release", *_release(SUMS_OK, None),
                    "no signed SHA256SUMS")
    # the signature is fine but the build is not the one it vouches for
    _expect_refused("swapped build", *_release(SUMS_OK, SIGN(SUMS_OK),
                                               build=BUILD + b"!"),
                    "Checksum mismatch")
    # signed sums that simply leave the build out
    partial = b"aaaa1111  StreamSync-9.9.9-arm64-abc1234.dmg\n"
    _expect_refused("build missing from sums", *_release(partial, SIGN(partial)),
                    "no SHA256SUMS entry")

    # Rollback / downgrade binding (S2): even legitimately signed older
    # artifacts must be refused when tag_name mismatches or version <= current.
    OLD_NAME = "StreamSync-2.0.5-windows-x64-abc1234-setup.exe"
    OLD_SUMS = f"{hashlib.sha256(BUILD).hexdigest()}  {OLD_NAME}\n".encode()
    _expect_refused("rollback: fake v9.9.9 tag serving signed v2.0.5",
                    *_release(OLD_SUMS, SIGN(OLD_SUMS), name=OLD_NAME, tag="v9.9.9"),
                    "tagged v9.9.9")
    _expect_refused("rollback: signed v2.0.5 with matching tag refused as downgrade",
                    *_release(OLD_SUMS, SIGN(OLD_SUMS), name=OLD_NAME, tag="v2.0.5"),
                    "Refusing to downgrade", current="2.0.11")
    _expect_refused("rollback: signed v2.0.5 without tag refused as downgrade",
                    *_release(OLD_SUMS, SIGN(OLD_SUMS), name=OLD_NAME, tag=None),
                    "Refusing to downgrade", current="2.0.11")
    SAME_NAME = "StreamSync-2.0.11-windows-x64-abc1234-setup.exe"
    SAME_SUMS = f"{hashlib.sha256(BUILD).hexdigest()}  {SAME_NAME}\n".encode()
    _expect_refused("rollback: same version refused",
                    *_release(SAME_SUMS, SIGN(SAME_SUMS), name=SAME_NAME, tag="v2.0.11"),
                    "Refusing to downgrade", current="2.0.11")
    RC_NAME = "StreamSync-2.0.11-rc1-windows-x64-abc1234-setup.exe"
    RC_SUMS = f"{hashlib.sha256(BUILD).hexdigest()}  {RC_NAME}\n".encode()
    _expect_refused("rollback: prerelease of current version refused",
                    *_release(RC_SUMS, SIGN(RC_SUMS), name=RC_NAME, tag="v2.0.11-rc1"),
                    "Refusing to downgrade", current="2.0.11")
    _expect_refused("asset with no version refused",
                    *_release(SUMS_OK, SIGN(SUMS_OK), name="StreamSync-setup.exe", tag="v9.9.9"),
                    "Could not read a version")

    # Download robustness: HTTPS enforcement, redirect downgrade refusal,
    # IncompleteRead cleanup, and size caps.
    _expect_refused("non-HTTPS download URL refused",
                    *_release(SUMS_OK, SIGN(SUMS_OK), build_url="http://x/build"),
                    "non-HTTPS")
    _expect_refused("redirect to HTTP refused via final URL check",
                    *_release(SUMS_OK, SIGN(SUMS_OK)), "non-HTTPS",
                    response_factory=lambda req: _Response(
                        BUILD, url="http://downgraded/build"))
    _expect_refused("IncompleteRead wrapped as UpdateError and cleans up",
                    *_release(SUMS_OK, SIGN(SUMS_OK)), "Could not reach GitHub",
                    response_factory=lambda req: _Response(
                        BUILD, url=req.full_url, fail_after=1024))
    _expect_refused("download exceeding byte cap refused and cleans up",
                    *_release(SUMS_OK, SIGN(SUMS_OK), size=0),
                    "exceeded the", max_bytes=1024)

    # _NoDowngradeRedirect blocks https:// -> http:// redirects before sending.
    redir = updater._NoDowngradeRedirect()
    req_https = urllib.request.Request("https://github.com/a/b")
    try:
        redir.redirect_request(req_https, None, 302, "Found", {}, "http://evil.example/x")
        fails.append("redirect downgrade to http:// should have raised UpdateError")
    except updater.UpdateError as e:
        check("redirect downgrade error mentions non-HTTPS", "non-HTTPS" in str(e), True)

    # _get() enforces HTTPS and MAX_META_BYTES.
    _real_open = updater._open
    try:
        updater._open = lambda req, timeout=30: _Response(b"a" * 2048, url=req.full_url)
        try:
            updater._get("https://api.github.com/test", max_bytes=1024)
            fails.append("_get should refuse response exceeding max_bytes")
        except updater.UpdateError as e:
            check("_get cap message", "exceeded" in str(e), True)
        check("_get within cap succeeds",
              len(updater._get("https://api.github.com/test", max_bytes=2048)), 2048)
        try:
            updater._get("http://api.github.com/test")
            fails.append("_get should refuse plain http:// URL")
        except updater.UpdateError as e:
            check("_get http refusal", "non-HTTPS" in str(e), True)
    finally:
        updater._open = _real_open

    # fetch_latest / available_update edge cases (404 -> None, 500 -> UpdateError)
    _real_get = updater._get
    try:
        def _http_err(code):
            def fn(url, timeout=15):
                raise urllib.error.HTTPError(url, code, "err", {}, None)
            return fn

        updater._get = _http_err(404)
        check("fetch_latest 404 returns None", updater.fetch_latest(), None)
        check("available_update 404 returns (None, None)",
              updater.available_update(), (None, None))
        updater._get = _http_err(500)
        try:
            updater.fetch_latest()
            fails.append("fetch_latest 500 should raise UpdateError")
        except updater.UpdateError as e:
            check("fetch_latest 500 names status", "500" in str(e), True)
        updater._get = lambda url, timeout=15: b'{"tag_name": "v9.9.9"}'
        tag, rel_got = updater.available_update()
        check("available_update returns newer tag", tag, "v9.9.9")
    finally:
        updater._get = _real_get

    # --- staging a Mac update: mounting the disk image ---------------------
    def _stage_with(hdiutil="ok", diskutil="ok", detach="ok", ditto="ok",
                    verify_ok=True, starts_ok=True, has_app=True, plist_version=None,
                    plist_data=None, dmg_path="/tmp/StreamSync.dmg",
                    expected_version=None):
        """Run stage() over fake tools. Returns (result, commands, mount,
        mount_left, staged_left)."""
        calls, mounts = [], []

        def run(cmd, *a, **kw):
            calls.append((cmd, kw))
            tool = os.path.basename(cmd[0])
            unmount = len(cmd) > 1 and cmd[1] in ("detach", "eject")
            for flag in ("-mountpoint", "--mountPoint"):
                if flag in cmd and cmd[cmd.index(flag) + 1] not in mounts:
                    mounts.append(cmd[cmd.index(flag) + 1])
            how = {"hdiutil": detach if unmount else hdiutil,
                   "diskutil": diskutil,
                   "ditto": ditto}.get(tool, "ok")
            if how == "missing":
                raise FileNotFoundError(2, "No such file or directory", cmd[0])
            if how == "fails":
                if tool == "ditto":
                    # Simulate partial bundle written before ditto failed.
                    os.makedirs(os.path.join(cmd[2], "Contents"), exist_ok=True)
                if kw.get("check"):
                    raise _sp.CalledProcessError(
                        1, cmd, "", f"{tool}: failed: oops")
                return _Result(1, "", f"{tool}: failed")
            if tool in ("hdiutil", "diskutil") and unmount:
                shutil.rmtree(os.path.join(cmd[-1], "StreamSync.app"),
                              ignore_errors=True)
            elif tool in ("hdiutil", "diskutil") and not unmount:
                if has_app:
                    flag = "-mountpoint" if tool == "hdiutil" else "--mountPoint"
                    os.makedirs(os.path.join(cmd[cmd.index(flag) + 1],
                                             "StreamSync.app"))
            elif tool == "ditto":
                os.makedirs(os.path.join(cmd[2], "Contents"), exist_ok=True)
                if plist_data is not None:
                    with open(os.path.join(cmd[2], "Contents", "Info.plist"), "wb") as f:
                        plistlib.dump(plist_data, f)
                elif plist_version is not None:
                    with open(os.path.join(cmd[2], "Contents", "Info.plist"), "wb") as f:
                        plistlib.dump({"CFBundleShortVersionString": plist_version}, f)
            return _Result(0, "", "")

        home = tempfile.mkdtemp()
        app_path = os.path.join(home, "StreamSync.app")
        staged_path = updater.staged_path(app_path)
        real_verify, real_starts = updater.verify_signature, updater.verify_starts
        _sp.run = run

        def _starts(path):
            if not starts_ok:
                raise updater.UpdateError("does not start")
        updater.verify_starts = _starts
        if verify_ok:
            updater.verify_signature = lambda path: True
        else:
            def _bad_sig(path):
                raise updater.UpdateError("bad signature")
            updater.verify_signature = _bad_sig
        try:
            if expected_version is None:
                # Exercise the 3-arg production call shape from ui/platform_mac.py
                result = os.path.basename(updater.stage(
                    dmg_path, app_path, lambda t: None))
            else:
                result = os.path.basename(updater.stage(
                    dmg_path, app_path, log=lambda t: None,
                    expected_version=expected_version))
        except updater.UpdateError as e:
            result = e
        finally:
            mount_left = any(os.path.exists(m) for m in mounts)
            staged_left = os.path.exists(staged_path)
            _sp.run = _real_run
            updater.verify_signature, updater.verify_starts = real_verify, real_starts
            for folder in [home] + mounts:
                shutil.rmtree(folder, ignore_errors=True)
        return result, calls, (mounts or [None])[0], mount_left, staged_left

    def _tools(calls):
        """Each command as its tool basename and verb: "hdiutil attach", "ditto"."""
        out = []
        for cmd, _ in calls:
            base = os.path.basename(cmd[0])
            if [base] + cmd[1:2] == ["diskutil", "image"]:
                out.append(" ".join([base] + cmd[1:3]))
            elif base in ("hdiutil", "diskutil"):
                out.append(" ".join([base] + cmd[1:2]))
            else:
                out.append(base)
        return out

    got, calls, mount, mount_left, _ = _stage_with()
    check("hdiutil works: staged", got, "StreamSync.new.app")
    check("hdiutil works: diskutil never asked", _tools(calls),
          ["hdiutil attach", "ditto", "hdiutil detach"])
    check("hdiutil uses absolute path and timeout",
          (calls[0][0][0], calls[0][1].get("timeout") is not None),
          ("/usr/bin/hdiutil", True))
    check("ditto uses absolute path and timeout",
          (calls[1][0][0], calls[1][1].get("timeout") is not None),
          ("/usr/bin/ditto", True))

    got, calls, mount, mount_left, _ = _stage_with(hdiutil="fails")
    check("hdiutil refuses: staged through diskutil", got, "StreamSync.new.app")
    check("hdiutil refuses: diskutil's attach", calls[1][0],
          ["/usr/sbin/diskutil", "image", "attach", "--readOnly", "--mountOptions",
           "nobrowse", "--mountPoint", mount, "/tmp/StreamSync.dmg"])
    check("hdiutil refuses: still detached by hdiutil", calls[-1][0],
          ["/usr/bin/hdiutil", "detach", mount])

    got, calls, mount, mount_left, _ = _stage_with(hdiutil="missing", detach="missing")
    check("hdiutil gone: staged through diskutil", got, "StreamSync.new.app")
    check("hdiutil gone: the tools", _tools(calls),
          ["hdiutil attach", "diskutil image attach", "ditto",
           "hdiutil detach", "diskutil eject"])
    check("hdiutil gone: ejected by diskutil", calls[-1][0],
          ["/usr/sbin/diskutil", "eject", mount])

    got, calls, mount, mount_left, _ = _stage_with(detach="fails")
    check("detach refused: diskutil ejects instead", [c[0] for c in calls[-2:]],
          [["/usr/bin/hdiutil", "detach", mount], ["/usr/sbin/diskutil", "eject", mount]])

    got, calls, mount, mount_left, _ = _stage_with(hdiutil="fails", diskutil="fails")
    check("both refuse: an UpdateError", type(got), updater.UpdateError)
    check("both refuse: hdiutil's reason given",
          "hdiutil: failed: oops" in str(got), True)
    check("both refuse: nothing copied", "ditto" in _tools(calls), False)
    check("both refuse: the mount folder removed", mount_left, False)

    got, calls, mount, mount_left, _ = _stage_with(hdiutil="missing", diskutil="fails")
    check("hdiutil gone, diskutil refuses: diskutil's reason given",
          "diskutil: failed: oops" in str(got), True)

    got, calls, mount, mount_left, _ = _stage_with(hdiutil="missing", diskutil="missing")
    check("neither tool: an UpdateError", type(got), updater.UpdateError)
    check("neither tool: the mount folder removed", mount_left, False)

    # ditto failure cleans up partial .new bundle and wraps as UpdateError
    got, calls, mount, mount_left, staged_left = _stage_with(ditto="fails")
    check("ditto fails: raises UpdateError", type(got), updater.UpdateError)
    check("ditto fails: mentions ditto error", "ditto: failed: oops" in str(got), True)
    check("ditto fails: removes partial .new bundle", staged_left, False)
    check("ditto fails: unmounts and removes mount folder", mount_left, False)

    # missing StreamSync.app in DMG
    got, calls, mount, mount_left, staged_left = _stage_with(has_app=False)
    check("DMG without app: raises UpdateError", type(got), updater.UpdateError)
    check("DMG without app: cleans up mount folder", mount_left, False)

    # PyInstaller's launcher starts an app only from a folder ending in .app
    check("staged beside the installed app, as an app",
          updater.staged_path("/Applications/StreamSync.app"),
          "/Applications/StreamSync.new.app")

    # failed signature removes staged bundle
    got, calls, mount, mount_left, staged_left = _stage_with(verify_ok=False)
    check("bad signature: raises UpdateError", type(got), updater.UpdateError)
    check("bad signature: removes staged .new bundle", staged_left, False)

    # a version that does not load on this Mac is refused with the old one open
    got, calls, mount, mount_left, staged_left = _stage_with(starts_ok=False)
    check("does not start: raises UpdateError", str(got), "does not start")
    check("does not start: removes staged .new bundle", staged_left, False)

    def _starts_with(outcome):
        asked = []

        def run(cmd, **kw):
            asked.append((cmd, kw["env"].get("PYINSTALLER_RESET_ENVIRONMENT"), bool(kw["timeout"])))
            if isinstance(outcome, Exception):
                raise outcome
            return _Result(outcome, "", "")
        _sp.run = run
        try:
            updater.verify_starts("/A/StreamSync.new.app")
        except updater.UpdateError as e:
            return str(e)
        finally:
            _sp.run = _real_run
        return asked[0]

    check("the staged version is asked if it starts", _starts_with(0),
          ([os.path.join("/A/StreamSync.new.app", "Contents", "MacOS", "StreamSync"), "--starts"],
           "1", True))
    check("it does not", _starts_with(1),
          "The new version does not start on this Mac, so it was not installed.")
    check("it cannot be run at all", _starts_with(OSError("bad CPU type")),
          "The new version could not be run on this Mac.\n\nbad CPU type")
    check("only slow: not refused", type(_starts_with(_sp.TimeoutExpired("x", 1))), tuple)

    # expected_version checked against staged/Contents/Info.plist
    got, _, _, _, staged_left = _stage_with(
        plist_version="9.9.9", expected_version="v9.9.9")
    check("stage Info.plist version match succeeds", got, "StreamSync.new.app")
    got, _, _, _, staged_left = _stage_with(
        plist_version="2.0.5", expected_version="v9.9.9")
    check("stage Info.plist version mismatch refused", type(got), updater.UpdateError)
    check("stage Info.plist mismatch cleans up staged", staged_left, False)

    # Production 3-arg call with a versioned DMG filename infers expected_version
    # automatically from the DMG name and enforces Info.plist verification.
    ver_dmg = "/tmp/StreamSync-9.9.9-arm64-abc1234.dmg"
    got, _, _, _, staged_left = _stage_with(dmg_path=ver_dmg, plist_version="9.9.9")
    check("stage versioned DMG (omitted expected_version) matching Info.plist succeeds",
          got, "StreamSync.new.app")
    got, _, _, _, staged_left = _stage_with(dmg_path=ver_dmg, plist_version="2.0.5")
    check("stage versioned DMG (omitted expected_version) mismatched Info.plist refused",
          type(got), updater.UpdateError)
    check("stage versioned DMG mismatch cleans up staged", staged_left, False)
    got, _, _, _, staged_left = _stage_with(dmg_path=ver_dmg)
    check("stage versioned DMG missing Info.plist refused",
          type(got), updater.UpdateError)
    check("stage versioned DMG missing Info.plist cleans up staged", staged_left, False)
    got, _, _, _, staged_left = _stage_with(
        dmg_path=ver_dmg, plist_data=["not", "a", "dict"])
    check("stage non-dict Info.plist raises UpdateError (not AttributeError)",
          type(got), updater.UpdateError)
    check("stage non-dict Info.plist cleans up staged", staged_left, False)

    # --- where a Windows install updates itself from -------------------------
    LOCAL = os.path.join("C:\\", "Users", "someone", "AppData", "Local")
    HOME = os.path.join(LOCAL, "Programs", "StreamSync")
    INSTALLED = os.path.join(HOME, "StreamSync.exe")
    check("installed copy", updater.installed_exe_path(
        INSTALLED, frozen=True, localappdata=LOCAL), os.path.abspath(INSTALLED))
    check("source run", updater.installed_exe_path(
        INSTALLED, frozen=False, localappdata=LOCAL), None)
    check("portable copy elsewhere", updater.installed_exe_path(
        os.path.join("D:\\", "StreamSync", "StreamSync.exe"), frozen=True,
        localappdata=LOCAL), None)
    check("this test process", updater.installed_exe_path(), None)

    # the installer is started detached, silent, and told to relaunch; one that
    # cannot start, or stops at once, is reported with the app still open
    class _Setup:
        """An installer that ends with `code`, or is still at it (None) and
        says so in its log at the third look (ready), or never does."""
        def __init__(self, code, ready=True):
            self.returncode, self.ready, self.looks = code, ready, 0

        def __call__(self, args, **kw):
            self.args, self.kw = args, kw
            self.noted = os.path.exists(updater.UPDATE_NOTE)
            return self

        def poll(self):
            self.looks += 1
            if self.ready and self.returncode is None and self.looks == 3:
                with open(setup_log, "a") as f:
                    f.write(f"2026-12-23 12:00:00.000   {updater.SETUP_READY}\n")
            return self.returncode

    setup_dir = tempfile.mkdtemp(prefix="setup-test-")
    atexit.register(shutil.rmtree, setup_dir, True)
    setup_log = os.path.join(setup_dir, "logs", "install.log")
    updater.UPDATE_NOTE = os.path.join(setup_dir, "updating.json")    # from here on: not this user's
    SETUP = "StreamSync-99.0.1-windows-x64-abc1234-setup.exe"

    def _install(setup):
        real = _sp.Popen, updater.SETUP_LOG, updater.SETUP_SETTLES
        _sp.Popen, updater.SETUP_LOG, updater.SETUP_SETTLES = setup, setup_log, 0.5
        try:
            updater.install_and_relaunch_windows(os.path.join(setup_dir, SETUP))
        except updater.UpdateError as e:
            return str(e)
        finally:
            _sp.Popen, updater.SETUP_LOG, updater.SETUP_SETTLES = real
        return None

    def _blocked(args, **kw):
        raise OSError("blocked by the antivirus")

    at_work = _Setup(None)
    check("installer at work: the app may close", _install(at_work), None)
    check("and only once the installer says it is under way", at_work.looks, 3)
    check("the version it closes for is noted before the installer can close the app",
          (at_work.noted, updater.finished_update()), (True, ("99.0.1", False)))
    check("installer command", at_work.args, [os.path.join(setup_dir, SETUP), "/VERYSILENT",
                                              "/SUPPRESSMSGBOXES", "/NORESTART",
                                              "/relaunch=1", "/LOG=" + setup_log])
    check("installer detached", at_work.kw.get("creationflags", 0) & 0x8, 0x8)
    check("installer finished already: no failure", _install(_Setup(0)), None)
    check("installer that never says so: waited for, then trusted",
          _install(_Setup(None, ready=False)), None)
    updater.finished_update()                 # those two's note
    check("installer that stops at once: said", _install(_Setup(1)),
          "The installer stopped as soon as it started (exit code 1).")
    check("installer that cannot start: said", _install(_blocked),
          "Windows could not start the installer.\n\nblocked by the antivirus")
    check("an update that failed with the app open leaves no note", updater.finished_update(), None)
    check("no log asked for where none can be written", updater._setup_log_arg(setup_dir), [])

    # --- clearing away old update downloads ---------------------------------
    MiB = 1 << 20
    DOWNLOADS = {"streamsync-dl-a1": 3000, "streamsync-dl-b2": 525,
                 "streamsync-dl-c3": 0}
    BESIDE = ["streamsync-update-d4/StreamSync.app",      # a disk image, maybe mounted
              "streamsync-instance-e5/.streamsynctest.lock",
              "streamsync-selftest-f6/streamsync.json",
              "streamsync-dl-x",                          # a file, not a folder
              "otherapp-dl-g7/data",
              "otherapp/streamsync-dl-h8/setup.exe"]      # not directly in the temp folder
    _roots = []

    @atexit.register
    def _remove_roots():
        for folder in _roots:
            shutil.rmtree(folder, ignore_errors=True)

    def _write(path, size):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"x" * size)

    def _sweep_root():
        root = tempfile.mkdtemp(prefix="sweep-test-")
        _roots.append(root)
        _write(os.path.join(root, "streamsync-dl-a1",
                            "StreamSync-2.0.2-windows-x64-abc1234-setup.exe"), 3000)
        _write(os.path.join(root, "streamsync-dl-b2", "inner", "part"), 500)
        _write(os.path.join(root, "streamsync-dl-b2", "notes.txt"), 25)
        os.makedirs(os.path.join(root, "streamsync-dl-c3"))
        for rel in BESIDE:
            _write(os.path.join(root, *rel.split("/")), 10)
        return root

    def _names(paths):
        return sorted(os.path.basename(p) for p in paths)

    def _there(root, names):
        return [n for n in names if os.path.lexists(os.path.join(root, n))]

    def _remover(fail):
        tried = []

        def remove(path):
            name = os.path.basename(path)
            tried.append(name)
            if fail(name, tried.count(name)):
                raise PermissionError(13, "The process cannot access the file", path)
            shutil.rmtree(path)
        return remove, tried

    # every download goes, with what it held; the rest stays
    root = _sweep_root()
    waits = []
    removed, size, left = updater.sweep_downloads(root, sleep=waits.append)
    check("sweep: the downloads removed", _names(removed), sorted(DOWNLOADS))
    check("sweep: the bytes they held", size, sum(DOWNLOADS.values()))
    check("sweep: nothing left, nothing waited for", (left, waits), ([], []))
    check("sweep: gone from the folder", _there(root, DOWNLOADS), [])
    check("sweep: everything beside them left alone", _there(root, BESIDE), BESIDE)
    check("sweep: the file named like a download is still a file",
          os.path.isfile(os.path.join(root, "streamsync-dl-x")), True)
    check("sweep again: nothing to do",
          updater.sweep_downloads(root, sleep=waits.append), ([], 0, []))

    # Windows refuses the installer that just ran for a while
    root = _sweep_root()
    remove, tried = _remover(lambda name, n: name == "streamsync-dl-a1" and n <= 2)
    waits = []
    removed, size, left = updater.sweep_downloads(root, remove=remove,
                                                  sleep=waits.append)
    check("retry: removed at the third try", (_names(removed), left),
          (sorted(DOWNLOADS), []))
    check("retry: two waits of SWEEP_EVERY", waits, [updater.SWEEP_EVERY] * 2)
    check("retry: only the refused one tried again", sorted(tried),
          ["streamsync-dl-a1"] * 3 + ["streamsync-dl-b2", "streamsync-dl-c3"])
    check("retry: the bytes counted once", size, sum(DOWNLOADS.values()))
    check("retry: for about a minute",
          (50 <= updater.SWEEP_EVERY * (updater.SWEEP_TRIES - 1) <= 70,
           1 <= updater.SWEEP_EVERY <= 5), (True, True))

    # one that never goes is given up on after the last try, without raising
    root = _sweep_root()
    remove, tried = _remover(lambda name, n: name == "streamsync-dl-a1")
    waits = []
    try:
        removed, size, left = updater.sweep_downloads(root, tries=4, every=0.5,
                                                      remove=remove,
                                                      sleep=waits.append)
    except Exception as e:
        fails.append(f"stuck: the sweep raised {e!r}")
    else:
        check("stuck: reported as left", _names(left), ["streamsync-dl-a1"])
        check("stuck: the others still removed", _names(removed),
              ["streamsync-dl-b2", "streamsync-dl-c3"])
        check("stuck: tried every time, waited between",
              (tried.count("streamsync-dl-a1"), waits), (4, [0.5] * 3))
        check("stuck: still there, installer and all",
              os.listdir(os.path.join(root, "streamsync-dl-a1")),
              ["StreamSync-2.0.2-windows-x64-abc1234-setup.exe"])
        check("stuck: its bytes not counted", size, 525)

    # Which folders are swept is fixed as it starts
    root = _sweep_root()
    remove, tried = _remover(lambda name, n: name == "streamsync-dl-a1" and n == 1)
    made = []

    def _new_download(name):
        _write(os.path.join(root, name, "setup.exe"), 10)
        made.append(name)

    def _remove_and_download(path):
        if not made:
            _new_download("streamsync-dl-during")
        remove(path)

    removed, size, left = updater.sweep_downloads(
        root, remove=_remove_and_download,
        sleep=lambda s: _new_download("streamsync-dl-later"))
    check("snapshot: the downloads there at the start removed",
          (_names(removed), left), (sorted(DOWNLOADS), []))
    check("snapshot: the ones made since are still there",
          _there(root, made), ["streamsync-dl-during", "streamsync-dl-later"])
    check("snapshot: and never tried", [n for n in tried if n in made], [])

    # Links and junctions are never followed or removed
    _links = [("symlink", lambda target, path: os.symlink(
        target, path, target_is_directory=True))]
    if sys.platform == "win32":
        try:
            import _winapi
            _links.append(("junction", _winapi.CreateJunction))
        except (ImportError, AttributeError) as e:
            print(f"  junction checks SKIPPED: {e}")
    for kind, link in _links:
        root = tempfile.mkdtemp(prefix="sweep-test-")
        outside = tempfile.mkdtemp(prefix="sweep-test-outside-")
        _roots += [root, outside]
        keep = os.path.join(outside, "keep.txt")
        _write(keep, 100)
        os.makedirs(os.path.join(root, "streamsync-dl-real"))
        try:
            link(outside, os.path.join(root, "streamsync-dl-link"))
            link(outside, os.path.join(root, "streamsync-dl-real", "inside"))
        except (OSError, NotImplementedError) as e:
            print(f"  {kind} checks SKIPPED: {e}")
            continue
        check(f"{kind}: not listed as a download", _names(updater.old_downloads(root)),
              ["streamsync-dl-real"])

        removed, size, left = updater.sweep_downloads(root, sleep=lambda s: None)
        check(f"{kind}: the real download removed, its link inside not counted",
              (_names(removed), size, left), (["streamsync-dl-real"], 0, []))
        check(f"{kind}: what the link inside it pointed at untouched",
              os.listdir(outside), ["keep.txt"])

        _write(os.path.join(root, "streamsync-dl-turns", "setup.exe"), 10)
        turned = []

        def _turn_into_link(seconds):
            if not turned:
                target = os.path.join(root, "streamsync-dl-turns")
                shutil.rmtree(target)
                link(outside, target)
                turned.append(target)

        remove, tried = _remover(lambda name, n: name == "streamsync-dl-turns")
        removed, size, left = updater.sweep_downloads(root, remove=remove,
                                                      sleep=_turn_into_link)
        check(f"{kind}: one that became a link is left alone, not reported",
              (removed, left, tried.count("streamsync-dl-turns")), ([], [], 1))
        check(f"{kind}: the links themselves still there",
              _there(root, ["streamsync-dl-link", "streamsync-dl-turns"]),
              ["streamsync-dl-link", "streamsync-dl-turns"])
        check(f"{kind}: what they point at untouched", os.listdir(outside),
              ["keep.txt"])

    # Unasked, a sweep looks only in the real temp folder - listed here, never
    # removed from.
    check("the temp folder's downloads, only listed", [
        p for p in updater.old_downloads()
        if os.path.dirname(p) != tempfile.gettempdir()
        or not os.path.basename(p).startswith(updater.DOWNLOAD_PREFIX)], [])
    check("the temp folder's swap scripts, only listed", [
        p for p in updater.old_swap_scripts()
        if os.path.dirname(p) != tempfile.gettempdir()
        or not os.path.basename(p).startswith(updater.SWAP_PREFIX)], [])

    # --- the Mac's swap script: it swaps, relaunches, and leaves nothing ----
    def _swap(staged=True, still_running=False, wont_move=None, wont_open=False, running=False,
              stuck_old=False, slow_open=False):
        """Run the real script on folders standing in for the apps (the old
        one's Info.plist is 1 byte, the new one's 2), with stand-ins for the
        commands that would touch the Mac. wont_move: "old" or "new", the app
        that cannot be moved from its place. wont_open: macOS refuses to open
        the new version. running: but it is running all the same. stuck_old:
        an earlier .old that cannot be deleted. slow_open: open fails the
        first time it is asked, whatever for."""
        folder = tempfile.mkdtemp(prefix="swap-test-")
        _roots.append(folder)
        app = os.path.join(folder, "Applications", "StreamSync.app")
        new = os.path.join(folder, "staged", "StreamSync.app")
        _write(os.path.join(app, "Contents", "Info.plist"), 1)
        if staged:
            _write(os.path.join(new, "Contents", "Info.plist"), 2)
        bin_dir = os.path.join(folder, "bin")
        os.makedirs(bin_dir)
        asked = os.path.join(folder, "asked")

        def _command(name, body):
            with open(os.path.join(bin_dir, name), "w", newline="\n") as f:
                f.write("#!/bin/sh\n" + body + "\n")
            os.chmod(os.path.join(bin_dir, name), 0o755)

        # says which app it was asked for: the size of its Info.plist
        _command("open", f'size=$(($(wc -c < "$2/Contents/Info.plist")))\n'
                         f'echo "$1 $2 $size" >> "{asked}"\n'
                         + ('[ "$size" != 2 ]' if wont_open else "")
                         + (f'[ "$(($(wc -l < "{asked}")))" != 1 ]' if slow_open else ""))
        if stuck_old:
            os.makedirs(app + ".old")
            _command("rm", f'[ "$3" != "{app}.old" ] || exit 1\nexec /bin/rm "$@"')
        if wont_move:
            stuck = {"old": app, "new": new}[wont_move]
            _command("mv", f'[ "$2" != "{stuck}" ] || exit 1\nexec /bin/mv "$@"')
        if slow_open:
            _command("sleep", ":")
        if wont_open:
            _command("sleep", ":")
            _command("ps", f'echo "{app}/Contents/MacOS/StreamSync"' if running else "echo /sbin/launchd")
        gone = _sp.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        started = []
        real = os.getpid, tempfile.tempdir, os.environ["PATH"], _sp.Popen
        if not still_running:        # else this test's own process: an app that has not quit
            os.getpid = lambda: gone.pid
        tempfile.tempdir = folder
        os.environ["PATH"] = bin_dir + os.pathsep + real[2]
        _sp.Popen = lambda *a, **kw: started.append(real[3](*a, **kw)) or started[-1]
        began = time.monotonic()
        try:
            if still_running:
                updater.swap_and_relaunch(app, new, tries=5)     # a second, not ten minutes
            else:
                updater.swap_and_relaunch(app, new)
        finally:
            os.getpid, tempfile.tempdir, os.environ["PATH"], _sp.Popen = real
        code = started[0].wait(30)
        if still_running:
            check("swap: an app still running was waited for", time.monotonic() - began >= 0.9, True)
        said = None
        if os.path.exists(asked):
            with open(asked) as f:
                said = f.read().splitlines()
        return folder, app, code, said

    def _plist(app):
        return os.path.getsize(os.path.join(app, "Contents", "Info.plist"))

    check("swap script guards live PID exit",
          'if kill -0 "$PID" 2>/dev/null; then' in updater._SWAP, True)
    check("swap script checks rm -rf -- $OLD",
          'rm -rf -- "$OLD"\n[ ! -e "$OLD" ] || OLD=' in updater._SWAP, True)

    if sys.platform == "win32" or not os.path.exists("/bin/sh"):
        print("  swap script checks SKIPPED: the Mac's script needs sh")
    else:
        folder, app, code, said = _swap()
        check("swap: done", code, 0)
        check("swap: the new app in place, the old one and the staged copy gone",
              (_plist(app), os.path.exists(app + ".old"),
               os.path.exists(os.path.join(folder, "staged", "StreamSync.app"))),
              (2, False, False))
        check("swap: the new app opened", said, [f"-a {app} 2"])
        check("swap: its script gone with it", updater.old_swap_scripts(folder), [])
        # However it fails, the old app is where it was and open again: the user's
        # closed for this, and nothing else will bring it back.
        for label, how in (("no staged copy", {"staged": False}),
                           ("the old app cannot be moved", {"wont_move": "old"}),
                           ("the new one cannot be moved", {"wont_move": "new"})):
            folder, app, code, said = _swap(**how)
            check(f"failed swap, {label}: says so, the old app back and opened, nothing left over",
                  (code, _plist(app), os.path.exists(app + ".old"),
                   os.path.exists(os.path.join(folder, "staged", "StreamSync.app")), said),
                  (1, 1, False, False, [f"-a {app} 1"]))
            check(f"failed swap, {label}: its script gone too", updater.old_swap_scripts(folder), [])
        folder, app, code, said = _swap(wont_open=True)
        check("macOS will not open the new app: asked twice, then the old one back and opened",
              (code, _plist(app), os.path.exists(app + ".old"),
               os.path.exists(os.path.join(folder, "staged", "StreamSync.app")), said),
              (1, 1, False, False, [f"-a {app} 2", f"-a {app} 2", f"-a {app} 1"]))
        folder, app, code, said = _swap(wont_open=True, running=True)
        check("open calls the new app failed but it is running: it stays",
              (code, _plist(app), os.path.exists(app + ".old"), said),
              (0, 2, False, [f"-a {app} 2"] * 2))
        folder, app, code, said = _swap(wont_move="old", slow_open=True)
        check("the old app is asked to open twice too", (code, said), (1, [f"-a {app} 1"] * 2))
        folder, app, code, said = _swap(stuck_old=True)
        check("an earlier .old that cannot be deleted does not stop the update",
              (code, _plist(app), sorted(os.listdir(os.path.dirname(app))), said),
              (0, 2, ["StreamSync.app", "StreamSync.app.old"], [f"-a {app} 2"]))
        # An app that never quits (a close that hangs): nothing is swapped under it, and
        # the staged copy is not left beside it. It is waited for ten minutes - the
        # thirty seconds it was given were how an update came to nothing without a word.
        check("swap: waits ten minutes for the app to quit",
              (updater.SWAP_TRIES * 0.2, '"${4:-3000}"' in updater._SWAP), (600.0, True))
        folder, app, code, said = _swap(still_running=True)
        check("swap under a running app: refused, the app untouched, the staged copy cleared, "
              "nothing opened",
              (code, _plist(app), os.path.exists(app + ".old"),
               os.path.exists(os.path.join(folder, "staged", "StreamSync.app")), said),
              (1, 1, False, False, None))
        check("swap under a running app: its script gone too", updater.old_swap_scripts(folder), [])

    # --- did the last update go in? ------------------------------------------------
    folder = tempfile.mkdtemp(prefix="note-test-")
    _roots.append(folder)
    note = os.path.join(folder, "notes", "updating.json")
    check("no update: nothing to say", updater.finished_update(note), None)
    for label, tag, current, went_in in (
            ("the version it was for is running", "v2.0.12", "2.0.12", True),
            ("a later one is", "v2.0.12", "2.1.0", True),
            ("the old one was opened again", "v2.0.12", "2.0.11", False)):
        updater.note_update(tag, note)
        check(f"last update: {label}", updater.finished_update(note, current), (tag, went_in))
        check(f"last update: {label}: said once", updater.finished_update(note, current), None)
    updater.note_update(None, note)
    check("a version nobody could read is not noted", os.path.exists(note), False)
    for damaged in ("", "[]", "{}", '{"to": 3}', '{"to": ""}'):
        with open(note, "w") as f:
            f.write(damaged)
        check(f"damaged note {damaged!r}: nothing said, and gone",
              (updater.finished_update(note), os.path.exists(note)), (None, False))
    updater.note_update("v2.0.12", os.path.join(note, "no", "such.json"))
    updater.note_update("v2.0.12", folder)    # nowhere to write it: never in the update's way

    # --- the Windows installer: the old version is whole until the new one is in ----
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "installer", "StreamSync.iss"), encoding="utf-8") as f:
        iss = f.read()
    check("installer: deletes nothing before it copies", "[InstallDelete]" in iss, False)
    check("installer: says it is under way in the words the app waits for",
          f"Log('{updater.SETUP_READY}');" in iss, True)
    check("installer: the new exe lands under a name of its own",
          'DestName: "StreamSync.new.exe"' in iss
          and 'Excludes: "\\StreamSync.exe"' in iss, True)
    with open(os.path.join(here, "build_exe.ps1"), encoding="utf-8") as f:
        check("build: each one's libraries in a folder of its own",
              "--contents-directory $contents" in f.read(), True)

    # The Mac's half: the version is the staged bundle's own, and is noted
    # only once the helper that swaps it in has started.
    staged = os.path.join(folder, "StreamSync.new.app")
    os.makedirs(os.path.join(staged, "Contents"))
    with open(os.path.join(staged, "Contents", "Info.plist"), "wb") as f:
        plistlib.dump({"CFBundleShortVersionString": "99.0.2"}, f)
    real = _sp.Popen, tempfile.tempdir
    tempfile.tempdir = folder
    try:
        _sp.Popen = _blocked
        try:
            updater.swap_and_relaunch("StreamSync.app", staged)
            check("a helper that cannot start is an error", "nothing raised", "an OSError")
        except OSError:
            pass
        check("the Mac: nothing noted when the helper cannot start", updater.finished_update(), None)
        _sp.Popen = _Setup(None)
        updater.swap_and_relaunch("StreamSync.app", staged)
        check("the Mac: the staged version is noted", updater.finished_update(), ("99.0.2", False))
    finally:
        _sp.Popen, tempfile.tempdir = real

    # Old swap scripts cleared by sweep
    root = tempfile.mkdtemp(prefix="sweep-test-")
    outside = tempfile.mkdtemp(prefix="sweep-test-outside-")
    _roots += [root, outside]
    _write(os.path.join(root, "streamsync-swap-6m_jk9l1.sh"), 290)
    _write(os.path.join(root, "streamsync-swap-9xe5wv26.sh"), 290)
    _write(os.path.join(root, "streamsync-swap-folder.sh", "inside.sh"), 10)
    _write(os.path.join(root, "otherapp-swap-a1.sh"), 10)
    _write(os.path.join(root, "streamsync-swap-b2.txt"), 10)
    _write(os.path.join(root, "streamsync-dl-c3", "streamsync-swap-d4.sh"), 10)
    _write(os.path.join(outside, "keep.sh"), 10)
    kept = ["otherapp-swap-a1.sh", "streamsync-dl-c3", "streamsync-swap-b2.txt",
            "streamsync-swap-folder.sh"]
    try:
        os.symlink(os.path.join(outside, "keep.sh"),
                   os.path.join(root, "streamsync-swap-link.sh"))
        kept.append("streamsync-swap-link.sh")
    except (OSError, NotImplementedError) as e:
        print(f"  swap script link check SKIPPED: {e}")
    check("scripts: listed as swap scripts, nothing else",
          _names(updater.old_swap_scripts(root)),
          ["streamsync-swap-6m_jk9l1.sh", "streamsync-swap-9xe5wv26.sh"])
    removed, size, left = updater.sweep_downloads(root, sleep=lambda s: None)
    check("scripts: the two removed, with the download beside them",
          (_names(removed), size, left),
          (["streamsync-dl-c3", "streamsync-swap-6m_jk9l1.sh", "streamsync-swap-9xe5wv26.sh"],
           590, []))
    check("scripts: the rest left as it was", sorted(os.listdir(root)),
          sorted(k for k in kept if k != "streamsync-dl-c3"))
    check("scripts: what a link points at untouched", os.listdir(outside), ["keep.sh"])

    # --- what a launch's sweep says, from a thread of its own ---------------
    def _sweep_log(root, **kw):
        lines = []
        thread = updater.start_sweep(lines.append, root=root,
                                     sleep=kw.pop("sleep", lambda s: None), **kw)
        thread.join(10)
        return thread, lines

    root = tempfile.mkdtemp(prefix="sweep-test-")
    _roots.append(root)
    thread, lines = _sweep_log(root)
    check("log: nothing to do, nothing said", lines, [])
    check("log: a daemon thread, so quitting never waits for it",
          (thread.daemon, thread.is_alive()), (True, False))

    _write(os.path.join(root, "streamsync-dl-big1", "setup.exe"), 2 * MiB)
    _write(os.path.join(root, "streamsync-dl-big2", "setup.exe"), MiB)
    check("log: one line for what went", _sweep_log(root)[1],
          ["removed 2 old update downloads (3 MB)"])

    root = _sweep_root()
    remove, tried = _remover(lambda name, n: name == "streamsync-dl-a1")
    check("log: and one for what would not", _sweep_log(root, tries=2,
                                                         remove=remove)[1],
          ["removed 2 old update downloads (0 MB)",
           "could not remove 1 old update download; the next launch tries again"])

    root = tempfile.mkdtemp(prefix="sweep-test-")
    _roots.append(root)
    for name in ("streamsync-swap-aa.sh", "streamsync-swap-bb.sh"):
        _write(os.path.join(root, name), 290)
    check("log: scripts alone", _sweep_log(root)[1], ["removed 2 old swap scripts"])
    _write(os.path.join(root, "streamsync-swap-cc.sh"), 290)
    _write(os.path.join(root, "streamsync-dl-big", "setup.exe"), 3 * MiB)
    check("log: a script and a download", _sweep_log(root)[1],
          ["removed 1 old update download and 1 old swap script (3 MB)"])

    def _broken(path):
        raise ZeroDivisionError("division by zero")

    root = _sweep_root()
    thread, lines = _sweep_log(root, remove=_broken)
    check("log: anything it raises is logged, not raised",
          [ln.split("(")[0] for ln in lines],
          ["could not clear old update downloads: ZeroDivisionError"])

    root = _sweep_root()
    remove, tried = _remover(lambda name, n: name == "streamsync-dl-a1")
    go = threading.Event()
    lines = []
    thread = updater.start_sweep(lines.append, root=root, tries=2, remove=remove,
                                 sleep=lambda s: go.wait(10))
    check("log: start_sweep returns while its sweep is waiting",
          (thread.is_alive(), lines), (True, []))
    go.set()
    thread.join(10)
    check("log: and the sweep finishes after", thread.is_alive(), False)

    # Clean up temp roots before exiting (atexit also backs this up).
    _remove_roots()
    _roots.clear()

    if fails:
        print("UPDATER TEST FAILED")
        for f in fails:
            print("  -", f)
        raise SystemExit(1)
    print("UPDATER TEST PASSED")


if __name__ == "__main__":
    main()
