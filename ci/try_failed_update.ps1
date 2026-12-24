# An in-app update that fails must leave the installed version working, and
# open it again: the app has just closed itself for it. Tried on a real
# install, with the installer that made it:
#
#   pwsh ci/try_failed_update.ps1 -Setup .\StreamSync-...-setup.exe -Dir "$env:LOCALAPPDATA\Programs\StreamSync"
#
# First an update that cannot finish, because another program holds one of
# the files it has to write; then one that cannot replace StreamSync.exe
# until it has tried for a few seconds.
param(
    [Parameter(Mandatory)] [string] $Setup,
    [Parameter(Mandatory)] [string] $Dir
)
$ErrorActionPreference = 'Stop'
$exe = Join-Path $Dir 'StreamSync.exe'

function Update-InApp([scriptblock] $Meanwhile = {}) {
    $p = Start-Process $Setup -PassThru -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES',
           '/NORESTART', '/relaunch=1'
    & $Meanwhile
    # not -Wait, which would also wait for the StreamSync the installer opens
    if (-not $p.WaitForExit(300000)) { $p.Kill(); throw 'the installer is still running after 5 minutes' }
    $p.ExitCode
}

# The StreamSync the installer opened, waited for and then closed.
function Close-Reopened($after) {
    for ($i = 0; $i -lt 40; $i++) {
        $open = @(Get-Process StreamSync -ErrorAction SilentlyContinue | Where-Object Path -eq $exe)
        if ($open) { $open | Stop-Process -Force; $open | Wait-Process -ErrorAction SilentlyContinue; return }
        Start-Sleep -Milliseconds 250
    }
    throw "StreamSync was not opened again after $after"
}

function Assert-Starts($after) {
    $p = Start-Process $exe -ArgumentList '--starts' -PassThru
    if (-not $p.WaitForExit(90000)) { $p.Kill(); throw "StreamSync.exe hangs after $after" }
    if ($p.ExitCode -ne 0) { throw "StreamSync.exe does not start after $after (exit $($p.ExitCode))" }
}

# not a .dll or .exe: the installer closes whoever holds one of those
$held = Get-ChildItem $Dir -Recurse -Filter '_ssl.pyd' | Select-Object -First 1
if (-not $held) { throw "no _ssl.pyd in $Dir to hold" }
$hold = [IO.File]::Open($held.FullName, 'Open', 'Read', 'None')
try { $code = Update-InApp } finally { $hold.Dispose() }
if ($code -eq 0) { throw 'the update went through with one of its files held' }
Close-Reopened 'a failed update'
Assert-Starts 'a failed update'

# another version's libraries, which an update clears away once it is in
$old = Join-Path $Dir '_internal'
New-Item -ItemType Directory -Force $old | Out-Null
Set-Content (Join-Path $old 'old.txt') 'from another version'
Set-ItemProperty $exe IsReadOnly $true
$code = Update-InApp {
    # The new version is asked if it starts, and then the tries begin, for
    # ten seconds. The flag goes three seconds into them.
    for ($i = 0; $i -lt 2400 -and -not (Get-Process StreamSync.new -ErrorAction SilentlyContinue); $i++) {
        Start-Sleep -Milliseconds 50
    }
    Get-Process StreamSync.new -ErrorAction SilentlyContinue | Wait-Process -Timeout 100
    Start-Sleep 3
    Set-ItemProperty $exe IsReadOnly $false
}
if ($code -ne 0) { throw "the update that had to try again exited $code" }
Close-Reopened 'an update'
Assert-Starts 'an update'
$left = @(Get-ChildItem $Dir -Filter '_internal*').Count, (Test-Path (Join-Path $Dir 'StreamSync.new.exe'))
if ($left[0] -ne 1 -or $left[1] -or (Test-Path $old)) {
    throw "an update left $($left[0]) library folders, StreamSync.new.exe: $($left[1])"
}
"A failed update left the installed version working and opened it again; the next one went in."
