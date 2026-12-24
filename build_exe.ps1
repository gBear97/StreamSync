# Build a standalone StreamSync.exe (no Python needed to run it).
# Output: dist\StreamSync\StreamSync.exe
# VLC must still be installed on the machine that runs the exe.

# constraints.txt: the exact versions CI and the releases are built with.
python -m pip install --disable-pip-version-check -r requirements.txt -c constraints.txt pyinstaller
if (-not $?) { exit 1 }

# The libraries go in a folder named for this build, not PyInstaller's
# plain _internal. The exe knows the name, so a new version can be copied
# in beside the one installed and take over only once all of it is there
# (installer\StreamSync.iss).
$version = python -c "from version import __version__; print(__version__)"
if (-not $?) { exit 1 }
$contents = "_internal-$version-$([DateTime]::UtcNow.ToString('yyyyMMddHHmmss'))"

# invoked as a module: pip's user-install Scripts dir may not be on PATH.
# certifi is collected explicitly: netcerts imports it lazily, so
# PyInstaller's import scan does not see its cacert.pem otherwise.
python -m PyInstaller --noconfirm --windowed --name StreamSync `
    --contents-directory $contents `
    --collect-all imageio_ffmpeg `
    --collect-all soundcard `
    --collect-all certifi `
    --hidden-import certifi `
    --hidden-import websockets.asyncio.server `
    streamsync.py
if (-not $?) { exit 1 }

Write-Output "Built: $(Resolve-Path dist\StreamSync\StreamSync.exe)"
