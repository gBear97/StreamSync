"""In-app updates: ask GitHub for the latest release, then install it.

This is the one place StreamSync fetches and runs code it did not ship
with, so each step is checked rather than trusted:

- the release feed and the download are HTTPS to github.com, verified
  against real CA roots (see netcerts - a frozen build ships none of its
  own, so this was silently failing closed until it was fixed);
- the release's SHA256SUMS must carry a valid signature by the release
  key built into this app (SHA256SUMS.sig, see sigcheck), so the
  checksums themselves came from us - on Windows, which has no
  Authenticode signature, that is the whole proof of origin;
- the download must match its SHA256 in those checksums, which catches
  a truncated, corrupted or substituted file;
- on the Mac, the unpacked bundle must also carry an intact Developer ID
  signature from our own team;
- the new build is verified *before* anything touches the installed
  copy, and an update that fails leaves the installed version working and
  open again. On the Mac the bundle is swapped after the app has quit, by
  a helper that puts the old one back if the move fails or macOS will not
  open the new one; on Windows the installer copies the new version in
  beside the old one and switches to it last (installer/StreamSync.iss).
  The app that opens next says so if the update did not go in
  (note_update, finished_update).

Each launch also clears away the downloads earlier updates left in the
temp folder (sweep_downloads), the installer that just ran included.

Stdlib only, so it stays importable from the dependency gate's context.
"""

import hashlib
import http.client
import json
import os
import platform
import plistlib
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import netcerts
import sigcheck
from version import __version__

REPO = "gBear97/StreamSync"
# Releases are signed with this Developer ID team. An update whose bundle
# is not signed by it is refused, so a tampered download cannot install
# itself even if it somehow matched the published checksum.
TEAM_ID = "52T7L6ZVY8"
# The public half of the release key that signs every release's
# SHA256SUMS (the private half is the repository secret
# RELEASE_SIGNING_KEY). Changing it means every installed app refuses
# every later release, so it changes only with a new key's rollout.
RELEASE_KEY = bytes.fromhex(
    "b696a60118d83a318b8754588ff19ff345a1b16caeaadefbc649ea43f576adb2")
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
SUMS_ASSET = "SHA256SUMS"
SIG_ASSET = "SHA256SUMS.sig"
_UA = {"User-Agent": "StreamSync-updater", "Accept": "application/vnd.github+json"}
MAX_META_BYTES = 1 * 1024 * 1024        # 1 MiB for release JSON, sums and sig
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024  # 512 MiB for installer / disk image
_DEFAULT_URLOPEN = netcerts.urlopen


class UpdateError(Exception):
    """Anything that should stop an update, with a user-readable reason."""


# ------------------------------------------------------------ pure helpers

def parse_version(text):
    """'v1.2.3' -> sortable tuple. Prereleases ('-alpha', '-beta', '-rc')
    sort before their final release, and '+build' metadata is ignored."""
    raw = str(text).strip().lstrip("vV").split("+", 1)[0]
    core, _, pre = raw.partition("-")
    parts = []
    for chunk in core.split(".")[:3]:
        m = re.match(r"(\d+)", chunk.strip())
        parts.append(int(m.group(1)) if m else 0)
    parts.extend([0] * (3 - len(parts)))
    pre_parts = tuple(
        (0, int(tok)) if tok.isdigit() else (1, tok.lower())
        for tok in re.findall(r"\d+|[A-Za-z]+", pre)
    )
    return (*parts, 0 if pre_parts else 1, pre_parts)


def is_newer(candidate, current=__version__):
    return parse_version(candidate) > parse_version(current)


_ASSET_VER_PLAT = re.compile(
    r"^StreamSync-([0-9]+(?:\.[0-9]+){1,2}(?:-[A-Za-z0-9.]+)?)"
    r"-(?:arm64|x86_64|windows-x64)-"
)
_ASSET_VER_PLAIN = re.compile(r"^StreamSync-([0-9]+(?:\.[0-9]+){1,2})-")


def asset_version(filename):
    """The version embedded in a release asset name, or None."""
    s = str(filename)
    if not s or "/" in s or "\\" in s or os.path.basename(s) != s:
        return None
    m = _ASSET_VER_PLAT.match(s) or _ASSET_VER_PLAIN.match(s)
    return m.group(1) if m else None


def current_arch():
    """The architecture this process is running as, as CI names it."""
    return "arm64" if platform.machine() == "arm64" else "x86_64"


def current_platform():
    """Which build of a release this process wants: "windows" or "mac"."""
    return "windows" if sys.platform == "win32" else "mac"


def pick_asset(assets, arch=None, plat=None):
    """This platform's build in a release: the Windows installer, or the
    .dmg for this Mac's architecture. Each test names its own suffix, so
    one platform can never pick up the other's build - the Windows name
    contains no -arm64- or -x86_64-, and only a Mac looks for .dmg."""
    if (plat or current_platform()) == "windows":
        for a in assets:
            name = a.get("name", "")
            if name.endswith("-setup.exe") and "-windows-x64-" in name:
                return a
        raise UpdateError("That release has no Windows installer.")
    arch = arch or current_arch()
    for a in assets:
        name = a.get("name", "")
        if name.endswith(".dmg") and f"-{arch}-" in name:
            return a
    raise UpdateError(f"That release has no disk image for {arch}.")


def expected_sha256(sums_text, filename):
    """Look up one file's digest in a sha256sum-style listing."""
    for line in sums_text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and os.path.basename(parts[-1].lstrip("*")) == filename:
            return parts[0].lower()
    return None


def installed_app_path():
    """Path of the .app we are running from, or None when run from source
    or from a read-only macOS App Translocation mount.

    Running from a checkout must never self-replace: there is no bundle to
    swap, and a developer's working tree is not ours to overwrite.
    """
    exe = os.path.abspath(sys.executable)
    if "/AppTranslocation/" in exe:
        return None
    marker = ".app/Contents/MacOS/"
    i = exe.find(marker)
    return exe[:i + len(".app")] if i != -1 else None


def install_dir(localappdata=None):
    """Where the Windows installer puts StreamSync (per user, no admin)."""
    local = localappdata or os.environ.get("LOCALAPPDATA") or ""
    return os.path.join(local, "Programs", "StreamSync") if local else None


def installed_exe_path(exe=None, frozen=None, localappdata=None):
    """Path of the installed StreamSync.exe we are running from, or None.

    Only a frozen build running from the installer's own folder updates
    itself. A source checkout is a developer's tree, and a copy unzipped
    from an older release lives wherever its owner put it, where a new
    installer would not land - both are sent to the Releases page instead.
    """
    if frozen is None:
        frozen = getattr(sys, "frozen", False)
    if not frozen:
        return None
    exe = os.path.abspath(exe or sys.executable)
    home = install_dir(localappdata)
    if not home or (os.path.normcase(os.path.dirname(exe))
                    != os.path.normcase(os.path.abspath(home))):
        return None
    return exe


# ------------------------------------------------------------------ network

def _check_url(url):
    """Require an https:// URL for update metadata and downloads."""
    parsed = urllib.parse.urlsplit(str(url or ""))
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise UpdateError(f"Refusing non-HTTPS update URL: {url!r}")
    return url


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse any redirect that leaves https://."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        _check_url(target)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(req, timeout=30):
    """Open an HTTPS update request through netcerts without allowing
    redirects to downgrade to plain HTTP."""
    _check_url(req.full_url)
    if netcerts.urlopen is not _DEFAULT_URLOPEN:
        r = netcerts.urlopen(req, timeout=timeout)
        final = getattr(r, "geturl", None)
        if callable(final):
            try:
                _check_url(final())
            except UpdateError:
                if hasattr(r, "close"):
                    r.close()
                raise
        return r

    def open_https(ctx):
        opener = urllib.request.build_opener(
            _NoDowngradeRedirect(),
            urllib.request.HTTPSHandler(context=ctx),
        )
        return opener.open(req, timeout=timeout)

    return netcerts.verified(open_https)


def _unlink_quiet(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _get(url, timeout=30, max_bytes=MAX_META_BYTES):
    req = urllib.request.Request(_check_url(url), headers=_UA)
    chunks = []
    total = 0
    with _open(req, timeout=timeout) as r:
        while True:
            chunk = r.read(min(64 * 1024, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise UpdateError(
                    f"Response exceeded the {max_bytes // (1024 * 1024)} MB limit.")
            chunks.append(chunk)
    return b"".join(chunks)


def _why(e):
    """A reason a user can act on, for whatever stopped the request."""
    reason = e.reason if isinstance(e, urllib.error.URLError) else e
    if isinstance(reason, ssl.SSLError):
        return ("Could not verify GitHub's certificate, so nothing was "
                f"downloaded. Update from {RELEASES_PAGE} instead.\n\n{reason}")
    return f"Could not reach GitHub: {e}"


def fetch_latest(timeout=15):
    """The latest published release, or None if the repo has none yet.

    A repo with no releases answers 404, which is not a failure - it is
    just nothing to offer, and must not be reported as unreachable.
    """
    try:
        return json.loads(_get(LATEST_URL, timeout))
    except UpdateError:
        raise
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise UpdateError(f"GitHub returned HTTP {e.code}.") from e
    except Exception as e:
        raise UpdateError(_why(e)) from e


def available_update():
    """(version, release) if a newer release exists, else (None, None)."""
    rel = fetch_latest()
    if not rel:
        return (None, None)
    tag = rel.get("tag_name") or rel.get("name") or ""
    return (tag, rel) if is_newer(tag) else (None, None)


def verified_sums(release, key=None):
    """The release's SHA256SUMS as text, once its signature checks out.

    The signature covers the exact bytes published, so the text is only
    decoded after it has been verified - never re-encoded and checked.
    """
    urls = {a.get("name"): a.get("browser_download_url")
            for a in release.get("assets", [])}
    if not urls.get(SUMS_ASSET) or not urls.get(SIG_ASSET):
        raise UpdateError(
            f"That release publishes no signed {SUMS_ASSET}, so it cannot "
            "be verified. Refusing to install it.")
    try:
        sums = _get(urls[SUMS_ASSET])
        sig = _get(urls[SIG_ASSET])
    except UpdateError:
        raise
    except Exception as e:
        raise UpdateError(_why(e)) from e
    if not sigcheck.verify(key or RELEASE_KEY, sums, sig):
        raise UpdateError(
            f"That release's {SUMS_ASSET} is not signed by StreamSync's "
            "release key, so nothing in it can be trusted. Refusing to "
            "install it.")
    return sums.decode("utf-8", "replace")


def download_verified(asset, release, dest_dir, progress=None,
                      current=__version__, max_bytes=MAX_DOWNLOAD_BYTES):
    """Download the asset and check it against the release's signed
    SHA256SUMS, refusing downgrades or version mismatches."""
    name = asset["name"]
    ver = asset_version(name)
    if ver is None:
        raise UpdateError(
            f"Could not read a version from {name}, so this download cannot "
            "be checked for a downgrade. Refusing to install it.")
    tag = (release or {}).get("tag_name") or (release or {}).get("name") or ""
    if tag and parse_version(ver) != parse_version(tag):
        raise UpdateError(
            f"That release is tagged {tag}, but its file is for version "
            f"{ver}. Refusing to install it.")
    if current is not None and not is_newer(ver, current):
        raise UpdateError(
            f"That download is version {ver}, which is not newer than "
            f"StreamSync {current}. Refusing to downgrade.")

    want = expected_sha256(verified_sums(release), name)
    if want is None:
        raise UpdateError(
            f"That release publishes no {SUMS_ASSET} entry for {name}, so the "
            "download cannot be verified. Refusing to install it.")

    url = _check_url(asset.get("browser_download_url"))
    total = asset.get("size") or 0
    if isinstance(total, (int, float)) and total > max_bytes:
        raise UpdateError(
            f"Refusing to download {name}: reported size exceeds "
            f"{max_bytes // (1024 * 1024)} MB.")

    path = os.path.join(dest_dir, name)
    digest = hashlib.sha256()
    done = 0
    req = urllib.request.Request(url, headers=_UA)
    try:
        with _open(req, timeout=60) as r, open(path, "wb") as f:
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                done += len(chunk)
                if done > max_bytes:
                    raise UpdateError(
                        f"Download of {name} exceeded the "
                        f"{max_bytes // (1024 * 1024)} MB limit.")
                f.write(chunk)
                digest.update(chunk)
                if progress:
                    progress(done, total)
    except UpdateError:
        _unlink_quiet(path)
        raise
    except (OSError, http.client.HTTPException) as e:
        _unlink_quiet(path)
        raise UpdateError(_why(e)) from e
    except BaseException:
        _unlink_quiet(path)
        raise

    got = digest.hexdigest()
    if got != want:
        _unlink_quiet(path)
        raise UpdateError(
            f"Checksum mismatch for {name} - expected {want[:12]}..., "
            f"got {got[:12]}.... The download was not installed.")
    return path


# ------------------------------------------------------------------ install

# Runs after we exit, so nothing swaps a bundle that is still open. Keeps
# the old app until the new one is in place, and puts it back if not.
# It deletes itself first: sh reads on from the file it already has open,
# so every way out of it - swapped, put back or failed - leaves nothing in
# the temp folder, where each update left one before (sweep_downloads
# clears those).
# The app quits as soon as it has started this, but a close that hangs
# lasts until the user ends the app by hand. That is waited for - ten
# minutes, not thirty seconds: given up on, the update the user asked for
# never happened and nothing said so. If the app is still there after
# that, the staged copy goes too, so nothing half-done is left beside it.
# Every other way out opens an app, because the user's has just closed for
# this: the new one, or the old one where it was (keep_old). The old one is
# kept until macOS has opened the new one, which it refuses outright when,
# say, the new version needs a newer macOS. `open` can fail for a moment just
# after a quit, so it is asked twice, and it reports an app that is only slow
# to answer as failed, so one that is running counts as opened. An earlier
# .old that cannot be deleted (another user's) is left, and not an obstacle.
SWAP_TRIES = 3000            # x 0.2 s
_SWAP = r"""#!/bin/sh
rm -f -- "$0"
PID="$1"; APP="$2"; NEW="$3"; TRIES="${4:-3000}"; OLD="$APP.old"
i=0
while kill -0 "$PID" 2>/dev/null && [ $i -lt "$TRIES" ]; do
    sleep 0.2
    i=$((i + 1))
done
if kill -0 "$PID" 2>/dev/null; then
    rm -rf -- "$NEW"
    exit 1
fi
launch() {
    open -a "$APP" && return 0
    sleep 2
    open -a "$APP"
}
keep_old() {
    rm -rf -- "$NEW"
    launch
    exit 1
}
opens() {
    launch || ps -axww -o comm= | grep -F -q -- "/${APP##*/}/Contents/MacOS/"
}
rm -rf -- "$OLD"
[ ! -e "$OLD" ] || OLD="$OLD.$$"
mv -- "$APP" "$OLD" || keep_old
if ! mv -- "$NEW" "$APP"; then
    mv -- "$OLD" "$APP"
    keep_old
fi
if opens; then
    rm -rf -- "$OLD"
    exit 0
fi
mv -- "$APP" "$NEW" && mv -- "$OLD" "$APP"
keep_old
"""


def signing_team(app_path):
    """The Team ID an .app is signed by, or None if it is unsigned."""
    try:
        r = subprocess.run(["/usr/bin/codesign", "-dv", "--verbose=4", app_path],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    # codesign writes its report to stderr.
    for line in (r.stderr or "").splitlines():
        if line.startswith("TeamIdentifier="):
            team = line.split("=", 1)[1].strip()
            return None if team in ("", "not set") else team
    return None


def verify_signature(app_path, team_id=TEAM_ID):
    """Refuse anything not intact and signed by our own Developer ID.

    Replaces stripping the quarantine flag, which is what this used to do:
    that told macOS to stop checking, where this checks properly. The
    quarantine flag can stay on the bundle - a valid Developer ID
    signature satisfies Gatekeeper on its own.

    Verified in a single /usr/bin/codesign call pinning Apple's trust
    anchor, the Developer ID Application certificate OIDs, and our team
    ID, so an ad-hoc or self-signed binary cannot spoof TeamIdentifier.
    """
    req = (
        'anchor apple generic and '
        'certificate 1[field.1.2.840.113635.100.6.2.6] and '
        'certificate leaf[field.1.2.840.113635.100.6.1.13] and '
        f'certificate leaf[subject.OU] = "{team_id}"'
    )
    try:
        r = subprocess.run(
            ["/usr/bin/codesign", "--verify", "--strict", "--deep",
             "--verbose=2", f"-R={req}", app_path],
            capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.SubprocessError) as e:
        raise UpdateError(f"Could not run codesign: {e}") from e
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or "").strip().splitlines()
        if detail and "failed to satisfy" in "\n".join(detail).lower():
            team = signing_team(app_path)
            if team != team_id:
                raise UpdateError(
                    f"The downloaded app is signed by {team or 'nobody'}, not "
                    f"by our Developer ID ({team_id}). Refusing to install it.")
        raise UpdateError(
            "The downloaded app's signature is not a valid Developer ID "
            f"signature from {team_id}, so it was not installed."
            + (f"\n\n{detail[-1]}" if detail else ""))
    return True


# Slower than this to load is a slow Mac, not a broken app (streamsync.py
# answers for itself well before it).
STARTS_WITHIN = 120


def _fresh_env():
    """The environment for the version about to replace this one: without
    what PyInstaller told this one about its own files."""
    env = {k: v for k, v in os.environ.items() if k not in ("TCL_LIBRARY", "TK_LIBRARY")}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def verify_starts(app_path):
    """Refuse a version that does not load on this Mac (streamsync.py
    --starts), while the one installed is still in place and open. The
    Windows installer asks its new version the same."""
    exe = os.path.join(app_path, "Contents", "MacOS", "StreamSync")
    try:
        r = subprocess.run([exe, "--starts"], capture_output=True, text=True,
                           timeout=STARTS_WITHIN, env=_fresh_env())
    except subprocess.TimeoutExpired:
        return
    except OSError as e:
        raise UpdateError(f"The new version could not be run on this Mac.\n\n{e}") from e
    if r.returncode:
        raise UpdateError("The new version does not start on this Mac, so it was not installed.")


def _tool_said(e):
    """The last line a failed tool printed, or how it failed to start."""
    if isinstance(e, subprocess.CalledProcessError):
        lines = (e.stderr or e.stdout or "").strip().splitlines()
        if lines:
            return lines[-1]
        return f"{e.cmd[0]} exited with status {e.returncode}"
    return str(e)


def _attach(dmg_path, mount):
    """Mount the disk image read-only at `mount`, hidden from Finder.

    hdiutil first, then `diskutil image attach`. macOS 27 marks the
    hdiutil attach and detach forms used here as deprecated in favour of
    diskutil image, which older macOS does not have. If Apple removes
    them, every Mac update would otherwise stop at this step - and an app
    that cannot update cannot be updated out of it.
    """
    try:
        subprocess.run(["/usr/bin/hdiutil", "attach", dmg_path, "-mountpoint",
                        mount, "-nobrowse", "-readonly"],
                       check=True, capture_output=True, text=True, timeout=120)
        return
    except (OSError, subprocess.SubprocessError) as e:
        first = e
    try:
        subprocess.run(["/usr/sbin/diskutil", "image", "attach", "--readOnly",
                        "--mountOptions", "nobrowse", "--mountPoint", mount,
                        dmg_path],
                       check=True, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        # hdiutil's reason, unless hdiutil is not there at all
        why = _tool_said(e if isinstance(first, OSError) else first)
        raise UpdateError(
            f"The disk image could not be opened.\n\n{why}") from e


def _detach(mount):
    """Unmount the disk image, by whichever tool still works, and remove
    the mount folder - only once it is empty, so never a mounted one."""
    for cmd in (["/usr/bin/hdiutil", "detach", mount],
                ["/usr/sbin/diskutil", "eject", mount]):
        try:
            if subprocess.run(cmd, capture_output=True,
                              text=True, timeout=60).returncode == 0:
                break
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        os.rmdir(mount)
    except OSError:
        pass


def staged_path(app_path):
    """Where the new version waits beside the installed one: StreamSync.new.app.
    A folder that does not end in .app is no app to PyInstaller's launcher, which
    then looks for Python in the wrong place: as StreamSync.app.new every version
    failed verify_starts, the good ones too."""
    stem, ext = os.path.splitext(app_path)
    return stem + ".new" + ext


def stage(dmg_path, app_path, log=print, expected_version=None):
    """Copy the new bundle out of the disk image, beside the installed one.

    Nothing here touches the running app: on any failure the installed
    copy is exactly as it was.
    """
    mount = tempfile.mkdtemp(prefix="streamsync-update-")
    log("Mounting the disk image...")
    try:
        _attach(dmg_path, mount)
    except UpdateError:
        _detach(mount)       # in case it half-attached; removes the folder
        raise
    staged = staged_path(app_path)
    try:
        src = os.path.join(mount, "StreamSync.app")
        if not os.path.isdir(src):
            raise UpdateError("The disk image does not contain StreamSync.app.")
        for left in (staged, app_path + ".new"):      # (its name up to 2.0.11)
            shutil.rmtree(left, ignore_errors=True)
        log("Copying the new version into place...")
        try:
            subprocess.run(["/usr/bin/ditto", src, staged], check=True,
                           capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.SubprocessError) as e:
            shutil.rmtree(staged, ignore_errors=True)
            raise UpdateError(
                f"Could not copy the new version into place.\n\n{_tool_said(e)}"
            ) from e
    finally:
        _detach(mount)

    if not os.path.isdir(staged):
        shutil.rmtree(staged, ignore_errors=True)
        raise UpdateError("The new version could not be copied out.")

    log("Checking the signature...")
    try:
        verify_signature(staged)
    except UpdateError:
        # Never leave an unverified bundle sitting next to the real one.
        shutil.rmtree(staged, ignore_errors=True)
        raise

    if expected_version is None:
        expected_version = asset_version(os.path.basename(str(dmg_path)))
    if expected_version is not None:
        plist_path = os.path.join(staged, "Contents", "Info.plist")
        try:
            with open(plist_path, "rb") as f:
                info = plistlib.load(f)
        except (OSError, plistlib.InvalidFileException, ValueError) as e:
            shutil.rmtree(staged, ignore_errors=True)
            raise UpdateError(
                f"Could not read the new app's Info.plist: {e}") from e
        if not isinstance(info, dict):
            shutil.rmtree(staged, ignore_errors=True)
            raise UpdateError(
                "The new app's Info.plist is malformed (expected a dictionary).")
        bundle_ver = info.get("CFBundleShortVersionString")
        if (not isinstance(bundle_ver, str) or not bundle_ver
                or parse_version(bundle_ver) != parse_version(expected_version)):
            shutil.rmtree(staged, ignore_errors=True)
            raise UpdateError(
                f"The downloaded app reports version {bundle_ver or 'unknown'}, "
                f"expected {expected_version}. Refusing to install it.")

    log("Checking that it starts...")
    try:
        verify_starts(staged)
    except UpdateError:
        shutil.rmtree(staged, ignore_errors=True)
        raise
    return staged


def _bundle_version(app_path):
    """The version an .app says it is, or None."""
    try:
        with open(os.path.join(app_path, "Contents", "Info.plist"), "rb") as f:
            return plistlib.load(f).get("CFBundleShortVersionString")
    except Exception:                # only for the note: no reason to stop
        return None


def swap_and_relaunch(app_path, staged, tries=SWAP_TRIES):
    """Hand the swap to a detached helper and tell the caller to quit."""
    fd, script = tempfile.mkstemp(prefix="streamsync-swap-", suffix=".sh")
    with os.fdopen(fd, "w") as f:
        f.write(_SWAP)
    os.chmod(script, 0o755)
    subprocess.Popen(["/bin/sh", script, str(os.getpid()), app_path, staged, str(int(tries))],
                     start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    note_update(_bundle_version(staged))


# The installer's own switches: no wizard and no prompts, no reboot, and
# /relaunch=1 tells installer/StreamSync.iss to start StreamSync again when
# it is done, the old version if the new one did not go in.
SETUP_ARGS = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/relaunch=1"]
# What the installer did, step by step: the only record of why one failed.
SETUP_LOG = os.path.join(os.path.expanduser("~"), ".streamsync", "update-install.log")
# The line in it that means the installer is under way, and will open
# StreamSync again however it ends (InitializeSetup in StreamSync.iss).
# Until then it can still be stopped - by an antivirus, or for want of room
# to unpack itself - with nothing to say so but this app, which therefore
# stays open for it, this long at most. With no log to read, a second.
SETUP_READY = "This installer opens StreamSync again"
SETUP_SETTLES = 15.0
SETUP_SETTLES_UNSEEN = 1.0


def _setup_log_arg(path=None):
    """The switch that keeps the installer's log, or none: an installer that
    cannot write the log it was asked for refuses to install."""
    path = path or SETUP_LOG
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w"):
            pass
    except OSError:
        return []
    return [f"/LOG={path}"]


def _setup_ready(log_arg):
    try:
        with open(log_arg[0].split("=", 1)[1], encoding="utf-8", errors="replace") as f:
            return SETUP_READY in f.read()
    except (OSError, IndexError):
        return False


def install_and_relaunch_windows(setup_path):
    """Start the verified installer, detached, and tell the caller to quit.

    The installer writes into the same per-user folder, closing this app
    first if it is still open (CloseApplications=force), and starts the
    new version when it is done. The caller quits through its normal
    close straight after, so its settings are saved before the files are
    replaced. A file the app downloaded itself carries no mark of the web,
    so SmartScreen does not stop the installer the way it may stop a
    first install from the browser.

    Raises UpdateError, with the app still open, if the installer cannot
    be started or stops before it is under way (SETUP_READY). After that
    the installer answers for the app: it starts StreamSync again however
    it ends.
    """
    detached = 0x00000008 | 0x00000200   # DETACHED_PROCESS | NEW_PROCESS_GROUP
    # Before the installer starts: it can have closed the app a moment later.
    note_update(asset_version(os.path.basename(setup_path)))
    log_arg = _setup_log_arg()
    try:
        setup = subprocess.Popen([setup_path] + SETUP_ARGS + log_arg, env=_fresh_env(),
                                 creationflags=detached, close_fds=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        _unlink_quiet(UPDATE_NOTE)
        raise UpdateError(f"Windows could not start the installer.\n\n{e}") from e
    until = time.monotonic() + (SETUP_SETTLES if log_arg else SETUP_SETTLES_UNSEEN)
    while time.monotonic() < until and not _setup_ready(log_arg):
        if setup.poll():
            _unlink_quiet(UPDATE_NOTE)
            raise UpdateError("The installer stopped as soon as it started "
                              f"(exit code {setup.returncode}).")
        time.sleep(0.05)


# ------------------------------------------------------ did it go in?

# The app closes for its update, so whether it worked is only known to the
# next one that opens: it is the version the note names, or it is not.
UPDATE_NOTE = os.path.join(os.path.expanduser("~"), ".streamsync", "updating.json")


def note_update(version, path=None):
    """Write down the version the app is about to close for. Only a note:
    an update never fails for want of it."""
    path = path or UPDATE_NOTE
    if not version:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"from": __version__, "to": str(version)}, f)
    except OSError:
        pass


def finished_update(path=None, current=__version__):
    """(version, went_in) for the update the app last closed for, or None if it
    closed for none. The note goes as it is read, so this answers once."""
    path = path or UPDATE_NOTE
    try:
        with open(path, encoding="utf-8") as f:
            version = json.load(f)["to"]
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        version = None               # damaged: no telling, so nothing is said
    _unlink_quiet(path)
    if not isinstance(version, str) or not version:
        return None
    return version, not is_newer(version, current)


# ------------------------------------------------------------ old downloads

# Each update downloads into a folder of its own in the temp folder
# (ui/update.py). Windows' installer runs from that folder after the app
# has quit, so the app cannot remove it then, and nothing else ever did:
# every update on the PC left its 44 MB installer behind. The Mac removes
# its disk image as it installs, but leaves the folder of an update that
# never got that far. So each launch clears them all away - and the Mac's
# swap scripts (_SWAP), one of which every update left there until the
# script learned to delete itself.
DOWNLOAD_PREFIX = "streamsync-dl-"
SWAP_PREFIX, SWAP_SUFFIX = "streamsync-swap-", ".sh"
# A launch that an update started begins while that update's installer
# is still running - it starts the new version, then finishes - and
# Windows will not delete a program while it runs. So a folder that will
# not go is tried again every SWEEP_EVERY seconds, SWEEP_TRIES times in
# all (about a minute), and after that is left for the next launch.
SWEEP_EVERY = 2.0
SWEEP_TRIES = 30


def _is_link(path):
    """A symlink, or on Windows a junction: never followed into and never
    removed, wherever it points. Path.is_junction is Python 3.12's; before
    it, shutil.rmtree already refuses a junction as it does a symlink."""
    if os.path.islink(path):
        return True
    is_junction = getattr(Path(path), "is_junction", None)
    return bool(is_junction and is_junction())


def _folder_bytes(path):
    """How many bytes the files in a folder hold, links not followed."""
    total, folders = 0, [path]
    while folders:
        try:
            with os.scandir(folders.pop()) as entries:
                for entry in entries:
                    if _is_link(entry.path):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        folders.append(entry.path)
                    else:
                        total += entry.stat(follow_symlinks=False).st_size
        except OSError:
            pass               # only for the log line: a guess will do
    return total


def old_downloads(root=None):
    """The update download folders directly in the temp folder (or in
    `root`) right now: real folders named streamsync-dl-*, and nothing
    else - not the Mac's streamsync-update-* mount folders, one of which
    may be in use, nor any other file, folder or link there."""
    found = []
    with os.scandir(root or tempfile.gettempdir()) as entries:
        for entry in entries:
            if (entry.name.startswith(DOWNLOAD_PREFIX)
                    and not _is_link(entry.path)
                    and entry.is_dir(follow_symlinks=False)):
                found.append(entry.path)
    return sorted(found)


def old_swap_scripts(root=None):
    """The Mac's update swap scripts directly in the temp folder (or in
    `root`): plain files named streamsync-swap-*.sh - not a folder or a
    link of that name."""
    found = []
    with os.scandir(root or tempfile.gettempdir()) as entries:
        for entry in entries:
            if (entry.name.startswith(SWAP_PREFIX) and entry.name.endswith(SWAP_SUFFIX)
                    and entry.is_file(follow_symlinks=False)):
                found.append(entry.path)
    return sorted(found)


def sweep_downloads(root=None, tries=SWEEP_TRIES, every=SWEEP_EVERY,
                    remove=shutil.rmtree, sleep=time.sleep):
    """Remove the update downloads in the temp folder (or in `root`), and
    the Mac's swap scripts left there.

    Only the folders that are there as it starts are ever removed. An
    update this same launch downloads while it is still trying again gets
    a folder of its own, made later, and that one is never touched.
    Swap scripts are removed once, first: nothing holds one, and a script
    still running reads on from the file it has open. Returns (removed,
    size, left): the folders and scripts removed, how many bytes they
    held, and those still there after the last try.
    """
    # Fixed here, once: a folder that appears after this is never looked at.
    pending = {path: _folder_bytes(path) for path in old_downloads(root)}
    removed, size, stuck = [], 0, []
    for path in old_swap_scripts(root):
        try:
            held = os.lstat(path).st_size
            os.unlink(path)
        except FileNotFoundError:
            continue             # gone already: not ours to count
        except OSError:
            stuck.append(path)
            continue
        removed.append(path)
        size += held
    for attempt in range(tries):
        if attempt:
            sleep(every)
        for path in list(pending):
            # Looked at again on every try: one that has become a link
            # since is left alone, and one that has gone is not ours to count.
            if _is_link(path) or not os.path.isdir(path):
                del pending[path]
                continue
            try:
                remove(path)
            except OSError:
                pass           # Windows: its installer is still running
            if not os.path.lexists(path):
                removed.append(path)
                size += pending.pop(path)
        if not pending:
            break
    return removed, size, sorted(stuck + list(pending))


def _downloads(paths):
    """What `paths` are, in a few words: '2 old update downloads', '1 old
    swap script', or both."""
    scripts = sum(1 for p in paths if os.path.basename(p).startswith(SWAP_PREFIX))
    folders = len(paths) - scripts
    said = []
    if folders:
        said.append(f"{folders} old update download{'' if folders == 1 else 's'}")
    if scripts:
        said.append(f"{scripts} old swap script{'' if scripts == 1 else 's'}")
    return " and ".join(said)


def start_sweep(log, **kw):
    """sweep_downloads(**kw) on a daemon thread, which says what it did
    through `log`: one line if it removed anything, one if some would not
    go, and nothing when there was nothing to do. It never holds up
    startup, the window or quitting - a quit just ends it, and the next
    launch tries again - and whatever it raises is logged, not raised."""
    def work():
        try:
            removed, size, left = sweep_downloads(**kw)
        except Exception as e:
            log(f"could not clear old update downloads: {e!r}")
            return
        if removed:
            # a script's few hundred bytes are not worth a size of their own
            downloads = any(not os.path.basename(p).startswith(SWAP_PREFIX)
                            for p in removed)
            log(f"removed {_downloads(removed)}"
                + (f" ({size / (1 << 20):.0f} MB)" if downloads else ""))
        if left:
            log(f"could not remove {_downloads(left)}; the next launch "
                "tries again")

    thread = threading.Thread(target=work, name="update-sweep", daemon=True)
    thread.start()
    return thread
