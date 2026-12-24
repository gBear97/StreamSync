# StreamSync

Watch a live stream for the streamer's commentary audio, while your own
high-res copy of the film plays the picture - kept in sync.

StreamSync listens to a few seconds of your system audio (the stream's
sound, commentary and all), finds that exact moment in your local file,
and seeks VLC to it - compensating for the seconds the search itself
takes. The stream can stay **minimized**; only its audio needs to play.
It runs on Windows and macOS, with the same window and the same controls
on both.

**[Download StreamSync](https://gbear97.github.io/StreamSync/)** - the
page offers the file for your computer. Or pick it from the
[latest release](https://github.com/gBear97/StreamSync/releases/latest):
**Windows**, **macOS (Apple Silicon)** or **macOS (Intel)**. Not sure which
Mac you have? **Apple menu > About This Mac** says *Chip: Apple M1* (or
M2, M3 and so on) on Apple Silicon, and *Processor: ... Intel ...* on an
Intel Mac. See [Install](#install).

## What's new in 2.0

- **One app for both systems, in a new dark design.** Windows and the Mac
  share the same main window, Settings, Watch party and Update screens.
  A first-run screen walks you through opening the film; once a film is
  open, the main window shows the sync state, the player and fine-tune.
- **Windows ships as an installer.** The download is a per-user setup
  `.exe`: no admin prompt, and the app can then update itself.
- **Signed updates.** Every release's checksum list is signed, and both
  apps refuse an update unless that list's signature checks out and the
  download matches its checksum on the list. An update is offered in its
  own window, with progress and a Cancel button.
- **The film window works the same on the Mac as on Windows:**
  double-click for fullscreen, right-click (or Control-click) for a menu,
  scroll for volume, and a control bar in fullscreen.

### Removed in 2.0

- **Video sync** (screen capture, capture region, facecam ignore zones,
  mirror toggle). Syncing is audio-only. The Mac no longer asks for
  Screen Recording permission.
- **The ±2 s nudge buttons** and **F11**. Fine-tune now steps by a frame
  and by 0.5 s; **F** toggles fullscreen.
- **The Search ± box** beside the position hint. A sync with a hint always
  searches 2 minutes either side of it, 1.x's default; a different width
  set in 1.x is not kept.
- **Global hotkeys** on Windows (Ctrl+Alt+S and friends) and the Mac's
  menu shortcuts (Command-S, Command-R, Command-P). The app's keys work
  while one of its windows has the keyboard - see [Keys](#keys).
- **The Windows zip.** Releases carry the setup `.exe` instead. A copy
  unzipped from a 1.x release cannot update itself - see
  [Updating](#updating).

## Requirements

- Windows (64-bit), or macOS 14 (Sonoma) or later on Apple Silicon or
  Intel
- VLC installed (64-bit on Windows). The first-run check offers to
  install it.
- Nothing else. On the Mac, StreamSync hears the stream through macOS's
  own audio tap (macOS 14.2 or later; on 14.0-14.1, BlackHole - see
  [macOS setup](#macos-setup))

## Install

**Windows**: from the [latest release](https://github.com/gBear97/StreamSync/releases/latest),
download **Windows - StreamSync &lt;version&gt; installer** (the file
`StreamSync-<version>-windows-x64-<commit>-setup.exe`) and run it. It
installs for your user only, into
`%LOCALAPPDATA%\Programs\StreamSync`, without an admin prompt, and adds
StreamSync to the Start menu (a desktop icon is optional). The folder
cannot be changed: it is the one place the app's updater replaces.

The installer is not code-signed, so the first install from the browser
may show SmartScreen's "Windows protected your PC": **More info > Run
anyway**. To uninstall, use Windows' **Settings > Apps** like any other
program.

**macOS** (14 Sonoma or later): from the
[latest release](https://github.com/gBear97/StreamSync/releases/latest),
download **macOS (Apple Silicon)** for a Mac with an Apple M-series chip,
or **macOS (Intel)** for an Intel Mac. **Apple menu > About This Mac**
says which: *Chip: Apple M1* (or M2, M3 and so on) is Apple Silicon,
*Processor: ... Intel ...* is Intel. (The files are the `.dmg`s with
`arm64` and `x86_64` in their names.) Open it, and drag StreamSync.app
into your Applications folder. Releases are signed and notarized, so the
app just opens. On the first launch the first-run check offers to install
VLC if it is missing,
and on the first sync macOS asks once whether StreamSync may record this
computer's audio - nothing else to install or route;
[MAC_FIRST_RUN.md](MAC_FIRST_RUN.md) walks through it step by step.

### First-run check

On startup StreamSync verifies its dependencies: VLC (64-bit), the
bundled ffmpeg, that the Mac can record its own sound (macOS 14.2+), and
- when running from source - the Python packages. If everything is present the check is invisible. If
something is missing, a fix-it dialog appears with one-click installs:

- **VLC** on Windows - installs through **winget**, Windows' built-in
  package manager: the download is hash-verified by Microsoft's
  repository and the installer is VideoLAN's own signed one. Windows
  shows a normal admin (UAC) prompt during install. If winget isn't
  available, a button opens the official videolan.org download page
  instead, and the dialog re-checks automatically once you've installed
  it.
- **VLC** on the Mac - through Homebrew if you have it, otherwise the
  videolan.org button.
- **Python packages** (source only) - runs pip for you and re-checks.

Each fix shows its progress in the dialog and confirms when done; the
**Start StreamSync** button unlocks once VLC, ffmpeg and the packages
pass. On the Mac the check also says whether StreamSync can hear the
Mac's own sound; that never holds it back, and on macOS older than 14.2
it points to BlackHole (see [macOS setup](#macos-setup)).

## Updating

StreamSync checks GitHub for a newer release when it starts (turn that
off under **Settings > Updates**), and **Settings > Updates > Check now**
asks on demand. When something newer exists, an Update window offers it,
with a link to what's new. **Install and restart** downloads it with a
progress bar and a **Cancel** button, then:

1. checks that the release's `SHA256SUMS` carries a valid signature by
   StreamSync's release key (`SHA256SUMS.sig`; the public key is built
   into the app);
2. checks the download against its line in those signed checksums;
3. on the Mac, also checks that the new app's code signature is intact
   and issued to StreamSync's own Developer ID team.

If any check fails, nothing is installed and your copy is left exactly as
it was; the window says why and offers the download page. Once
everything checks out:

- **Windows** runs the downloaded installer silently. It closes
  StreamSync, replaces the installed copy and starts the new version.
- **macOS** copies the new app beside the old one, quits, swaps them,
  and relaunches. If the swap fails, the old app is put back.

Settings (`~/.streamsync.json` in your home folder) and the log are
outside the app's folder, so an update, a reinstall or an uninstall
leaves them alone.

### Coming from 1.x

- **Windows, from a 1.x zip**: 1.x on Windows never updated itself, and
  2.0 only updates a copy the installer put in place. So install 2.0
  once by hand: download and run the setup `.exe`, then delete the old
  unzipped StreamSync folder. Your settings are kept - they live in your
  home folder, not in that folder. From then on, updates come in-app.
  (A 2.0 copy run from anywhere other than the installer's folder offers
  the Releases page instead of installing.)
- **macOS**: 1.x offers 2.0 in-app as usual. Or download the `.dmg` and
  drag the new StreamSync.app over the old one in Applications
  (**Replace**).
- **macOS 1.0.0 and 1.0.1** cannot update themselves: those builds shipped
  without CA certificates, so their update check never reached GitHub.
  Download a newer release once by hand.

A copy running from a source checkout never replaces itself: on the Mac
it tells you to `git pull`, and on Windows it offers the Releases page.
Update a checkout with `git pull`.

## Antivirus notes

- On Windows, StreamSync downloads its own installer and runs it to
  update itself. It only runs an installer whose checksum matches the
  release's signed checksum list, but "a program fetched an exe and ran
  it" is exactly what some antivirus tools are suspicious of, so yours
  may flag or block an update. If it does, download the setup `.exe`
  from the [releases page](https://github.com/gBear97/StreamSync/releases/latest)
  and run it yourself - it updates the same installation.
- The app and its installer are unsigned PyInstaller and Inno Setup
  builds. SmartScreen may show "unknown publisher" for a first install
  from the browser: **More info > Run anyway**. An installer the app
  downloaded itself carries no mark of the web, so SmartScreen does not
  stop an in-app update.
- VLC installs go through winget (verified) or your own browser.
- Loopback audio recording uses the same standard Windows API (WASAPI)
  as OBS; it doesn't normally trigger anything.

## Quick start

1. Play the stream in your browser with its sound on. Check under
   **Settings > Listen to** that StreamSync listens to the device the
   stream plays through. (Before a film is open, the first-run screen's
   "Listening to" line says the same, and its **change** link opens that
   setting.)
2. **Open film...** - pick your local copy of the film.
3. Optionally type a rough position under **Settings > Start searching
   near** (e.g. `1:23:00`): a sync then searches 2 minutes either side of
   it instead of the whole film.
4. Hit **Sync to stream**. It takes the last ~6 s of stream audio, finds
   the moment, and starts playback there. The film's own sound is muted by
   default - the stream provides the sound. (StreamSync keeps listening
   once it has started, so after the first sync the audio is usually
   already there and a sync starts searching immediately.)
   If the match is weak it listens longer - 12 s, then 18 s - before
   giving up. Not found near a position you typed, or near where the film
   is, it searches the whole film; and if the file has several
   soundtracks (dubs, a commentary), it tries the others and stays with
   the one the stream plays. On a long film that can take a few minutes:
   **Stop** ends it and leaves the film alone. A weak result is only ever
   used for the very first sync; once the film has a position, a weak
   Resync leaves it where it is and says so, rather than throwing it
   somewhere random. A stream that runs the film about 4% faster or
   slower than your file (a 25 fps copy against a 24 fps one) can't be
   kept in step, and the sync says that.

The sync-state line under the buttons says what happened - **Synced**,
**Weak match**, **No match**, or **Moved by hand** after you seek - and
how long ago.

**Resync** searches around where the film is now first - mostly
backwards, since a pause on the stream leaves your copy ahead.

### Player

Under **Settings > Player**:

- *Built-in player* (default): the film plays in StreamSync's own film
  window. Every sync is checked once playback has restarted and any
  remainder is trimmed away - lands within ~3 ms. Fullscreen bar and
  subtitle picker included.
- *VLC app*: your normal VLC opens and StreamSync drives it remotely. Its
  remote interface only seeks on whole seconds, so StreamSync times each
  seek to fire at exactly the right instant, then checks and trims it the
  same way. Use VLC's own menus for subtitles and audio tracks in this
  mode.

### Fine-tune

The **Fine-tune** row nudges the film against the stream: **−0.5** and
**+0.5** seconds, and **−1 frame** and **+1 frame** (one of the film's
frames, 42 ms at 24 fps), with the total shown in between and **Reset**
to clear it. While playing, a nudge runs the film up to 6% fast or slow until
it has moved by exactly that much - smooth, no seek, no freeze; while
paused, it steps exactly. Nudges add up to an offset that every later
sync keeps, so a nudge is not "corrected" away.

### Line up with the sound or the picture

**Settings > Picture** sets what the film lines up with:

- *The stream's sound* (the default): the film's lips match the voices
  you hear. Best with the film muted.
- *The stream's picture*: the film matches the stream's window side by
  side. A stream's picture can run behind its own sound - by 142 ms
  on one Twitch stream, the same on every computer watching, as it
  happens before the stream reaches you - and this choice puts the film
  that much later, so its lips trail the voices you hear by as much.

How far a stream's picture runs behind is measured, not guessed: while
the stream shows the film, press **Measure** under Picture (Windows only
for now). StreamSync brings up the stream's window - the one picked
under **Settings > Stream window** - and times the film's scene cuts in
it against the stream's sound, for 20 s or, in a film of long takes, up
to a minute. Keep the window uncovered meanwhile; if it was minimized,
it is minimized again after. Each stream's figure is kept, by its
window's title (such as `somechannel - Twitch`), and shown under
Picture.

The film window has a delay of its own: the screen shows each frame a
little after the player's clock reaches it - about 13 ms on a 144 Hz
screen. On Windows, after each sync with the built-in player, StreamSync
times its own window against the film's frames and runs the clock that
much ahead; Picture shows the figure.

The grabs these timings take stay in memory, and only the results are
kept: no picture is saved or sent. The Mac does neither timing yet -
grabbing the screen there takes Screen Recording permission, which
StreamSync no longer asks for - so on a Mac the picture choice has
nothing to go by, and the film stays on the sound.

## Keep in sync automatically

Turn on **Keep in sync automatically** and StreamSync quietly re-checks
sync in the background, every 30 s by default (**Settings > Re-check
every**, 10 s at the least):

- Each check records 4 s of audio (8 s if the first look is weak) and
  scans about 45 s either side of where the film *should* be - roughly
  one second of CPU work per check, then it sleeps. Raise the interval if
  you want it even lighter.
- Between the checks it listens on: a stream's sound that slips - by a
  few hundredths of a second when its sender or your browser stumbles - is
  followed within about two seconds, so lips stay with the voices. Your
  fine-tune offset is part of where the film *should* be, so it is kept.
  (This, too, needs the film muted on Windows: see **Pause with the
  stream**, which does the same.)
- After a few checks that find nothing it looks further, up to the whole
  film now and then, for a streamer who skipped.
- If checks keep failing the same way, auto mode turns itself off and
  says why.

Following the stream's pauses is no longer part of this: that is
**Pause with the stream**, below, which listens all the time rather than
every 30 s.

## Pause with the stream

**Pause with the stream**, the switch under *Keep in sync automatically*,
pauses your copy when the stream pauses and plays it again when the
stream does, usually within a second either way. It is on by default and
starts working after your first sync.

It listens all the time: every tenth of a second it compares the
stream's last 0.6 s with your film at the one place the stream should be.
Only the film's own soundtrack decides, and the line under the switch
says what it hears:

- where the film's track is quiet, there is nothing to listen for, and
  nothing is decided (**Film is quiet here**);
- where the film has sound and the stream carries it, the film plays on
  (**Hearing the film**). If that sound slips, by a few hundredths of a
  second or by half a second, the film is moved after it;
- where the film has sound and the stream does not carry it, the film
  pauses (**Stream paused**), whatever the streamer is saying.

If your copy's soundtrack is 5.1 or 7.1 and the stream's copy of the film
sounds different from yours - another release, its music laid in a
little differently - StreamSync notices after two or three minutes of the
film and from then on also listens to your copy's centre channel on its
own, where films keep their dialogue: the part two releases usually
share. The film plays on when either matches the stream, its drift is
judged by the dialogue, and a stream that has to be found again is looked
for by the dialogue too. Where such a copy has a stretch of the film's
sound a second or two from where yours has it - narration or music laid
in at another moment, the picture on time - the film holds its place
there instead of following the sound, once it has played in step for
three minutes. For that long after the stream really stopped or jumped,
or after a sync, the film follows its sound: it may have come back on
such a stretch, and held there it would hold the wrong place. In a
replay of a movie-night VOD whose copy had
its music up to 10 s away from the file's, cue by cue, the film paused
about a fifth less often: 160-165 times in the hour instead of 202-216,
every one of them a mistake, as the stream never stopped. About 2 such
pauses a minute remain on a copy like that (2.4 in the replay, which
pauses about a fifth more often than the app did live): a soundtrack that
different is hard to follow. Once it listens to the centre, a stop the
streamer talks through can take a little longer to notice, typically a
quarter of a second, as the centre is speech, as a streamer's voice is. A copy that
sounds like yours, and a stereo or mono one, is heard exactly as before:
a replay of such a night came out the same, look for look.

When the film's sound comes back, the film plays from exactly where the
stream is, typically within half a second to a second. A streamer talking through his
pause does not count as the film coming back, even where his voice
happens to resemble the film's sound. A stream that comes back up to
about 2 s from where it stopped, or 3 s from where it would have got to -
as Twitch's player does when it rejoins after an ad - is found just as
quickly. If it comes back further away - a rejoin further off, or the
streamer jumping to another scene - StreamSync searches outward from
where it stopped, and in time the whole film, and plays from there. Press Play yourself while
the stream is paused and the film plays on; StreamSync follows again once
it hears the film on the stream, or after your next sync.

**Settings > Pause with the stream** sets how sure it has to be before it
pauses. A streamer talking over the film hides its sound from a short
listen while it is still playing, so what is weighed is how likely the
film is to be gone, listen after listen, against how likely it is to be
there under a voice. Where the stream plays the very recording you have,
the film is heard under any talk, and a miss or three is a stop. Where it
plays another copy, a run of misses counts for less, and silence between
the streamer's words where the film should be heard counts for more.
Measured on simulated streams (films under talk that ducks them, with
compression and streaming codecs):

| Rule | Notices a pause after (typical, slow cases) | False pauses a minute while the streamer talks: another copy / the same recording |
|---|---|---|
| Steady | 0.5-1.0 s; up to ~3 s | 0 to 0.1 / none |
| **Balanced** (the default) | 0.4-0.8 s; up to ~2 s | 0 to 0.4 / none |
| Fast | 0.3-0.7 s; up to ~1.2 s | 0.8 to 4 / none to 0.4 |
| Instant | 0.3-0.7 s; up to ~1 s | 3 to 8 / none to 0.4 |

The slow cases are a pause filled with other sound - a voice that never
stops for breath, music, an ad - on a stream that plays another copy.
Real streams are less tidy than simulated ones; expect the order of the
rules to hold, not each number. A stream you mute sounds the same as a
paused one, so the film pauses then too.

## See the streamer during pauses

With **Settings > Show the stream while the film is paused** on, a
pause (Pause with the stream, or you pausing yourself) brings the stream's
browser forward so you see the facecam while the streamer talks, and
tucks your film window out of the way. When the film starts again, the
browser goes back and the film comes back where it was: the same place
and size, maximized if it was, and fullscreen restored if it was
fullscreen. A film window you closed or minimized stays that way.

A pause that Pause with the stream makes brings the browser forward only
once it has lasted 2 seconds. Most of its pauses are shorter - a streamer
talking over the film for a moment, a stall in the stream - and the film
simply holds for a second and plays on, with the windows left alone. A
pause you make yourself shows the stream at once.

- **Windows**: pick the browser window under **Stream window** (Refresh
  lists open windows; *Automatic* picks a Twitch or Kick window, or the
  browser window if only one is open). The window is restored, then
  minimized again. "Piping" the stream's video into the app isn't
  possible while the window is minimized - Windows doesn't render
  minimized windows - so restoring the real window is both the cheapest
  and the only way to show it.
- **macOS**: pick the browser app under **Stream app** (*Automatic* takes
  the first browser it finds). The app comes forward during pauses and
  hides on resume. macOS asks once whether StreamSync may control
  *System Events*; answer **Allow**. If you answered no, switch it on
  under **System Settings > Privacy & Security > Automation >
  StreamSync > System Events**. (Up to 2.0.2 the signed app never got
  as far as asking, so the swap did nothing there.)

## The film window

The built-in player draws into StreamSync's film window. On both systems:

- **Double-click** toggles fullscreen. On Windows fullscreen is
  borderless, on the monitor the film window is on; on the Mac it is the
  window's own fullscreen.
- **Right-click** (or **Control-click** on a Mac) opens a menu: Play /
  Pause, Fullscreen, Mute film sound, Volume up and down, Subtitles (the
  film's tracks, or Load subtitle file...), Hide video window.
- **Scroll** changes the volume in steps of 5%, up to 125%, with an
  on-screen readout. Scrolling never unmutes the film: muted is what keeps
  the film's sound out of what StreamSync listens to. With the film's sound
  on (on Windows, or in the VLC app), StreamSync hears the film itself, so
  between syncs it does not follow a stream that slips, and can miss a pause.
- In **fullscreen**, moving the mouse shows a control bar along the bottom;
  it hides again with the pointer after a couple of seconds at rest. It
  has the timeline (click or drag to seek), **Pause**, **Stop**, **−1
  frame** and **+1 frame** (fine-tune by one frame, kept in the offset
  like any nudge), **Resync here** (around the current position) and
  **Resync (full)** (the whole film, even with a position hint set), plus
  the latest status.

Closed the film window? **Show film window** under the film's name in the
main window brings it back.

Known gap: on the Mac, fullscreen on a second screen has not been tested
yet.

## Keys

These work in the main window, the film window and the fullscreen bar
(not while you are typing in a field). They are also listed under
**Settings > Keys**.

| Key | Action |
| --- | --- |
| Space | Play / pause |
| ← / → | Back / forward 5 s |
| F | Fullscreen |
| Esc | Leave fullscreen |

On the Mac, **Command-,** opens Settings and **Command-Q** quits.

## Watch party

For streamers who don't want any film audio or video on their stream at
all: the host streams **only themselves**, and every viewer plays their
own copy of the film, kept in sync by StreamSync. Nothing copyrighted
ever crosses the network - the entire protocol is positions, UTC
timestamps and non-invertible fingerprint hashes (sign-bit signatures
from which audio cannot be reconstructed; a whole film's fingerprint is
~56 KB of hashes).

Open the film first, then **Watch party** at the bottom of the main
window. The simplest way to host needs no setting up: leave **Free
Cloudflare tunnel** ticked and StreamSync runs the relay itself and makes
it reachable from anywhere (see [Relay server](#relay-server)).

**Host**: choose where the film's position comes from - *What this
computer hears* (play the film in any player; StreamSync follows it by
listening) or *This app's player*; StreamSync remembers which. Pick your
microphone: it is
fingerprinted continuously so viewers can measure their personal stream
delay against your voice. A password is optional; the **Delay hint for
viewers** (10 s by default, 2 to 45 s) stands until each viewer has
measured their own. **Start hosting**, then press **Copy invite** and send
your viewers the line it copies: the party's address and its code.

**Join**: paste the host's invite into **Session code** - or type the code,
with the host's relay under **Relay server** - and the password if there
is one, then **Join**. Your file is
verified against the host's hashes first - different bitrates and
releases are fine (a constant offset is detected and absorbed); a
different cut or the wrong film is refused with a clear message, shown
under **Join**, rather than synced wrong. Then playback follows the
host's timeline, delayed by *your* measured stream delay, so the film on
your screen matches the commentary in your ears - and when the host
pauses, your copy pauses at the moment the commentary about it reaches
you, on the host's frame, even if your copy has not played yet.

While a session runs, the Watch party window shows its code, the address
viewers come in at with **Copy invite**, its latest status, and **Leave
session**; a dot beside the main window's Watch party button says one is
running. The window stays out of the way - beside the main window, and
the main window's controls keep working while it is open.

Under the hood: both ends sync to internet time (NTP) so "position X at
time T" means the same instant everywhere - machine clocks are often
off by hundreds of milliseconds (this machine: 404 ms). The correction
is re-measured every 10 minutes and is immune to the OS stepping its own
clock mid-film. The host broadcasts a delay hint that applies
immediately; each viewer's client then refines it automatically by
finding the host's voice fingerprints in their own incoming stream
audio - to within about 10 ms, well below the fingerprints' 250 ms
spacing, by re-aligning its own audio at sub-step offsets. Fine-tune
works for viewers too: it shifts your copy against the host's timeline.

A host playing the film in another player ("What this computer hears")
is followed by its sound: a pause is placed where the audio actually
stopped, and it takes two silent checks in a row, so a quiet scene does
not pause everyone. For frame-exact pauses and seeks, host from
StreamSync's own player.

If a connection drops, both ends reconnect on their own. The relay holds
a host's room for a minute (viewers see "host away") and gives it back
only to that host.

### Relay server

A watch party runs through a relay: a small program the host and every
viewer connect to, which passes the session's messages along. There are
three ways to have one.

**Through a free Cloudflare tunnel - nothing to set up.** Leave **Free
Cloudflare tunnel** ticked under Host and press **Start hosting**.
StreamSync runs the relay inside the app, reachable only from this
computer, and opens a free [Cloudflare quick tunnel](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)
to it with Cloudflare's `cloudflared`. No account, nothing to rent,
nothing to open in a router or firewall. A few seconds later the window
shows the party's address, `wss://some-random-words.trycloudflare.com`,
beside **Copy invite**.

- `cloudflared` is used where it is installed - by Homebrew on a Mac, by
  Cloudflare's installer on Windows. If it isn't, StreamSync offers to
  download it from Cloudflare's releases on GitHub (about 20 MB on a Mac,
  50 MB on Windows) into its own folder, and runs it only once Cloudflare's
  published checksum and signature check out. Say no, or if the download
  fails, and the window links to Cloudflare's
  [download page](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/)
  instead.
- The address is new each time you host, and lasts while you do: Leave,
  or quitting StreamSync, closes the tunnel.
- This suits a group of friends rather than a large audience: the party
  is only up while the host's computer is, and a quick tunnel - a free
  service Cloudflare offers for testing - holds 200 connections at once.
  The host's own session talks to the relay directly, so all 200 are
  viewers'. Anyone joining after that is told the party is full, and
  everyone already in carries on. Bandwidth is not what limits it: 200
  viewers take about 0.3 Mb/s of the host's upload.
- Some networks block `cloudflared`; the window then says why it could
  not open the tunnel, and a relay server is the way round.

**A tunnel you run yourself.** The same, by hand. Start the relay as in
steps 1 to 3 below with `--host 127.0.0.1` (it then listens to this
computer alone, and no firewall asks about it), and in a second window
run `cloudflared tunnel --url http://localhost:8765` - install it first:
on a Mac, `brew install cloudflared`; on Windows, the MSI from
Cloudflare's download page, which asks for administrator approval and
makes the command work in windows opened after it. It prints an address
like `https://some-random-words.trycloudflare.com`: the host unticks
**Free Cloudflare tunnel**, and everyone, host included, pastes that
address into **Relay server** (StreamSync connects to the `wss://`
address it stands for). Keep both windows open while the party lasts.

If the party cannot reach the relay, the message says why when it can
tell: a certificate that did not verify, say, or a tunnel answering
HTTP 502, which means the relay behind it is not running.

**On a server.** For a relay that is always there, run it on a machine
both sides can reach - a $5 VPS or small AWS instance serves thousands
of viewers (traffic is a few tiny messages per second per room, and a
slow viewer never holds up the others). On that machine:

1. Install Python 3 (on Debian or Ubuntu, `python3-venv` as well; on
   Windows, from python.org, whose installer adds the `py` command).
2. Download `relay_server.py` from this repository and install the one
   package it needs, `websockets`. On Linux or macOS:

   ```
   curl -O https://raw.githubusercontent.com/gBear97/StreamSync/main/relay_server.py
   python3 -m venv relay-env
   relay-env/bin/pip install websockets
   ```

   On Windows, in PowerShell:

   ```
   curl.exe -O https://raw.githubusercontent.com/gBear97/StreamSync/main/relay_server.py
   py -m venv relay-env
   relay-env\Scripts\pip install websockets
   ```

   (`curl.exe`, because PowerShell's own `curl` is a different command:
   it reads `-O` as something else and asks for a "Uri". And `py`,
   because `python3` there can start another Python, or open the
   Microsoft Store.)
3. Start it, and keep it running while the party lasts:

   ```
   relay-env/bin/python relay_server.py --port 8765
   ```

   (On Windows, `relay-env\Scripts\python relay_server.py --port 8765`.)
   It prints `StreamSync relay listening on :8765`. `--host-grace N`
   sets how long a dropped host's room waits for it (default 60 s).
4. Let inbound TCP port 8765 through that machine's firewall - on a VPS
   or AWS, in its firewall rules or security group.

Then the host unticks **Free Cloudflare tunnel**, and the host and every
viewer set **Relay server** in the Watch party window to
`ws://<that machine's address>:8765` - the same address on all sides.
The default, `ws://localhost:8765`, only reaches a relay running on the
same computer.

## macOS setup

1. **VLC** - the first-run check installs it via Homebrew or points you at
   videolan.org.
2. **This Mac's sound** - nothing to install. StreamSync records what the
   Mac is playing through macOS's own audio tap (macOS 14.2 or later):
   every app except StreamSync itself, so the film's own sound never
   counts, and your volume keys keep working. On the first sync macOS asks
   whether StreamSync may record this computer's audio - allow it. Said
   no? Turn it on in **System Settings > Privacy & Security > Screen &
   System Audio Recording > System Audio Recording Only**.

   StreamSync follows the stream *this Mac* plays. To follow one playing
   on another device (a TV, another computer), pick a microphone under
   **Settings > Listen to** instead - less precise: a mic hears the whole
   room, a moment late.

   macOS 14.0 and 14.1 have no audio taps, so there StreamSync uses
   BlackHole: install it (`brew install blackhole-2ch`, or from
   [existential.audio/blackhole](https://existential.audio/blackhole/)),
   create a **Multi-Output Device** in Audio MIDI Setup with your speakers
   and BlackHole 2ch, and set it as the sound output; StreamSync picks
   BlackHole by itself. On newer macOS it stays available under
   **Settings > Listen to** for anyone who prefers it.
3. **Permissions** - macOS asks as features are first used: *System Audio
   Recording* (this Mac's sound), *Microphone* (only when BlackHole or a
   microphone is picked under Listen to, and for a watch-party host's
   voice), and *Automation/System Events* (only for showing the stream
   while the film is paused).

Step by step, with a first sync test: [MAC_FIRST_RUN.md](MAC_FIRST_RUN.md).

## How it works

- **Audio**: 26 log-spaced band energies every 16 ms, level-normalized,
  matched by normalized cross-correlation against the file's audio track
  (decoded by a bundled ffmpeg - audio-only decode is fast, so even
  whole-file scans take well under a minute). Each candidate moment is
  normalized against its own loudness, so a quiet dialogue scene scores
  as well as a loud one. Under loud commentary the film survives mostly
  in the gaps between the streamer's words, where ducking also lets it
  back up - so the recording's quiet moments count for more, and it is
  also compared in 128 ms pieces, keeping at each moment the half that
  line up best. Every match reports how far it stands above everything
  else in the search (peak z) and above the best other candidate
  (score), both in standard deviations; weak matches are flagged rather
  than trusted.
- **Waveform**: those bands are the fallback. First the sound itself is
  compared: recording and film are each flattened in 32 ms frames, so that
  every moment and every frequency counts the same however loud it is,
  and then cross-correlated. A voice spoils only the moments and
  frequencies it fills; the rest of the film still lines up to the
  sample. Where the stream plays the recording you have, 0.6 s of it is
  enough to find the film under a voice four times as loud, to a fraction
  of a millisecond. The bands decide where it can't: another release's
  mix, or a stream your browser is playing faster to catch up. A match is
  of where the stream was at the *end* of the recording, so a stream that
  stumbled in the middle is not placed by what it played before. When a
  sync could not be made exact on its own recording, StreamSync goes on
  listening for up to 45 s and moves the film by what it finds. Files
  whose timestamps do not start at
  zero (.m2ts, .ts, some MP4s) are handled.
- **Keeping step**: while the film plays, the stream's last second is
  measured against the film every half second, to a fraction of a
  millisecond, and the film runs up to 6% fast or slow for a moment when several
  measurements agree that the stream has slipped. A slip moves all of a
  stream's sound, so while some of it is still heard where the film is,
  what sits elsewhere is that copy's music, and nothing is moved. Music
  with a steady beat matches itself one beat away: a match off the film's
  place counts only if no place within 3 s matches clearly better.
- **Pause with the stream**: each look compares the stream's last 0.6 s
  with the film's own sound only where the stream should be (0.4 s either
  side, for drift), from the film's audio decoded ahead in 60 s blocks,
  so a look costs a few milliseconds. The film's own level there says
  whether there is anything to hear. Each look adds to the odds that the
  film is gone, against its being there and plain, or there and hidden
  under a voice: by how well it correlates, by whether it does so at the
  film's place or anywhere, and by stretches of the stream far quieter
  than the film would be. The film pauses at the odds the rule chosen in
  Settings asks for. Where the film's waveform itself is found in the
  stream, a look is all but certain, and that alone decides for as long as
  it goes on being found. A film with a
  centre channel has it decoded too (one decode gives both), and each
  playing look is also compared with the centre alone. Once the centre has
  beaten the mix by more than 0.15 on over 5% of the last 800 playing
  looks the film has sound for (the stream's copy sounds different), the
  better of the two counts, for as long as that film stays open: a look
  counts as missing the film only when the mix misses it and the centre
  doesn't hear it either, and drift is measured on the centre (a look
  whose centre doesn't hear the film moves nothing). While paused it
  listens for the film's mix alone (a voice over a stopped stream is
  speech, as the centre is) where the stream stopped, 2 s either side, and
  where it would be had it played on (a "pause" that was talk-over it
  could not hear through, or Twitch rejoining live after an ad), 3 s
  either side once the pause has gone on a few seconds. It plays the film
  once two looks 0.3 s apart agree on where the stream is, each
  correlating well and standing clear of every other alignment it
  reaches: the film's sound makes one sharp peak, a voice that happens to
  correlate several of a size, and a stretch of film that repeats the
  sound nearby a smaller one beside the real peak. Two looks 0.15 s apart
  are enough where the waveform is found, and there a stream that skipped
  up to 27 s either way is found as directly. Where the film's music
  repeats itself within that reach (a steady beat), the real peak may not
  stand clear either, and the film waits for a later look or the full
  match. A full match runs every few seconds over a widening stretch of
  the film for a stream that comes back somewhere else, and after 30 s
  now and then over the whole film. Decoding a whole film can take a
  minute, so that one runs on its own and the nearer matches go on
  meanwhile. Once the film is heard by its centre as well, a full match
  looks in the centre alone: in the mix, a stream whose copy has its music
  elsewhere is found where the file has that music, seconds from where the
  stream is. Across one such film the centre placed 84% of 4 s recordings
  right and 2% wrong, the mix 78% and 3%. What is left wrong there is
  sound the stream's copy has a second or two from where the file has it,
  centre and mix alike, with its picture on time. So a film that looks
  have lately heard at its own place (4 of them in the last minute) holds
  that place when its sound turns up within 3 s of it but not at it: a
  match of the stream's last 4 s finds the offset while the film still
  plays, looks listen there as well, and hearing the film there counts.
  A return from a pause is placed the same way: a stream that stopped is
  behind where it would be by as long as it stopped, never ahead, so
  sound found anywhere else that near is displaced and the film plays
  from where the stream is by its own time. (How long it can have stopped
  runs to the end of the recording it is found in: a stop can lie inside
  a full match's 4 s.) Auto mode leaves such sound alone too. In replays
  of that film the returns more than half a second off the stream went
  from 8-10 to 0-1, and the time the film played that far off from about
  2 minutes to a few seconds. A stream that itself jumps a second or two
  without stopping is followed up to a minute later for it. A copy that
  sounds like yours is never held.
  The hold is for a film that came to its place along the stream's own
  time. One put where its sound is - back from a real stop, where only
  the sound says where the stream is; by an auto correction of over half
  a second; by a sync; by Play pressed while the stream was stopped - may
  stand on displaced sound, and a film there hears itself at its own
  place as well as any. Held, it took the stream itself for the displaced
  sound once that sound moved on: live, 1.9 s ahead and still held 18 s
  after a 6 s stop, and in a replay for over a minute. So after any of
  those the film is not held for 3 minutes, longer than such a stretch
  lasts in that film (up to 168 s): by then a film that landed on one has
  seen it end and been found again. With stops planted inside the
  displaced stretches of two live recordings, the film then played over
  half a second off the stream for 82 s and 81 s, as with no hold at all
  (85 s and 101 s with the hold as it was), and for 4 s where it had been
  67 s. The price: in those 3 minutes a displaced stretch is followed by
  its sound, as before the hold - and a stop inside such a stretch still
  brings the film back on the sound, a second or two off until the
  stretch ends.
- **Timing**: stream audio is recorded continuously and every sample is
  dated by its position in the recording, not by when a recording was
  asked for - so the matched moment is corrected by exactly how long ago
  it was heard (the stream kept playing meanwhile), plus your fine-tune
  offset. On the Mac every block arrives with the moment macOS captured
  it, and StreamSync adds the output device's own reported delay - a few
  ms on built-in speakers, a good deal more on Bluetooth headphones - so
  the film lines up with what you hear. On Windows, sound recorded from
  the speakers is dated by when WASAPI plays it, about 20 ms after
  StreamSync receives it, so the same holds there. VLC's own position
  only updates every 250-500 ms, so StreamSync dates each update as it
  arrives; the screen shows the frame a little after that (see
  [Line up with the sound or the picture](#line-up-with-the-sound-or-the-picture)).
  A seek stalls playback for an amount that depends on the
  file and the CPU (75 ms to over half a second), so after every seek
  StreamSync measures where playback really landed, trims the rest with a
  speed change of up to 6%, and learns the stall for next time: syncs land
  within about 3 ms, measured against the frames actually displayed. It
  goes on looking once a second, and brings the film back if a drive that
  hung has left it behind. Sound lost on the way because the computer was
  too busy to fetch it leaves its place empty in the recording rather than
  closing up, which would put the film off by as much. Every
  match decision (window, score, z, drift, applied or not) is written to
  the log, so a session that went wrong leaves the evidence behind.

## Tips & troubleshooting

### When something fails, ask the app why

StreamSync keeps a log:

- Windows: `%USERPROFILE%\.streamsync\streamsync.log`
- macOS: `~/Library/Logs/StreamSync/streamsync.log`

Each stream-pause swap leaves a few `swap:` lines there: pause or
resume and what asked for it, which browser window (or app) was raised
or hidden, and what happened to the film window and its fullscreen.

A crash at startup is also written to `.streamsync-error.log` in your
home folder. On the Mac (or from source) the app can describe its own
environment:

```
/Applications/StreamSync.app/Contents/MacOS/StreamSync --diagnose
```

That prints which libvlc it found, the architecture it was built for,
who signed it, whether this process can actually load it, and what macOS
said if it could not. The report is also written to the log
automatically whenever the player fails to start, so the evidence exists
without anyone having to reproduce the failure on purpose.

This matters most for one case that used to be invisible: a VLC built
for a different processor than StreamSync. An Intel VLC will not load
into an Apple Silicon build (or the reverse), and the old error said
"Install VLC from videolan.org" - advice that cannot work, because VLC
was already installed. The report names the mismatch instead.

### Getting good matches

- Audio sync assumes the stream is the *loudest thing* on that playback
  device. Pause your music first, or route the stream to its own device
  and pick it under **Settings > Listen to**.
- A streamer who talks without a pause over a quiet scene is the hard
  case: the film is only heard in the gaps. If a match comes back weak,
  try again when they pause, or set a position under **Settings > Start
  searching near** so the search covers less of the film.
- A streamer who ducks the film's audio very low gives weak matches.
  There is no video method to fall back on any more: sync again at a
  moment where the film is louder (music, action, a pause in the talk).
- 4K HEVC HDR / Dolby Vision copies: audio sync never touches the video
  track, so big files sync just as fast. For HDR playback quality itself,
  VLC tonemaps; choose the *VLC app* player if you have a tuned VLC
  setup for HDR.
- Streams run 5-30 s behind live; that's irrelevant to sync (you're
  syncing to what you *hear*), but it means your copy will be "behind
  live" too - as it should be.
- Settings (film, position hint, listening device, auto options, stream
  window, picture line-up and timings, relay server, update check)
  persist in `~/.streamsync.json`.

## Run from source

Python 3.12 (64-bit, with Tk 8.6 - CI tests on 3.12) and VLC:

```
pip install -r requirements.txt
python streamsync.py          # the first-run check, then the app
python -m ui.shell            # the app without the first-run check
```

`requirements.txt` takes the newest release of each package. CI, the
release builds and both build scripts add `-c constraints.txt`, which
holds them to the exact versions a release ships with; add it to the
`pip install` above to run what the releases run.

`python streamsync.py --selftest` opens the app, tours every dialog and
closes it again, with a throwaway settings file; it exits 0 when it
worked.

One StreamSync runs at a time. Starting it again while it runs brings the
running one forward instead (a named mutex on Windows, a lock on
`~/.streamsync.lock` on the Mac), whether it was started from the Start
menu, a shortcut, `open -n`, the app's binary or a source checkout.
`--selftest`, `--diagnose` and `--netcheck` run either way.
`python -m ui.shell` skips this along with the first-run check. On a Mac use a python.org Python: Apple's own `/usr/bin/python3`
has Tk 8.5, which cannot run the UI.

### Build it yourself

Windows - the app, then the installer
([Inno Setup 6](https://jrsoftware.org/isinfo.php)):

```
powershell -File build_exe.ps1                       # dist\StreamSync\StreamSync.exe
iscc /DAppVersion=2.0.0 installer\StreamSync.iss     # dist\StreamSync-setup.exe
```

macOS (run on the Mac):

```
PYTHON=python3.12 sh build_app_mac.sh                # dist/StreamSync.app
```

No Mac at hand to build on? The **Build macOS app** GitHub Actions
workflow compiles `StreamSync.app` on GitHub's macOS machines - for both
Apple Silicon (`arm64`) and Intel (`x86_64`) - on every push to `main`,
on pull requests, or on demand (Actions tab > Build macOS app > Run
workflow). Each run attaches a disk image named for the build - e.g.
`StreamSync-2.0.0-arm64-129a805.dmg`, the version from `version.py` plus
the commit it came from. These per-commit builds are **not signed** -
only tagged releases are - so clear the download quarantine once
(`xattr -dr com.apple.quarantine /Applications/StreamSync.app`) and use
right-click > **Open** the first time. For an ordinary install take a
[release](https://github.com/gBear97/StreamSync/releases) instead.

### Tests

```
python -m ui.contract         # which ui/ module owns each shared method (no Tk needed)
python test_audio_matcher.py  # audio: commentary noise, quiet scenes, offset files, presence
python test_picture_timing.py # pictures: scene cuts, a stream's lag, the film window's delay
python test_controller.py     # sync decisions against a simulated stream
python test_session.py        # a whole watch party on localhost
python test_updater.py        # versions, assets, signed checksums
python test_updateflow.py     # the update flow over a fake updater
python test_ui.py             # every screen under real Tk
```

The Tests workflow runs the full set on Windows, macOS and Linux for
each pull request: `test_audio_capture`, `test_picture_timing`,
`test_players`, `test_controller`, `test_audio_matcher`,
`test_fingerprint`, `test_relay`, `test_relay_tls`, `test_session`,
`test_follow`, `test_tunnel`, `test_updater`, `test_netcerts`,
`test_diagnostics`, `test_singleinstance`, `test_macswap`,
`test_winswap`, `test_windowctl`, `test_videomouse`, `test_widgets`,
`test_updateflow` and `test_ui`. Tests that drive real windows skip
themselves where they cannot run. Set `STREAMSYNC_SHOTS` to
a folder and `test_ui` saves each screen there as a PNG. Those tests
guard against regressions; for how well the audio matcher does on real
film audio under real commentary, see `bench_audio.py`.

Two more run by hand on a Mac, because they take over the screen:
`test_macwindowctl.py` (bringing an app forward and hiding it) and
`test_macapp_live.py` (the real app through pause, resume, fullscreen
and the VLC app; about three minutes).

`python -m ui.mainwin` and `python -m ui.dialogs` show galleries of the
main window and the dialogs over a stand-in app.

## Releasing (maintainers)

To cut a release, bump `__version__` in `version.py` and write the
release notes in `release-notes/v<version>.md` (what's new, what's gone,
how to upgrade - written for users), merge both to `main`, then either
push a tag or use the Actions tab:

```
git tag v2.0.0 && git push origin v2.0.0
```

or **Actions > Release > Run workflow**, entering `v2.0.0`. The manual
route creates the tag as part of publishing, so a release can be cut
without a local clone.

The workflow puts that file on the release as its text, which is what
the Update window's **What's new** link and the site's download buttons
open, so there is nothing to paste in by hand. To change the notes after
the release is out, edit the file and run
`gh release edit v2.0.0 --notes-file release-notes/v2.0.0.md`.

The Release workflow:

1. refuses to start if the tag and `version.py` disagree - otherwise an
   update would install a build that reports a different version and be
   offered again forever - if `release-notes/<tag>.md` is missing, or if
   the `RELEASE_SIGNING_KEY` secret is missing;
2. opens a draft release with those notes (drafts are invisible to the
   updater, which reads `/releases/latest`). A failed run leaves its draft
   for the next run of the same commit, which gives it the file's current
   text; a run of a newer commit, say after a fix, deletes that draft and
   its builds and opens a new one;
3. builds one `.dmg` per Mac architecture: signs the app with a Developer
   ID, proves the signed bundle can make a verified HTTPS request
   (`--netcheck`) and report its diagnostics, has Apple notarize it,
   staples the ticket into both the app and the disk image, and checks
   `spctl` accepts the result - so a release that would trip Gatekeeper
   fails the build rather than reaching anyone. Signing, notarizing and
   stapling all talk to Apple's servers, and a dropped connection there
   is tried again a few times (`ci/apple_retry.sh`) instead of failing
   the run; anything Apple actually refuses still fails it at once. On
   the Intel runner, whose network drops stapler's HTTP/3 connections,
   outgoing UDP 443 is refused first so that stapler uses TCP
   (`ci/block_udp_443.sh`);
4. builds the Windows installer (`build-windows.yml`): the PyInstaller
   app, packed by Inno Setup, then installed silently on the runner, run
   once (`--netcheck`) and uninstalled again before it is attached;
5. writes `SHA256SUMS` for the three files, signs it with
   `ci/sign_sums.sh` into `SHA256SUMS.sig`, uploads both, and only then
   publishes the release.

A release that went out without a Windows build can get one afterwards:
**Actions > Windows release build > Run workflow** with its tag rebuilds
it from that tag, attaches the installer, replaces the Windows line in
`SHA256SUMS` and signs it again.

### Repository secrets

Six, under **Settings > Secrets and variables > Actions**. Two of them
are files stored as base64 text, which the workflow decodes; the release
key is not. Export and keep every one of these files outside the
repository, and delete the exports once the secrets are saved:

- `MACOS_CERT_P12` - the Developer ID Application certificate with its
  private key, exported from Keychain Access as a `.p12`, as base64:
  `base64 -i cert.p12 | pbcopy`, then paste;
- `MACOS_CERT_PASSWORD` - the password set when exporting that `.p12`;
- `NOTARY_KEY_P8` - the App Store Connect API key notarization uses,
  `AuthKey_<key id>.p8`, also as base64:
  `base64 -i AuthKey_<key id>.p8 | pbcopy`. The `.p8` is a text file
  with `BEGIN` and `END` lines, but pasted as it is it fails at
  notarization, because the workflow base64-decodes it;
- `NOTARY_KEY_ID` - that key's Key ID (the part of the file name after
  `AuthKey_`);
- `NOTARY_ISSUER_ID` - the Issuer ID (a UUID) shown with the API keys in
  App Store Connect;
- `RELEASE_SIGNING_KEY` - the private release key that signs
  `SHA256SUMS`, pasted as plain PEM text, **not** base64 - see below.

The workflow checks for all of them up front and stops immediately,
naming any that are missing.

### The release signing key

`RELEASE_SIGNING_KEY` is an Ed25519 private key in PEM form. Its public
half is built into every app as `updater.RELEASE_KEY`, and the apps
refuse any release whose `SHA256SUMS` it did not sign. On Windows, where
the installer carries no Authenticode signature, it is the only proof
that an update came from this project.

The key pair already exists. Its public half is the hex in
`RELEASE_KEY` in `updater.py`, and the private key is in the
maintainer's password manager. Setting up the secret means pasting that
stored PEM - the whole file, `BEGIN` and `END` lines included. Do not
make a new key for it.

Check the PEM before saving the secret. The workflow only checks at the
start that the secret is *there*; whether it is the *right* key is
checked by `ci/sign_sums.sh` in the last job, after both Macs have been
built and notarized, so a wrong key costs a whole release run. Save the
PEM **outside the repository**, as `~/release-key.pem` - never inside the
checkout, where one `git add -A` would commit it (`.gitignore` refuses
`*.pem`, `*.p12`, `*.p8`, `*.key`, `*.pfx` and `.env*` too, but only as a
backstop). Then print its public half with OpenSSL 3 (macOS's own
`openssl` is LibreSSL and cannot handle Ed25519 keys; Homebrew's
`openssl@3` or Git for Windows' OpenSSL can):

```
openssl pkey -in ~/release-key.pem -pubout -outform DER | tail -c 32 | xxd -p -c 32
```

The output must equal the hex in `updater.py`. Or run the release's own
check from the repository root - the key stays where it is, outside it -
with OpenSSL 3 first on the `PATH` (on Windows, run it in Git Bash with
`PYTHON=python` in front of `bash`):

```
f=$(mktemp) && echo test > "$f"
RELEASE_SIGNING_KEY="$(cat ~/release-key.pem)" bash ci/sign_sums.sh "$f"
```

The right key ends with `signed; the app's verifier accepts it`; any
other says `RELEASE_SIGNING_KEY is not the key the app trusts`.

Once the secret is saved, check the secret itself with the **Check the
release signing key** workflow. It runs the same `ci/sign_sums.sh` on a
throwaway file in under a minute, without making a release, and prints
nothing of the key:

```
gh workflow run check-release-key.yml
```

It also runs on pull requests that touch `version.py`, `updater.py`,
`sigcheck.py` or `ci/sign_sums.sh`.

The private key **never goes in the repository**: it lives in the
maintainer's password manager and in the repository secret, nowhere
else; delete `~/release-key.pem` once the secret is saved. At release time
`ci/sign_sums.sh` checks, before anything is uploaded, that the
secret's public half is `updater.RELEASE_KEY` and that the app's own
verifier (`sigcheck.py`) accepts the signature, so a wrong key fails
the release instead of reaching users.

Keep the password-manager copy safe: an installed app trusts only the
key it was built with. Only if the private key is lost, make a new
pair:

```
openssl genpkey -algorithm ed25519 -out ~/release-key.pem
```

Print its public half with the command above, replace the hex in
`RELEASE_KEY` in `updater.py` with it, and commit that before the next
release's version bump; then store the new PEM and update the secret.
Every copy already installed trusts only the old key, so it will refuse
every release signed with the new one: each user has to install once by
hand, and that release's notes should say so.

### Why the certificate roots matter

All update traffic runs on top of `netcerts`, which is where the CA roots
come from. A PyInstaller build carries no certificate store of its own:
OpenSSL looks for roots where the *build* machine kept them, and macOS
keeps its own in the system keychain, which OpenSSL never reads. So the
roots are taken from OpenSSL if it has any, otherwise from the bundled
`certifi`, otherwise by exporting the system keychain - and if a request
still fails to verify, the remaining sources are added and it is retried
once, which is what lets the app work on a network that inspects TLS
with a root only the keychain knows about.

A test cannot catch this from a source checkout, because there the
system's own certificates are present and everything passes. So CI runs
`StreamSync --netcheck` against the built Mac bundle and the installed
Windows app, and fails if it cannot complete a verified request to
GitHub. You can run the same command against your own copy.

## Credits

StreamSync stands on excellent open software: [VLC / libvlc](https://www.videolan.org)
(VideoLAN) for playback, ffmpeg (via imageio-ffmpeg) for decoding, the
soundcard, numpy and websockets Python libraries, and
[Inno Setup](https://jrsoftware.org/isinfo.php) for the Windows installer.
On macOS 14.0-14.1 it can listen through
[BlackHole](https://existential.audio/blackhole/) by Existential Audio
(GPL-3.0), which it never installs or redistributes.
