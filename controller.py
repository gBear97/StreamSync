"""What StreamSync does, independent of how it is drawn.

The Windows and macOS shells each used to carry their own copy of
everything here - the sync workers, the auto re-sync loop, sessions,
settings - nearly line for line. Every engine fix had to be made twice,
some were only made once, and none of it could be tested without a
window. The shell (the ui package, one for both platforms) owns widgets,
menus and window juggling; this owns the sync, and tests drive it with a
fake player and fake audio.

It talks to the shell only through the event queue, with
("kind", payload...) tuples the shell polls for:

    ("status", text)     one line for the status bar
    ("session", text)    watch-party status
    ("swap", show, why)  bring the stream window forward (True) or back;
                         why is the reason, for the swap's line in the log
    ("busy_off",)        a manual sync finished; re-enable its buttons
    ("auto_off", text)   auto mode gave up and switched itself off; untick
                         it as a manual uncheck would, and show `text`
    ("synced", info)     a match was decided: a manual sync's result, an
                         auto check that heard the stream, or a resume.
                         info is {"match": film seconds matched, "at":
                         perf_counter when that audio was heard, "trusted":
                         the match passed the matcher's gates, "applied":
                         the film was moved to it, "source": "sync",
                         "auto" or "resume"}. The stream is at
                         match + (perf_counter() - at) now.
    ("watch", key, text) Pause with the stream's state changed: key is a
                         WATCH_LINES key, text the line to show for it
"""

import collections
import json
import math
import os
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

import numpy as np

import audio_capture
import audio_matcher
import diagnostics
import hosting
import matcher
import picture_timing
import session
from players import ExternalPlayer, VLCError, ext_handle

CONFIG_PATH = Path.home() / ".streamsync.json"
SEARCH_WINDOW = 120.0      # a hinted sync searches this far either side
AUDIO_SYNC_SECONDS = 6.0   # manual sync recording length...
AUDIO_RETRY_SECONDS = (12.0, 18.0)  # ...extended this far when it is weak
REFINE_TRIES = 3           # a sync its recording could not make exact (a quiet scene)
REFINE_LISTEN = 10.0       # ...listens again this long, up to REFINE_TRIES times,
REFINE_FIX = 0.05          # ...and moves the film by what that finds within this (a
                           # match is out by ~10-20 ms); more is the stream itself having
REFINE_SAME = 0.005        # moved, so it waits for a second look that agrees this well
AUTO_RECORD_SECONDS = 4.0  # auto-mode recording length
AUTO_RETRY_SECONDS = 8.0   # one longer look before counting a failure
AUTO_FAIL_GIVEUP = 3       # an auto check failing the same way this many
                           # times running is not a blip: stop, and say so
# Drift over this is put right (auto mode's checks, and the watcher's
# looks). The film is often watched muted against the stream's own sound,
# where lips show a slip of a tenth of a second. On the 2026-11-04 live
# test (Twitch in Brave) the stream's sound slipped later in 20-60 ms steps,
# -0.5 s over 1.5 h. At 0.35 s that stayed within 0.1 s of the stream 83% of
# the time (up to 183 ms off); at 0.1 s, replayed on the same recording,
# 99% (p95 64 ms), with no more false pauses.
DRIFT_TOLERANCE = 0.1
SESSION_CLOSE_WAIT = 1.5   # how long quitting waits for a session to end

# Pause with the stream (watch_step): a look at the stream's last
# WATCH_LOOK seconds every WATCH_TICK, against the film where it places
# the stream (audio_matcher.film_presence).
WATCH_TICK = 0.1
WATCH_LOOK = 0.6
# Paused, a look counts toward playing again at WATCH_RESUME_HEARD or more,
# standing WATCH_RESUME_CLEAR above every other alignment of the look, and
# plays the film once another, WATCH_RESUME_GAP or more later, agrees with
# it on where the stream is - that look taken where the first one says the
# stream has got to by then. Looks 0.1 s apart share most of their sound,
# so a voice or an ad that resembled the film near where it stopped passed
# two of them in a row: on simulated paused streams with talk-over, two
# looks in a row at 0.30 "resumed" 9-13 times a minute; at 0.40 and 0.3 s
# apart, 0-1.4 (ads 0.5). A real streamer talking through his pauses did
# far more: on the 2026-11-04 live test 16% of looks at his voice reached
# 0.40, and the film played 77 s of his stops in 8 false resumes. Only 0.7%
# of those looks also stood 0.30 clear, against 89% of looks at the film's
# real returns (with the looks of then, reaching under 1 s: see
# WATCH_RESUME_REACH);
# replayed on the same stops, that left no false resumes.
WATCH_RESUME_HEARD = 0.40
WATCH_RESUME_CLEAR = 0.30
WATCH_RESUME_GAP = 0.3
WATCH_RESUME_AGREE = 0.08
# Playing, a heard look standing less than this clear counts neither way:
# it doesn't restart the count toward a pause, as a heard look does, nor add
# to it. A streamer talking through his pause made such looks now and then,
# each restarting the count, so a stop was noticed late (5.6 s at worst on
# the 2026-11-04 live test). Replayed on that night's recording (Balanced,
# looks 0.15 s apart as live): slowest notice 5.6 -> 2.4 s, resumes 1.2 ->
# 0.9 s median, the film running 24 -> 15 s while the stream was stopped,
# and still 3 false pauses. Counting such looks as unsure instead doubled
# the false pauses; standing 0.30 clear (WATCH_RESUME_CLEAR) asked too much.
WATCH_HEARD_CLEAR = 0.15
WATCH_DRIFT_LOOKS = 3      # heard looks off by over DRIFT_TOLERANCE, agreeing...
WATCH_DRIFT_AGREE = 0.06   # ...this well and standing WATCH_RESUME_CLEAR (a voice that
                           # passes for the film moves nothing), before it is corrected
# Paused, each look for the stream coming back reaches this far either side
# of where it looks: where the stream stopped (and a look's length more
# before it, as a look can straddle the resume), where it would be had it
# played on, and where a first look says it has got to; when the first two
# are close, one look reaches from before the one to past the other, so
# each is weighed against the other's alignments. Twitch rejoins live
# after an ad a second or so from where the stream would have got to. On
# the PC's live test (2026-11-05) it came back 1.13 s behind, where the
# film's own sound repeats itself 1.13 s on: reaching 0.4 s, a look there
# held only the repeat, standing clear of all else in it, and played the
# film 1.1 s off. Replayed on the film's sound, a look reaching 2 s put
# its best alignment on the true spot every time (105 of 105), and stood
# clear there on 103.
# Reaching further also weighs each alignment against more of the film. A
# voice over a paused stream no longer stands clear: of 7605 looks at the
# streamer talking on the two recorded nights, 82 passed reaching 0.4 s and
# none reaching 2 s (clearest 0.29), and the 11/5 VOD's false resume in
# the credits no longer forms. The price is music with a steady beat, whose
# repeats fall within 2 s: there the real spot stands clear less often
# (across the 11/4 recording, 89% of looks at it reaching 2 s against 93%
# with the looks of before), and about 1 in
# 45-100 returns a 0.4 s look took at once waits over 2 s for a later look
# or a wide search. Replayed on both nights, resumes came no later in the
# median. Reaching 3 s also takes in the music's longer repeats: worse.
WATCH_RESUME_REACH = 2.0
# After a longer pause, though, the look where the stream would be had it
# played on reaches this far: what puts the stream there is Twitch's player
# after an ad - right there if the stream played on under the ad (in a small
# or side player), less the player's change of latency after a full-screen
# one, likely 0-2 s and sometimes more. Simulated after a 38 s ad on the
# 11/4 recording, returns 2.5 s off played on in about a second at 3 s (16
# of 16) against none within 15 s at 2 s, and looks reaching 3 s locked
# onto no wrong spot within reach on either recorded night.
WATCH_REJOIN_REACH = 3.0
WATCH_FAR_LISTEN = 4.0     # a wide search matches this much of the stream's sound,
WATCH_FAR_BACK = 25.0      # ...from this far behind where it stopped to this far past
WATCH_FAR_AHEAD = 40.0     # ...where it would be had it played on,
WATCH_FAR_REACH = 600.0    # ...but no further than this past where it stopped,
WATCH_FAR_WHOLE = 30.0     # ...and every fourth one after this long paused, the whole film
WATCH_FAR_TAIL = 0.5       # ...and not at all unless its last stretch this long is all sound
WATCH_FAR_PIECE = 0.05     # ...judged in pieces this long
WATCH_FAR_EVERY = ((30.0, 2.0), (120.0, 5.0), (math.inf, 15.0))  # (paused under s, s between)
# A copy of the film that sounds different (WATCH_CENTRE_LOOKS) can carry a
# whole stretch of the film's sound a second or two from where the file has
# it - narration and music laid in at another moment - while its picture
# runs on the film's own time. Followed by its sound, the film leaves the
# stream there: on the 2026-11-12 night's copy every search of 38:15-39:55,
# by the mix or by the centre, found the stream 2.0 s behind where its
# picture was (seen live, 2026-11-23: the film played from there 5 times in
# 6; a cut in the picture showed the stream on its own time), and looks at
# the film's own place heard it on 1 in 6.
#   So a film that has lately been heard at its own place (WATCH_LINE_*: it
# is on the stream's time) and then is not, while its sound is found in the
# stream a little way off, holds its place: that sound is displaced, the
# stream is not. A search says so while the film still plays
# (_watch_displaced), looks then listen at that offset too, and hearing the
# film there counts as hearing it (_watch_held). A return is placed the
# same way (_watch_place): a stream that stopped is behind where it would
# be by as long as it stopped, never ahead - sound found anywhere else that
# near is displaced, and the stream is where it would be. Auto mode leaves
# such sound alone as well (auto_step): it used to move the film onto it.
#   Replayed over that night (two starts, Balanced), against looking for the
# stream by its sound alone: returns over 0.5 s off the stream 0 and 1
# against 8 and 10, the film playing over 0.5 s off for 0 s and 4 s against
# 103 s and 127 s, within 0.1 s of it 78% of the time against 75%, and 7-8
# fewer pauses in 164-172. A night whose copy matched replays unchanged:
# the centre is never listened to there, and nothing is held.
#   The cost: a film not heard at its own place for WATCH_LINE_KEEP is no
# longer taken to be on the stream's time, and is found by its sound again,
# as before - so a stream that itself moves by that little without a stop
# (a streamer skipping a second or two) is followed that much later, where
# it was followed at once. And with an offset known, the end of the film's
# sound was noticed 0.9 s later in those replays (a look at the offset
# half-hearing the talk that follows).
#   On the stream's time says where the film came from, not only what it
# hears. A return from a pause that follows the sound - after a real stop
# only the sound says where the stream is - can put the film on displaced
# sound, and a film there hears itself at its own place as well as any.
# Still held to be on the stream's time, it took the stream for the
# displaced sound once that sound moved on, and held the wrong place: seen
# live on 2026-11-23 after a 6 s stop at 54:29 of that film (1.9 s ahead
# and still held 18 s on, where the search alone let go in 4-5 s), and in
# a replay of that night's other recording for over a minute, every return
# moved back by it - 4 stray looks a minute at the film's own place keep
# WATCH_LINE_LOOKS met. So the film's time on the stream starts afresh
# whenever the film is put where its sound is (_line_break): a return not
# placed by the stream's time, an auto correction of over WATCH_DISP_TOL,
# a sync, a play by hand. It is on the stream's time again WATCH_LINE_SINCE
# later: longer than a displaced stretch lasts (that film's run to 168 s),
# so a film that landed on one has seen it end, lost its sound and been
# found again by then. 60 s was not enough: replayed, a film moved onto the
# 38:15 stretch's sound took the stream for displaced at the stretch's end
# and played 1.9 s behind from there on (83 s off the stream, against 57 s
# with no hold at all).
#   Replayed over the two live recordings of 2026-11-23, stops planted
# inside the displaced stretches: the film played over 0.5 s off the stream
# for 82 s and 81 s of the passes with stops, as it does with no hold (85 s
# and 101 s before this), and for 4 s of the pass that had been 67 s. The
# 2026-11-12 and 2026-11-08 nights replay as before, line for line; of the
# 156 and 165 returns in the pass where the stream never stopped, 0 and 1
# started the film's time afresh. The cost: no hold for WATCH_LINE_SINCE
# after a real stop, a seek, a sync or such a correction - a displaced
# stretch met in that time is followed by its sound, as before the hold
# (that night's pass of ordinary play, found again after a seek a minute
# before the 38:15 stretch: 57 s off the stream, where the hold had 0).
WATCH_DISP_MAX = 3.0       # sound found within this of the film's place, yet not at it
WATCH_DISP_TOL = 0.5       # ...(further than this: looks reach 0.4 s), may be displaced sound;
WATCH_DISP_EVERY = 2.0     # looked for at most this often, while looks miss the film,
WATCH_DISP_LAPSE = 45.0    # ...and forgotten once not heard there for this long
WATCH_LINE_LOOKS = 4       # the film is on the stream's time while this many looks
WATCH_LINE_KEEP = 60.0     # ...in the last this many seconds heard it at its own place,
WATCH_LINE_SINCE = 180.0   # ...and it has played this long since it was last put where its sound is
# A whole-film search runs apart from the others, one at a time: decoding
# the whole film can take a minute (60 s on the PC's first sync), and the
# searches near where the stream stopped used to wait for it. They do not
# keep it cached for long, either: each takes a slot of its own in
# audio_matcher's feature cache, so within a minute of a pause they push
# out what the first sync decoded. After an ad of 30 s or more, a stream
# back beyond the close looks' reach then went unfound until it was done.
WATCH_FAIL_SHOW = 10       # looks in a row that could not be taken before the line says so
# A pause the watcher makes brings the stream's window forward only once it
# has lasted this long. Most of its pauses are over sooner: a streamer
# talking over the film hides it for a second, the stream stalls for a
# moment, and each one flashed the browser forward and back (and took the
# film out of fullscreen). On the 2026-11-08 live test, 32 of the 37 pauses
# the Mac made and played on from were over within 2 s, and 39 of the PC's
# 44 - the Mac's 16 false ones (0.5-1.9 s each) all among them; the 77 s
# stop was not. A real stop shows the streamer this much later.
WATCH_SWAP_HOLD = 2.0
# A film with a centre channel of its own (5.1, 7.1) can be heard by its
# centre alone, where films keep their dialogue (audio_matcher.film_presence):
# the part any two copies of a film share, where their music and effects can
# differ. The watcher starts on the mix alone, as for a stereo film, and
# listens to the centre too - for the rest of the film - once the centre has
# matched the stream clearly better than the mix on enough of its looks:
# the stream's copy sounds different from this file.
#   On the 2026-11-12 VOD (Following: the stream's copy had its music up to
# 10 s elsewhere, cue by cue) that came at the first full count of looks,
# 8-10% of them led by the centre, and a replay of the hour paused Balanced
# 160-165 times against 202-216 on the mix alone - each one unwanted, as
# the stream never stopped; 24-25 against 45-51 outside the stretches whose
# music the stream had elsewhere. Heard by its centre from the start, a
# copy that matched the file (the 2026-11-08 film class) noticed the
# stream's end 0.6 s later, as the centre - speech - half-matches a
# streamer's voice; counted this way, that night never came near (at most
# 0.4% of a count's looks), and its replay was look for look as before. A
# voice alone over a stopped stream, laid on either film, would make about
# 1%. Once the centre is listened to, a stop the streamer talks through is
# noticed a little later (typically 0.1-0.25 s; on simulated stops over the
# copy that differed, 14% instead of 9% took over 5 s).
WATCH_CENTRE_LOOKS = 800     # playing looks counted (2 min or more: 2.2 min into that replay),
WATCH_CENTRE_LEAD = 0.15     # ...where the centre's ncc beats the mix's by more than this;
WATCH_CENTRE_SHARE = 0.05    # over this share of them, the centre is listened to as well

# How quickly it pauses (Settings). A look reads heard at or above `heard`,
# missing under `missing`, unsure between; the film pauses after
# `missing_run` missing looks in a row, or `unheard_run` looks in a row not
# heard (None: never on that count). Measured on realistic streams
# (bench_audio's films and speech: ducking, compression, codecs), 0.6 s
# looks every 0.1 s:
#
#              false pauses a minute while the     a pause noticed after,
#              streamer talks (-5 dB .. +10 dB     median / p90 s (silence,
#              against the film's typical level)   voice, ad)
#   instant    29 .. 75                            0.3-0.6 / 0.6-0.8
#   fast       3.7 .. 17                           0.7-0.8 / 1.0-1.1
#   balanced   1.0 .. 7.4                          0.9-1.0 / 1.1-1.7
#   steady     0.3 .. 2.9                          0.9-1.6 / 1.1-3.8
#
# With nobody talking over the film, none of them paused by mistake. The
# instant rule is the plain one - a look that misses the film is a pause -
# and a voice as loud as the film hides it from a single look often enough
# to stutter the film many times a minute.
WATCH_RULES = {
    "instant": {"heard": 0.35, "missing": 0.35, "missing_run": 2, "unheard_run": None},
    "fast": {"heard": 0.35, "missing": 0.15, "missing_run": 2, "unheard_run": 7},
    "balanced": {"heard": 0.30, "missing": 0.15, "missing_run": 3, "unheard_run": 9},
    "steady": {"heard": 0.30, "missing": 0.15, "missing_run": 3, "unheard_run": None},
}
WATCH_LINES = {   # the line under the main window's switch, per watcher state
    "off": "",
    "nofilm": "Starts once a film is open and synced",
    "needsync": "Starts after the next sync",
    "sync": "Waiting for the sync",
    "party": "Off while a watch party runs",
    "heard": "Hearing the film",
    "quiet": "Film is quiet here",
    "paused": "Stream paused",
    "override": "You played it - following again once it hears the film",
    "byhand": "Film paused",
    "noaudio": "Can't hear this computer's sound",
    "error": "Can't read the film's sound",
    "fault": "Stopped by an error - details in the log",
}
# Picture timing (picture_timing.py): the stream's picture against its sound,
# and the film window's own picture against the player's clock.
MEASURE_FIND = 3.0         # the stream's whole window grabbed first, to find the video
                           # (and on a step at a time while nothing in it moves);
MEASURE_SECONDS = 20.0     # ...then a band through the video, until this long all told
MEASURE_MAX = 60.0         # ...and on, a step at a time, until MEASURE_CUTS clear
MEASURE_CUTS = 5           # cuts are seen or this is reached: a film of long takes
MEASURE_STEP = 5.0         # can go 20 s with only two
GRAB_WIDTH = 160           # grabs shrunk to about this wide
LEAD_SECONDS = 8.0         # grabbing the film's own window after a sync,
LEAD_WIDTH = 320           # ...finer: neighbouring frames of a slow scene are close
LEAD_SETTLE = 25.0         # waiting for a sync's corrections to finish first
LEAD_TRIES = 3             # looks before giving up for this sync: a still or dark
LEAD_RETRY = 10.0          # ...scene names too few frames; s between them
LEAD_RANGE = (-0.05, 0.2)  # a film window lead outside this is not believed
IS_MAC = sys.platform == "darwin"


def fmt_time(s):
    # whole tenths, so rounding carries: rounding only the fraction of
    # 119.96 gave the impossible "1:60.0"
    tenths = int(round(max(0.0, float(s)) * 10))
    whole, frac = divmod(tenths, 10)
    h, rem = divmod(whole, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{sec:02d}.{frac}"
    return f"{m}:{sec:02d}.{frac}"


def parse_time(text):
    """'1:23:45', '23:45', '95' -> seconds; empty -> None."""
    text = text.strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) > 3 or not all(p.strip() for p in parts):
        raise ValueError(f"Cannot parse time '{text}' (use h:mm:ss, m:ss or seconds)")
    total = 0.0
    for p in parts:
        val = float(p)
        if not math.isfinite(val) or val < 0:
            raise ValueError(f"Cannot parse time '{text}' (use h:mm:ss, m:ss or seconds)")
        total = total * 60 + val
    return total


def trusted(score, z):
    return score >= audio_matcher.SCORE_OK and z >= audio_matcher.Z_OK


def _tail_silent(samples, sr):
    """The recording does not end in WATCH_FAR_TAIL of unbroken sound:
    some piece of that stretch is digitally silent. Either the stream
    stopped inside the recording, and what it holds is film from before
    that stop, or it has only just come back, and what it holds is too
    little to place. A recording that is silence and then a blip of sound
    matches nowhere true, and now and then somewhere false with a score
    that passes (seen live, 2026-11-22: 60 ms of sound after 3.9 s of
    silence put the film 17.5 s ahead; of 135 recordings cut that way,
    none with 0.1 s of sound or less matched right and 8 were trusted,
    while with 0.5 s every trusted match was right)."""
    piece = max(1, int(WATCH_FAR_PIECE * sr))
    n = max(1, int(round(WATCH_FAR_TAIL / WATCH_FAR_PIECE)))
    tail = np.abs(samples[-n * piece:])
    if len(tail) < n * piece:
        return True
    return bool((tail.reshape(n, piece).max(axis=1) < audio_capture.SILENCE).any())


def _any_silent(samples, sr):
    """Some WATCH_FAR_PIECE of the recording is digitally silent."""
    piece = max(1, int(WATCH_FAR_PIECE * sr))
    n = len(samples) // piece
    if n == 0:
        return True
    x = np.abs(samples[:n * piece]).reshape(n, piece).max(axis=1)
    return bool((x < audio_capture.SILENCE).any())


def _silent(p):
    """A look at a stream that is digitally silent where the film has
    sound (audio_matcher.film_presence: missing, with nothing matched)."""
    return p.state == "missing" and p.shift is None


def _clear(p):
    """A look whose best alignment stands clear of every other: the film's
    own sound, not a voice that happens to correlate with it there
    (Presence.clear; None from a look that did not measure it)."""
    return p.clear is None or p.clear >= WATCH_RESUME_CLEAR


def _resumable(p):
    """A paused watcher's look that can start (or confirm) a resume."""
    return p.state == "heard" and _clear(p)


def playing_position_at(player, perf):
    """Where `player` was at perf_counter() time `perf`, if it is playing.

    players.clock() pairs a position with the instant it was true, so
    this is exact to the player's own clock rather than off by however
    long ago time() happened to be read.
    """
    clk = player.clock()
    if clk is None:
        return None
    pos, at = clk
    return pos + (perf - at)


class SyncController:
    """The sync engine's orchestration. One per app window."""

    def __init__(self, events, embedded, monitor_factory=None):
        self.q = events
        self.embedded = embedded
        self.external = None
        self.player = embedded
        self.video_path = None
        self._embedded_path = None   # the film the built-in player holds
        self.offset = 0.0            # user's accumulated nudge, seconds
        # Where the film goes against the stream (placement_offset): on its
        # "sound", or on its "picture", which can run behind the sound
        # (picture_lags, per stream: {key: {"lag", "when", "cuts"}}). The
        # film window shows a frame film_lead after the player's clock is
        # there (None: not measured yet), so the clock runs that far ahead.
        self.line_up = "sound"
        self.picture_lags = {}
        self.stream_key = ""         # the stream playing (picture_timing.channel_key)
        self.film_lead = None
        # The platform's screen grabbing, or None where there is none:
        # grab(rect, seconds, width) -> (times, images), and
        # film_picture_rect() -> (x, y, w, h) of the film's picture on
        # screen, or None while it is not showing. Both run on threads.
        self.grab = None
        self.film_picture_rect = None
        self._measuring = False
        self.audio_device = ""       # substring of the capture device name
        self.auto_enabled = False
        self.auto_interval = 30
        self.watch_enabled = True    # Pause with the stream
        self.watch_rule = "balanced"  # how quickly it pauses: a WATCH_RULES key
        # (film, player) a sync last lined up with the stream: the watcher
        # only acts on a film it knows where the stream is against
        self._lined_up = None
        # (film, film time, perf time): where a trusted sync or auto check
        # last heard the stream. The watcher starts from it, so a pause
        # before any look of its own has heard the film can still look
        # where the stream would be had it played on
        self._stream_heard = None
        self._centre_count = None    # the film whose centre is weighed, and how (_centre_look)
        # Pause with the stream's hold on the film's place (WATCH_DISP_MAX), which
        # auto mode respects: when looks lately heard the film at its own place
        # (each one's t0), the first of them since the film was last put where
        # its sound is (None: none yet), and the offset its sound sits at
        # meanwhile ({"d": seconds, "seen": t0}, or None)
        self._line = collections.deque()
        self._line_since = None
        self._disp = None
        self._line_epoch = 0
        self._line_lock = threading.Lock()
        self._ext_saved = None       # the external VLC's saved port and password, if any
        self._surveyed = None        # the film whose typical level was surveyed
        self._prefetching = False
        self.relay_url = "ws://localhost:8765"
        self.host_via = "tunnel"     # "tunnel": host through this computer; "relay": relay_url
        self.position_from = "listen"  # a host's film position: "listen" (heard) or "player"
        self.hosting = None          # hosting.Hosting while hosting through this computer
        self.public_relay = None     # the address viewers use then (wss://….trycloudflare.com)
        self._ended_hosting = []     # Hostings stopped or stopping, for close() to make sure of
        self.session = None          # active HostSession / ViewerSession
        self._closers = []           # threads stopping sessions since ended
        self._monitor_factory = monitor_factory or (
            lambda name: audio_capture.AudioMonitor("loopback", name))
        self._monitor = None
        self._monitor_name = None
        self._lock = threading.Lock()
        self._ext_load_lock = threading.Lock()
        self._busy = False
        self._gen = 0                # bumped by every manual sync, load, or player switch
        self._load_gen = 0           # bumped only by film loads and player switches
        self._closing = False
        self._auto_thread = None
        self._watch_thread = None
        self._now = time.perf_counter   # tests substitute a simulated clock
        # threads the watcher starts (a wide search, a prefetch); tests run
        # them in place
        self._spawn = lambda fn, *args: threading.Thread(
            target=fn, args=args, daemon=True).start()

    def start(self):
        self._auto_thread = threading.Thread(target=self._auto_loop, daemon=True)
        self._auto_thread.start()
        self._watch_thread = threading.Thread(target=self._watch_loop, daemon=True)
        self._watch_thread.start()

    # -------------------------------------------------------------- state

    @property
    def busy(self):
        return self._busy

    def _say(self, text):
        self.q.put(("status", text))

    def session_running(self):
        sess = self.session
        return sess is not None and not sess.stop_flag.is_set()

    def _clear_line(self):
        with self._line_lock:
            self._line.clear()
            self._line_since = None
            self._disp = None
            self._line_epoch += 1

    def _loopback(self):
        """The shared, always-dated stream-audio monitor for the current
        device. Kept open between syncs so a sync can use audio already
        heard; it closes itself after two idle minutes."""
        old = None
        with self._lock:
            if self._monitor is None or self._monitor_name != self.audio_device:
                old = self._monitor
                self._monitor = self._monitor_factory(self.audio_device)
                self._monitor_name = self.audio_device
            mon = self._monitor
        if old is not None:
            old.stop()
        return mon

    # ------------------------------------------------------------ players

    def load_file(self, path):
        """Load `path` into the active player. VLCError propagates for the
        embedded player; external loads report through the queue."""
        if self.player is self.embedded:
            self.embedded.load(path)
            # Named and reset only once it holds: a load that raised used to
            # leave video_path naming a film nothing held, or wipe the old
            # film's watcher/line state.
            with self._lock:
                self.video_path = path
                self._embedded_path = path
                self._lined_up = None          # a new film waits for its first sync
                self._stream_heard = None
                self._centre_count = None      # ...and is heard by its mix alone at first
                self._gen += 1
                self._load_gen += 1
            self._clear_line()
            return
        with self._lock:
            self.video_path = path
            self._lined_up = None
            self._stream_heard = None
            self._centre_count = None
            self._gen += 1
            self._load_gen += 1
            load_gen = self._load_gen
        self._clear_line()
        name = Path(path).name

        def spawn():
            with self._ext_load_lock:
                if (self._closing or self.player is not self.external
                        or self.video_path != path or self._load_gen != load_gen):
                    return
                try:
                    self.external.load(path)
                    if (self._closing or self.player is not self.external
                            or self.video_path != path or self._load_gen != load_gen):
                        try:
                            self.external.pause()
                        except Exception:
                            pass
                        return
                    self._say(f"Loaded {name} in external VLC.")
                except Exception as e:
                    if (not self._closing and self.player is self.external
                            and self.video_path == path and self._load_gen == load_gen):
                        self._say(f"External VLC: {e}")
        threading.Thread(target=spawn, daemon=True).start()

    def use_external(self, mute):
        """Switch playback to the real VLC app. Returns an error message,
        or None on success."""
        try:
            if self.external is None:
                # by the port and password saved with the settings, so a VLC
                # left open by the last run is taken up again, not doubled
                self.external = ExternalPlayer(**(self._ext_saved or {}))
        except VLCError as e:
            return str(e)
        self.embedded.pause()
        with self._lock:
            self.player = self.external
            self._lined_up = None          # VLC starts where it starts: sync it
            self._gen += 1
            self._load_gen += 1
            load_gen = self._load_gen
            path = self.video_path
        if path:
            t = self.embedded.time()

            def spawn():
                with self._ext_load_lock:
                    if (self._closing or self.player is not self.external
                            or self.video_path != path or self._load_gen != load_gen):
                        return
                    try:
                        self.external.load(path)
                        if (self._closing or self.player is not self.external
                                or self.video_path != path or self._load_gen != load_gen):
                            try:
                                self.external.pause()
                            except Exception:
                                pass
                            return
                        if t:
                            self.external.seek(t)
                        self.external.set_mute(mute)
                        self._say("Loaded in external VLC - use Sync/Resync to "
                                  "line it up. Use VLC's own menus for subtitles.")
                    except Exception as e:
                        if (not self._closing and self.player is self.external
                                and self._load_gen == load_gen):
                            self._say(f"External VLC: {e}")
            self._say("Starting external VLC...")
            threading.Thread(target=spawn, daemon=True).start()
        return None

    def use_embedded(self):
        """Switch playback back to the built-in player. VLCError
        propagates, as from load_file.

        A film opened while external VLC had playback went to VLC alone,
        so it is loaded here: the built-in player would otherwise play
        nothing, or the film it had before, and Sync would fail with "No
        video file loaded.". A film it already holds is not reloaded, so
        it keeps its place and its subtitles. A new one waits at its start
        for the first sync, as it does when opened with this player active
        (libvlc ignores a seek before playback starts, so VLC's position
        cannot be carried over the way use_external carries this one's)."""
        path = self.video_path
        if path and self._embedded_path != path:
            self.embedded.load(path)
            self._embedded_path = path
        if self.external is not None:
            self.external.pause()
        with self._lock:
            self.player = self.embedded
            self._lined_up = None          # it sat paused while VLC played
            self._gen += 1
            self._load_gen += 1

    def set_mute(self, mute):
        self.player.set_mute(mute)

    def nudge(self, delta):
        """Shift the picture by `delta` seconds and remember it.

        In a watch party the session owns the playhead and would undo a
        nudge within a second, so the nudge goes to the session instead.
        """
        self.player.nudge(delta)
        if isinstance(self.session, session.ViewerSession) and self.session_running():
            self.session.offset += delta
            return self.session.offset
        self.offset += delta
        return self.offset

    def reset_offset(self):
        if isinstance(self.session, session.ViewerSession) and self.session_running():
            delta = -self.session.offset
            self.session.offset = 0.0
            if abs(delta) >= 0.0005:
                try:
                    self.player.nudge(delta)
                except Exception as e:
                    diagnostics.log(f"offset: could not move the film {delta * 1000:+.0f} ms: {e}")
            return
        delta = -self.offset
        self.offset = 0.0
        if isinstance(self.session, session.ViewerSession):
            self.session.offset = 0.0
        self._shift(delta)

    # ----------------------------------------------------------- placement

    def stream_lag(self):
        """How far the current stream's picture runs behind its sound, as
        measured (0.0 if it has not been)."""
        rec = self.picture_lags.get(self.stream_key)
        return float(rec["lag"]) if rec else 0.0

    def placement_offset(self):
        """Where the film belongs against the stream's sound, in seconds of
        film: the user's nudge, plus the film window's lead (its picture
        shows a frame that long after the clock reaches it, so the clock
        runs ahead), less the stream's picture lag when lining up with the
        stream's picture. Every sync, check and resume places the film by
        this."""
        off = self.offset + (self.film_lead or 0.0)
        if self.line_up == "picture":
            off -= self.stream_lag()
        return off

    def set_line_up(self, mode):
        """Line the film up with the stream's "sound" or its "picture", and
        move it there now."""
        before = self.placement_offset()
        self.line_up = "picture" if mode == "picture" else "sound"
        self._shift(self.placement_offset() - before)

    def set_stream_key(self, key):
        """The stream playing now: its measured picture lag applies."""
        key = key or ""
        if key == self.stream_key:
            return
        before = self.placement_offset()
        self.stream_key = key
        self._shift(self.placement_offset() - before)

    def _shift(self, delta):
        """Move the film by delta seconds, as a nudge does, when a setting
        changes where it belongs. Not in a watch party - the session places
        the film there - and not before there is a film."""
        if abs(delta) < 0.0005 or not self.video_path or self.session_running():
            return
        try:
            self.player.nudge(delta)
        except Exception as e:
            diagnostics.log(f"picture: could not move the film {delta * 1000:+.0f} ms: {e}")

    # --------------------------------------------------------- manual sync

    def _claim(self):
        with self._lock:
            if self._busy:
                return False
            self._busy = True
            self._gen += 1
            return True

    def _release(self):
        with self._lock:
            self._busy = False
        self.q.put(("busy_off",))

    def sync(self, hint_text, mute=True):
        """Search around the hint (or the whole film). Raises ValueError
        for an unparseable hint; returns False if a sync is already
        running."""
        center = parse_time(hint_text)
        if center is None:
            return self.search(None, None, mute)
        return self.search(center - SEARCH_WINDOW, center + SEARCH_WINDOW,
                           mute)

    def resync(self, hint_text, mute=True):
        """Search around where the film is now - mostly backwards, since a
        paused stream leaves the local copy ahead."""
        t = self.player.time()
        if t is None:
            return self.sync(hint_text, mute)
        here = t - self.placement_offset()      # where the stream should be
        return self.search(here - SEARCH_WINDOW, here + 30.0, mute)

    def search(self, a, b, mute=True):
        """Start a sync of the stretch a..b (None for the whole film) in
        the background."""
        with self._lock:
            if self._busy:
                return False
            self._busy = True
            self._gen += 1
            gen = self._gen
            path = self.video_path
            player = self.player
            party = self.session if self.session_running() else None
        args = (a, b, path, player, gen, self.placement_offset(), mute, party)
        threading.Thread(target=self._audio_worker, args=args,
                         daemon=True).start()
        return True

    def _first_sync(self, player):
        """Nothing to lose: the film has never started, so even a weak best
        guess beats staying at 0:00. Once it has a position, a weak match
        must not throw it somewhere random."""
        try:
            return player.time() is None
        except Exception:
            return True

    def _audio_worker(self, a, b, path, player, gen, offset, mute, party=None):
        # (`party`: the watch party this sync was started in, if any. A host
        # places the film for everyone with it - only a party that began
        # since takes the film away from it)
        stale = lambda: (self._closing or self._gen != gen or self.video_path != path
                         or self.player is not player
                         or (self.session_running() and self.session is not party))
        try:
            if stale():
                return
            first = self._first_sync(player)
            mon = self._loopback()
            if not mon.running():
                self._say(f"Listening to the stream ({AUDIO_SYNC_SECONDS:.0f} s)...")
            start = None
            for seconds in (AUDIO_SYNC_SECONDS,) + AUDIO_RETRY_SECONDS:
                if stale():
                    return
                if start is not None:
                    self._say(f"Weak match - listening longer ({seconds:.0f} s)...")
                # the first look uses audio already heard - usually no wait
                # at all; longer looks extend that same recording
                samples, sr, t0, start = mon.capture_span(seconds, start=start)
                if stale():
                    return
                feats = audio_matcher.prep_capture(samples, sr)
                match_t, score, z = audio_matcher.find_match_audio(
                    path, feats, a, b, progress=self._say)
                if stale():
                    return
                ok = trusted(score, z)
                self._log("sync", "audio", a, b, match_t, score, z, seconds,
                          applied=ok or first, offset=offset)
                if ok:
                    break
            apply = ok or first
            exact = False
            if ok:
                match_t, exact = self._refine(samples, sr, match_t, "sync", path=path)
            if stale():
                return
            if apply:
                self._say("Seeking...")
                player.sync_seek(match_t, t0, offset,
                                 waiting=lambda: self._say(self._opening_hint()))
                if stale():
                    return
                self._lined_up = (path, player)
                self._stream_heard = (path, match_t, t0) if ok else None
                self._line_break(t0, "a sync")
                player.set_mute(mute)
                self.q.put(("swap", False, "a sync moved the film"))
                self._after_sync(gen, path=path, player=player, refine=ok and not exact)
            msg = (f"Matched stream audio at {fmt_time(match_t)} "
                   f"(score {score:.1f}, peak z {z:.0f}).")
            if ok:
                msg += " Nudge if the picture leads/lags the voice track."
            elif apply:
                msg += (" Weak match - used as a first guess; " + self._weak_hint())
            else:
                msg += (" Weak match - NOT applied, playback left where it "
                        "was. " + self._weak_hint())
            self._say(msg)
            self.q.put(("synced", {"match": match_t, "at": t0, "trusted": ok,
                                   "applied": apply, "source": "sync"}))
        except Exception as e:
            if not stale():
                self._say(f"Sync failed: {e}")
        finally:
            self._release()

    @staticmethod
    def _opening_hint():
        """Said when the film is slow to start on a sync. A first play
        waits on its file's open, and on a Mac that can be macOS asking
        whether StreamSync may use the film's folder - a prompt that held
        one sync 58 s."""
        if IS_MAC:
            return ("Opening the film... If macOS is asking whether StreamSync "
                    "may open the film's folder, allow it.")
        return "Opening the film... (is its drive awake and connected?)"

    @staticmethod
    def _weak_hint():
        if IS_MAC:
            return ("Check the stream is playing on this Mac with its sound "
                    "on, or try a louder scene.")
        return ("The commentary may be drowning the film audio; try a "
                "louder scene.")

    # ----------------------------------------------------------- auto mode

    def set_auto(self, enabled, interval):
        self.auto_enabled = bool(enabled)
        try:
            if isinstance(interval, bool):
                raise ValueError
            self.auto_interval = max(10, int(interval))
        except (TypeError, ValueError, OverflowError):
            self.auto_interval = 30
        if self.auto_enabled:
            self._say(f"Auto re-sync on: checking every {self.auto_interval} s.")

    def _auto_probe(self, path, lo, hi):
        """One listen+match attempt: (t, score, z, t0) when confident, else
        None. A weak first look gets one longer look before it counts as a
        miss, so a quiet line of dialogue is not mistaken for a pause.
        Silence counts as a miss: a silent stream is a paused stream as far
        as syncing is concerned. A film that cannot be read does not: its
        errors propagate, or a vanished film would pass for a paused
        stream and be waited on forever."""
        mon = self._loopback()
        start = mon.mark()
        centre = self._centre_on()
        for seconds in (AUTO_RECORD_SECONDS, AUTO_RETRY_SECONDS):
            try:
                samples, sr, t0 = mon.capture(seconds, start=start)
                feats = audio_matcher.prep_capture(samples, sr)
            except RuntimeError:    # heard nothing usable: a miss
                return None
            t, score, z = audio_matcher.find_match_audio(
                path, feats, lo, hi, centre=centre)
            if trusted(score, z):
                return t, score, z, t0
        return None

    def auto_step(self, state):
        """One check of auto mode; returns seconds until the next.

        It listens around where the film places the stream and corrects
        any drift over DRIFT_TOLERANCE. A miss is tried again in 10 s,
        counted in state["failures"]: following the stream's pauses is
        the watcher's job (watch_step), and auto mode no longer pauses the
        film. Split out of the loop so tests can drive it without threads
        or sleeps.
        """
        path = self.video_path
        player = self.player
        gen = self._gen
        was_auto = self.auto_enabled
        if not path or not player.is_playing():
            return 5
        clk = player.clock()
        if clk is None:
            return 5
        off = self.placement_offset()
        here = clk[0] - off               # where the stream should be
        hit = self._auto_probe(path, here - 45, here + 50)
        stale = lambda: (self._stale(gen, path, player)
                         or (was_auto and not self.auto_enabled))
        if hit and not stale():
            t, score, z, t0 = hit
            state["failures"] = 0
            # the player is meant to sit at stream + offset
            off = self.placement_offset()
            pos_t0 = playing_position_at(player, t0)
            drift = None if pos_t0 is None else (t + off) - pos_t0
            if (drift is not None and WATCH_DISP_TOL < abs(drift) <= WATCH_DISP_MAX
                    and self._on_line(t0)):
                # Pause with the stream has the film on the stream's time,
                # heard at its own place: sound found this near and not at
                # it is displaced sound (WATCH_DISP_MAX), not drift. Moved
                # onto it, the film left the stream by that much (seen live,
                # 2026-11-22: -1.9 s at film 38:18, and a 41 s pause after)
                self._log("auto", "audio", here - 45, here + 50, t, score, z,
                          AUTO_RECORD_SECONDS, drift=drift, offset=off, applied=False,
                          displaced=True)
                self._note_displaced(drift, t0, f"near {fmt_time(t - drift)} (auto mode)")
                return self.auto_interval
            self._log("auto", "audio", here - 45, here + 50, t, score, z,
                      AUTO_RECORD_SECONDS, drift=drift, offset=off,
                      applied=drift is not None and abs(drift) > DRIFT_TOLERANCE)
            if stale():
                return 1
            if drift is not None and abs(drift) > DRIFT_TOLERANCE:
                player.sync_seek(t, t0, off)
                if abs(drift) > WATCH_DISP_TOL:
                    # moved onto its sound, not trimmed along its own time
                    self._line_break(t0, "auto mode")
                self._say(f"Auto: corrected {drift:+.2f}s drift "
                          f"(score {score:.1f}, z {z:.0f}).")
            if drift is not None:
                # heard and checked: the film is in sync now, moved or
                # not. (drift is None when the player's position at that
                # moment could not be read - it paused, or its clock had
                # not settled - so nothing was checked.)
                self._lined_up = (path, player)
                self._stream_heard = (path, t, t0)
                self.q.put(("synced", {"match": t, "at": t0, "trusted": True,
                                       "applied": abs(drift) > DRIFT_TOLERANCE,
                                       "source": "auto"}))
            return self.auto_interval
        if hit:
            return 1     # a manual sync, load, switch or session overtook this one
        state["failures"] += 1
        self._log("auto", "audio", here - 45, here + 50, None, None, None,
                  AUTO_RETRY_SECONDS, failures=state["failures"])
        return 10

    def _stale(self, gen, path=None, player=None):
        """A manual sync, film load, player switch or watch party overtook
        the snapshot `(gen, path, player)` while auto mode was listening."""
        return (self._busy or self._closing or self._gen != gen
                or self.session_running()
                or (path is not None and self.video_path != path)
                or (player is not None and self.player is not player))

    def _auto_failed(self, state, e):
        """A pass that raised `e`; returns seconds until the next. The same
        failure every time is not a blip - the film's drive unplugged, the
        file moved - and reporting it every interval forever helps no one.
        The first of a run is reported, with one traceback in the log;
        repeats get a log line; the AUTO_FAIL_GIVEUP-th in a row says what
        is wrong once and switches auto mode off."""
        sig = (type(e).__name__, str(e))
        n = state["fail_n"] + 1 if sig == state["fail_sig"] else 1
        state.update(fail_sig=sig, fail_n=n)
        if n == 1:
            self._say(f"Auto-resync check failed: {e}")
            # the three-argument form: Python 3.9 has no one-argument one
            diagnostics.log_block("auto re-sync check failed:", "".join(
                traceback.format_exception(type(e), e, e.__traceback__)))
        elif n < AUTO_FAIL_GIVEUP:
            diagnostics.log(f"auto re-sync check failed again "
                            f"({n}/{AUTO_FAIL_GIVEUP}): {sig[0]}: {e}")
        else:
            diagnostics.log(f"auto re-sync gave up after {n} identical "
                            f"failures: {sig[0]}: {e}")
            if isinstance(e, (OSError, matcher.MatchError)):
                why = ("can't read the film's audio - check the file is "
                       "still available")
            else:
                why = f"the same error kept coming back ({e})"
            self.auto_enabled = False
            self.q.put(("auto_off", f"Auto re-sync stopped: {why}. "
                                    "Turn Keep in sync automatically back on to retry."))
        return max(self.auto_interval, 20)

    def _auto_loop(self):
        state = {"failures": 0, "fail_sig": None, "fail_n": 0}
        next_at = 0.0
        last_began = None
        while not self._closing:
            time.sleep(0.5)
            if (not self.auto_enabled or self._busy or not self.video_path
                    or self.session_running()):  # sessions own the playhead
                # standing aside ends a failure streak: a user retrying
                # (or re-ticking Auto) gets the full tries again
                state.update(failures=0, fail_sig=None, fail_n=0)
                next_at = 0.0
                last_began = None
                continue
            due = next_at if last_began is None else min(next_at, last_began + self.auto_interval)
            if time.monotonic() < due:
                continue
            # a pass is timed from its start: "every 30 s" is every 30 s.
            # A failure backs off from when it failed
            began = time.monotonic()
            try:
                wait = self.auto_step(state)
            except Exception as e:
                last_began = None
                next_at = time.monotonic() + self._auto_failed(state, e)
            else:
                state.update(fail_sig=None, fail_n=0)   # a clean check
                last_began = began
                next_at = began + wait

    # ------------------------------------------------ pause with the stream
    #
    # The watcher. While the switch is on and a sync has lined this film up
    # with the stream, it looks at the stream's last WATCH_LOOK seconds
    # every WATCH_TICK and asks whether the film's own sound is in it where
    # the film places the stream. Only the film's track decides: quiet
    # there, nothing is decided; sound there that the stream carries, the
    # film plays on (and a steady drift is corrected); sound there that the
    # stream does not carry, for as long as the chosen rule asks
    # (WATCH_RULES), the film pauses. Paused, it listens for the stream to
    # come back where it stopped - or where it would be had it played on,
    # when the "pause" was talk-over it could not hear through - and plays
    # the film from the exact spot. Wider searches, on their own thread,
    # find a stream that comes back somewhere else: an ad that rejoined
    # live, a streamer who jumped.

    def set_watch(self, enabled):
        self.watch_enabled = bool(enabled)

    def set_watch_rule(self, rule):
        if rule in WATCH_RULES:
            self.watch_rule = rule

    @staticmethod
    def watch_state():
        """A fresh watcher state for watch_step."""
        return {"mode": "idle", "missing": 0, "not_heard": 0, "heard": None,
                "stop_at": None, "drift": [], "cand": None, "shown": None,
                "token": 0, "far_busy": False, "whole_busy": False, "far_hit": None,
                "far_n": 0, "fails": 0, "fail_sig": None, "fail_n": 0, "swap_at": None,
                "disp_next": 0.0, "disp_busy": False}

    def _watch_show(self, state, key):
        if state["shown"] != key:
            state["shown"] = key
            self.q.put(("watch", key, WATCH_LINES[key]))

    def _watch_reset(self, state, mode):
        """Into `mode`, with every streak over. The token moves on, so a
        wide search still running for the last pause finds nothing."""
        state.update(mode=mode, missing=0, not_heard=0, cand=None, far_hit=None,
                     cont=None, token=state["token"] + 1, swap_at=None)
        state["drift"] = []

    def _watch_idle(self, state, why):
        if state["mode"] != "idle":
            self._watch_reset(state, "idle")
            state["heard"] = None
            self._clear_line()           # lined up afresh by whatever comes next
        self._watch_show(state, why)
        return 0.25

    def _watch_stale(self, path, player, gen):
        return (self._closing or not self.watch_enabled or self._busy
                or self.session_running() or self._gen != gen
                or self.video_path != path or self.player is not player
                or self._lined_up != (path, player))

    def watch_step(self, state):
        """One look of Pause with the stream; returns seconds until the
        next. `state` is watch_state()'s, carried across looks. Split out
        of the loop so tests can drive it without threads or sleeps."""
        if self._closing:
            return 0.25
        path = self.video_path
        player = self.player
        gen = self._gen
        if not self.watch_enabled:
            return self._watch_idle(state, "off")
        if not path:
            return self._watch_idle(state, "nofilm")
        if self.session_running():
            return self._watch_idle(state, "party")     # the session owns the playhead
        if self._busy:
            # a manual sync is deciding. A pause the watcher made stays its
            # own meanwhile: a sync that is not applied leaves the film
            # paused, and nobody else would play it when the stream returns.
            # Discard any pre-sync far_hit so a stale search never fires after.
            if state["mode"] == "paused":
                state["far_hit"] = None
                state["token"] += 1
                self._watch_show(state, "sync")
                return 0.25
            return self._watch_idle(state, "sync")
        if self._lined_up != (path, player):
            return self._watch_idle(state, "needsync")
        if state["mode"] == "paused":
            if not player.is_playing():
                if state.get("gen") != gen:
                    state["gen"] = gen     # a sync came and went without playing it
                    state["far_hit"] = None
                    state["token"] += 1
                self._watch_show(state, "paused")
                return self._watch_paused(state, path, player, gen)
            # played meanwhile: a sync lines the film up afresh; anyone
            # else - the user - is obeyed until the film is heard again.
            # Either way the film is where that put it, not where the
            # stream's own time would have it
            synced = gen != state.get("gen")
            self._line_break(self._now(), "a sync" if synced else "played by hand")
            if synced:
                self._watch_reset(state, "playing")
            else:
                self._watch_reset(state, "override")
                diagnostics.log("watch: played by hand while the stream was paused - "
                                "following again once the film is heard")
            state["gen"] = gen
            return WATCH_TICK
        if state["mode"] == "idle":
            self._watch_reset(state, "playing")
            state["gen"] = gen
            heard = self._stream_heard
            if heard is not None and heard[0] == path:
                state["heard"] = heard[1:]
            self._watch_survey()
        elif state.get("gen") != gen:
            # a fast sync completed between watcher ticks
            state["gen"] = gen
            state["missing"] = state["not_heard"] = 0
            state["drift"] = []
            heard = self._stream_heard
            if heard is not None and heard[0] == path:
                state["heard"] = heard[1:]
            if state["mode"] == "override":
                state["mode"] = "playing"
        if not player.is_playing():
            # paused by the user (or the film ended): theirs to play again
            state["missing"] = state["not_heard"] = 0
            if state["shown"] != "byhand":
                self._line_break(self._now(), "paused by hand")
            self._watch_show(state, "byhand")
            return 0.25
        return self._watch_playing(state, path, player, gen)

    def _watch_capture(self, state):
        """The stream's last WATCH_LOOK seconds as (samples, sr, t0), or
        None when there are none to take yet."""
        try:
            samples, sr, t0, _ = self._loopback().capture_span(
                WATCH_LOOK, timeout=WATCH_LOOK + 1.0, allow_silence=True)
        except RuntimeError as e:
            state["fails"] += 1
            if state["fails"] == 1:
                diagnostics.log(f"watch: no look at the stream: {e}")
            if state["fails"] >= WATCH_FAIL_SHOW:
                self._watch_show(state, "noaudio")
            return None
        state["fails"] = 0
        return samples, sr, t0

    def _watch_playing(self, state, path, player, gen):
        # While a sync's or a resume's corrections still move the film (a
        # seek, then a trim: 2 to 5 s), the stream is still listened to,
        # against the line the film is heading for - where the stream was
        # heard, the truer of the two until the film is on it - but only
        # for silence: a stream gone digitally silent where the film has
        # sound has stopped, whatever the film is doing. Not listening at
        # all let the film play through a stop that began just after a
        # resume (seen live, 2026-11-22: 6 s into it). Any other look
        # waits for the film to settle: replayed on a copy that sounds
        # different from the stream's (2026-11-12), counting those too
        # paused the film 11-15% more often, in stretches the corrections
        # used to carry it through.
        settling = getattr(player, "settling", lambda: False)()
        cap = self._watch_capture(state)
        if cap is None or self._watch_stale(path, player, gen):
            return WATCH_TICK
        samples, sr, t0 = cap
        if settling:
            pos = getattr(player, "heading", lambda at: None)(t0)
        else:
            pos = playing_position_at(player, t0)
        if pos is None:
            return WATCH_TICK            # its clock has not settled since a seek
        at = pos - self.placement_offset()      # where the stream should be at t0
        rule = WATCH_RULES[self.watch_rule]
        p = audio_matcher.film_presence(path, samples, sr, at,
                                        heard=rule["heard"], missing=rule["missing"])
        if self._watch_stale(path, player, gen):
            return WATCH_TICK
        p = self._centre_look(p, rule, path=path)
        if state["mode"] == "override":
            # the film heard again ends an override: a resume in all but
            # name, judged as resume looks are, by the mix alone
            p = audio_matcher.mix_only(p, rule["heard"], rule["missing"])
        self._watch_prefetch(at, path=path)
        if settling and not _silent(p):
            state["missing"] = state["not_heard"] = 0
            return WATCH_TICK
        if p.state == "quiet":
            state["missing"] = state["not_heard"] = 0
            state["drift"] = []
            self._watch_show(state, "quiet")
            return WATCH_TICK
        if p.state == "heard" and p.clear is not None and p.clear < WATCH_HEARD_CLEAR:
            # heard, but not standing clear of the look's other alignments:
            # as likely a voice over a stopped stream as the film. It
            # neither restarts the count toward a pause nor adds to it
            state["drift"] = []
            return WATCH_TICK
        if p.state == "heard":
            state["missing"] = state["not_heard"] = 0
            state["heard"] = (at + p.shift, t0)
            with self._line_lock:
                line = self._line
                line.append(t0)              # heard at its own place (WATCH_LINE_LOOKS)
                while line and t0 - line[0] > WATCH_LINE_KEEP:
                    line.popleft()
                if self._line_since is None:
                    self._line_since = t0    # ...for the first time since it was put there
            if state["mode"] == "override":
                state["mode"] = "playing"
                diagnostics.log("watch: the film is heard again - following the stream's pauses")
            self._watch_show(state, "heard")
            self._watch_drift(state, p, at, t0, path, player, gen)
            return WATCH_TICK
        state["drift"] = []
        if state["mode"] == "override":
            self._watch_show(state, "override")
            return WATCH_TICK
        if not _silent(p) and self._watch_held(state, path, player, gen, samples, sr, at, t0, rule):
            return WATCH_TICK
        state["not_heard"] += 1
        state["missing"] = state["missing"] + 1 if p.state == "missing" else 0
        if state["not_heard"] == 1:
            state["stop_at"] = at        # it stopped after the last heard look, by this one
            state["stop_t0"] = t0
        if (state["missing"] >= rule["missing_run"]
                or (rule["unheard_run"] is not None
                    and state["not_heard"] >= rule["unheard_run"])):
            self._watch_pause(state, p, path, player, gen)
        return WATCH_TICK

    def _on_line_unlocked(self, t):
        if not (self.watch_enabled and self._centre_on()):
            return False
        if self._line_since is None or t - self._line_since < WATCH_LINE_SINCE:
            return False
        return (sum(1 for u in self._line if 0.0 <= t - u <= WATCH_LINE_KEEP)
                >= WATCH_LINE_LOOKS)

    def _on_line(self, t):
        """Whether the film was on the stream's time at `t` (a look's t0):
        heard at its own place by WATCH_LINE_LOOKS looks in the
        WATCH_LINE_KEEP seconds before, and playing on its own time for
        WATCH_LINE_SINCE since it was last put where its sound is
        (_line_break). Only ever so for a copy that sounds different (the
        hold is for those), with the watcher on."""
        with self._line_lock:
            return self._on_line_unlocked(t)

    def _line_break(self, t, why):
        """The film was put where its sound is - by `why`, at `t` - and not
        where the stream would be by its own time. Whether that is the
        stream's time is not known: the sound may be displaced, and a film
        on it would take the stream for the displaced sound (see
        WATCH_LINE_SINCE). Its time on the stream starts afresh with the
        next look that hears it; the offset known meanwhile was measured
        from where it stood, and goes."""
        with self._line_lock:
            was_on = self._on_line_unlocked(t)
            self._line.clear()
            self._line_since = None
            self._disp = None
            self._line_epoch += 1
        if was_on:
            diagnostics.log(f"watch: the film follows its sound ({why}) - not held to its "
                            f"place for the next {WATCH_LINE_SINCE:.0f} s")

    def _displaced(self, t):
        """The offset the film's sound is known to sit at in the stream
        around `t` (a look's t0), or None: forgotten WATCH_DISP_LAPSE after
        it was last heard there."""
        with self._line_lock:
            disp = self._disp
            if disp is not None and t - disp["seen"] > WATCH_DISP_LAPSE:
                disp = self._disp = None
            return dict(disp) if disp is not None else None

    def _touch_displaced(self, t):
        with self._line_lock:
            if self._disp is not None:
                self._disp["seen"] = max(self._disp["seen"], t)

    def _watch_held(self, state, path, player, gen, samples, sr, at, t0, rule):
        """A playing look that did not hear the film where the film is.
        True when it hears the film at the offset its sound is known to sit
        at here (see WATCH_DISP_MAX): the film holds its place, and the look
        counts as hearing it - on the film's own time, so nothing is moved.
        Otherwise a search for such an offset is started (_watch_displaced),
        and the look counts as it stood. Only for a copy that sounds
        different, and only while the film is on the stream's time."""
        if not self._on_line(t0):
            return False
        disp = self._displaced(t0)
        if disp is not None:
            q = audio_matcher.film_presence(path, samples, sr, at + disp["d"],
                                            heard=rule["heard"], missing=rule["missing"])
            if self._watch_stale(path, player, gen):
                return True
            if q.state == "heard" and (q.clear is None or q.clear >= WATCH_HEARD_CLEAR):
                self._touch_displaced(t0)
                state["missing"] = state["not_heard"] = 0
                state["heard"] = (at, t0)        # the stream is where the film is
                self._watch_show(state, "heard")
                return True
        if t0 >= state["disp_next"] and not state["disp_busy"]:
            state["disp_next"] = t0 + WATCH_DISP_EVERY
            state["disp_busy"] = True
            with self._line_lock:
                epoch = self._line_epoch
            self._spawn(self._watch_displaced, state, gen, path, at, t0, epoch)
        return False

    def _watch_displaced(self, state, gen, path, at, t_look, epoch=None):
        """On a thread, while the film plays and a look has missed it: the
        stream's last WATCH_FAR_LISTEN seconds - which reach back to when
        the film was still heard - searched as a wide search is, around the
        film's own place (`at` at the look's t_look). Found between
        WATCH_DISP_TOL and WATCH_DISP_MAX from it, the film's sound is
        displaced there (self._disp); a recording with silence in it is
        left alone - the stream may have stopped inside it and be that far
        behind in earnest."""
        try:
            samples, sr, t0, _ = self._loopback().capture_span(WATCH_FAR_LISTEN, timeout=2.0)
            if _any_silent(samples, sr):
                return
            place = at + (t0 - t_look)       # the film's own place at the recording's start
            feats = audio_matcher.prep_capture(samples, sr)
            t, score, z = audio_matcher.find_match_audio(
                path, feats, place - WATCH_FAR_BACK, place + WATCH_FAR_AHEAD, centre=True)
            off = t - place
            # (a pause since is no reason to drop it: the resume wants it; a
            # sync, line break, or another film since is)
            if (trusted(score, z) and self._gen == gen and self.video_path == path
                    and not self._closing
                    and state["mode"] in ("playing", "paused")
                    and WATCH_DISP_TOL < abs(off) <= WATCH_DISP_MAX):
                self._note_displaced(off, t_look, f"near {fmt_time(place)} "
                                                  f"(score {score:.1f}, z {z:.1f})",
                                     epoch=epoch)
        except RuntimeError:
            pass      # a silent stream or a gap (MatchError too): nothing to find
        except Exception as e:
            diagnostics.log(f"watch: a search for displaced sound failed: "
                            f"{type(e).__name__}: {e}")
        finally:
            state["disp_busy"] = False

    def _note_displaced(self, off, t, where, epoch=None):
        """The film's sound was found `off` s from the film's place while
        the film is on the stream's time: remembered, and said once."""
        with self._line_lock:
            if epoch is not None and self._line_epoch != epoch:
                return
            known = self._disp
            if known is not None and t - known["seen"] > WATCH_DISP_LAPSE:
                known = None
            self._disp = {"d": off, "seen": t}
            log_it = known is None or abs(known["d"] - off) > WATCH_DISP_TOL
        if log_it:
            diagnostics.log(f"watch: the film's sound is in the stream {off:+.2f} s from the "
                            f"film's place {where} - holding its place")

    def _watch_place(self, state, where, t0, span):
        """(the film time to play from, a note for the log, whether that is
        on the stream's own time) for a stream whose sound was found at
        `where` at t0, in a recording `span` long. `where` itself - unless
        the film was on the stream's time when it stopped hearing it and
        that sound is displaced (see WATCH_DISP_MAX): found at the offset
        the film's sound is known to sit at here, or where no stream that
        merely stopped can be - ahead of where it would be had it played
        on, or further behind it than a stop since the film was last heard
        allows. Then the stream is where it would be by its own time. Where
        a stop accounts for the sound's place both ways - the film's own
        sound after a stop, or displaced sound after a shorter one - it is
        the film's own, as it was always placed.
          On the stream's own time: the place it would have had it played
        on, or one of those. Anything else follows the sound, and the film's
        time on the stream starts afresh (_line_break)."""
        heard = state["heard"]
        stopped = state.get("stop_t0")
        if heard is None or stopped is None:
            return where, "", False
        hf, ht = heard
        off = where - (hf + (t0 - ht))       # from where it would be had it played on
        if abs(off) <= WATCH_DISP_TOL:
            return where, "", True           # where it would be: it never stopped
        if not self._on_line(stopped):
            return where, "", False
        # The furthest behind a stopped stream can be: it stopped after the
        # film was last heard, and was back by the end of the recording it
        # is found in - the stop can lie inside that recording, and a wide
        # search's is WATCH_FAR_LISTEN long. Measured to the recording's
        # start, a 3 s stop inside one read as sound no stopped stream could
        # make, and the film played from where the stream would be had it
        # never stopped: ahead by the stop (in a replay of the 2026-11-23
        # recording, at 38:48, and at the two returns after it).
        slack = max(0.0, t0 + span - ht) + WATCH_DISP_TOL
        disp = self._displaced(stopped)
        if disp is not None:
            back = off - disp["d"]           # the stream itself, were this the displaced sound
            if abs(back) <= WATCH_DISP_TOL or (off < 0 and -off > slack and -slack <= back <= 0):
                self._touch_displaced(t0)
                return (where - disp["d"],
                        f", its sound {disp['d']:+.2f} s from the film's here", True)
        if abs(off) <= WATCH_DISP_MAX and (off > 0 or -off > slack):
            self._note_displaced(off, max(t0, stopped), f"near {fmt_time(where - off)} (a return)")
            return where - off, f", its sound {off:+.2f} s from the film's here", True
        return where, "", False

    def _centre_look(self, p, rule, path=None):
        """A playing look as the watcher takes it: the mix's alone
        (audio_matcher.mix_only) until this film's centre has matched the
        stream clearly better than its mix on enough looks - over
        WATCH_CENTRE_SHARE of the last WATCH_CENTRE_LOOKS, by more than
        WATCH_CENTRE_LEAD - and from then on, for as long as this film is
        open, the better of the two (see WATCH_CENTRE_LOOKS). Looks the film
        is quiet for, or the stream silent, count neither way."""
        path = self.video_path if path is None else path
        count = self._centre_count
        if count is None or count["path"] != path:
            count = self._centre_count = {"path": path, "on": False, "led": 0,
                                          "looks": collections.deque()}
        if count["on"]:
            return p
        if p.mix is not None and p.centre is not None:
            looks = count["looks"]
            led = p.centre.ncc - p.mix.ncc > WATCH_CENTRE_LEAD
            looks.append(led)
            count["led"] += led
            if len(looks) > WATCH_CENTRE_LOOKS:
                count["led"] -= looks.popleft()
            share = count["led"] / WATCH_CENTRE_LOOKS
            if len(looks) == WATCH_CENTRE_LOOKS and share > WATCH_CENTRE_SHARE:
                count["on"] = True
                looks.clear()
                diagnostics.log(
                    f"watch: this copy of the film sounds different from the stream's - its "
                    f"dialogue (centre channel) matched clearly better than its mix on "
                    f"{share:.0%} of {WATCH_CENTRE_LOOKS} looks; listening to it as well")
                return p
        return audio_matcher.mix_only(p, rule["heard"], rule["missing"])

    def _centre_on(self):
        """Whether the open film is heard by its centre as well (_centre_look)."""
        count = self._centre_count
        return count is not None and count["on"] and count["path"] == self.video_path

    def _watch_drift(self, state, p, at, t0, path, player, gen):
        """A heard look off by more than DRIFT_TOLERANCE, the same way as
        the looks just before it, moves the film there.

        Once a film is heard by its centre as well (_centre_look), drift is
        judged by the centre's numbers alone, whichever sound answered the
        look: the dialogue is where any copy of the film lines up. Its mix
        can line up elsewhere - on the 2026-11-12 replay the file's music sat
        a fraction of a second to seconds off the stream's, cue by cue - and
        judged by whichever sound answered, the film was moved onto the
        music and back again (30-31 corrections in a replay of that hour
        against 16-22, 13-15 of them leaving it off the dialogue); judged by
        the centre, 21-22 behind the centre's latch, 8-9 of them still
        leaving the film off the dialogue for a few seconds, as many as by
        the mix alone (8-11). A look whose centre doesn't hear the film
        counts neither way, and so does one from a stretch whose centre is
        silent."""
        if p.centre is not None:
            if p.centre.ncc < WATCH_RULES[self.watch_rule]["heard"]:
                return
            p = p._replace(ncc=p.centre.ncc, shift=p.centre.shift, clear=p.centre.clear)
        elif self._centre_on():
            return                       # no centre here to judge by, and the mix may be off
        if not _clear(p):
            return                       # might be a voice: neither for nor against
        if abs(p.shift) <= DRIFT_TOLERANCE:
            state["drift"] = []
            return
        recent = (state["drift"] + [p.shift])[-WATCH_DRIFT_LOOKS:]
        state["drift"] = recent
        if len(recent) < WATCH_DRIFT_LOOKS or max(recent) - min(recent) > WATCH_DRIFT_AGREE:
            return
        if self._watch_stale(path, player, gen):
            return
        where = at + p.shift             # the film time the stream carried at t0
        player.sync_seek(where, t0, self.placement_offset())
        self._lined_up = (path, player)
        state["drift"] = []
        self._say(f"Pause with the stream: corrected {p.shift:+.2f} s drift.")
        diagnostics.log(f"watch: corrected {p.shift:+.3f} s drift at {fmt_time(where)} "
                        f"(ncc {p.ncc:.2f}{', centre' if p.centre is not None else ''})")
        self.q.put(("synced", {"match": where, "at": t0, "trusted": True,
                               "applied": True, "source": "auto"}))

    def _watch_pause(self, state, p, path, player, gen):
        if self._watch_stale(path, player, gen):
            return
        # The stream stopped after the last heard look and by the first
        # look that did not hear it: about half a look into that one.
        pp = state["stop_at"] + 0.5 * WATCH_LOOK
        player.pause()
        now = self._now()
        self._watch_reset(state, "paused")
        # Sound heard before the end of that first look can still hold
        # film from before the stop: a look or a wide search over it would
        # "find" the stream where it was, and play the film while the
        # stream stays paused. Only what was heard after counts.
        # The stream's window comes forward only if the pause lasts
        # (WATCH_SWAP_HOLD): _watch_paused sends for it.
        state.update(gen=gen, pp=pp, paused_at=now, far_next=now + 1.0, far_n=0,
                     quiet_from=state["stop_t0"] + WATCH_LOOK,
                     swap_at=now + WATCH_SWAP_HOLD)
        self._watch_show(state, "paused")
        diagnostics.log(f"watch: paused - the film's sound is missing from the stream near "
                        f"{fmt_time(pp)} (ncc {p.ncc:.2f}, film {p.level_db:+.0f} dB, "
                        f"rule {self.watch_rule}"
                        + (f", centre {p.centre.ncc:.2f}" if p.centre is not None else "") + ")")

    def _far_hit_still_live(self, t0):
        """If a wide search took longer than WATCH_FAR_TAIL (e.g. a slow
        whole-film decode), re-verify the stream has not gone silent since."""
        if self._now() - (t0 + WATCH_FAR_LISTEN) <= WATCH_FAR_TAIL:
            return True
        try:
            tail, sr, _, _ = self._loopback().capture_span(
                WATCH_FAR_TAIL, timeout=1.0, allow_silence=True)
        except RuntimeError:
            return False
        return not _tail_silent(tail, sr)

    def _watch_paused(self, state, path, player, gen):
        hit = state["far_hit"]
        if hit is not None:
            state["far_hit"] = None
            if hit[0] == state["token"] and self._far_hit_still_live(hit[2]):
                return self._watch_resume(state, hit[1], hit[2], "found by a wide search",
                                          WATCH_FAR_LISTEN, path=path, player=player, gen=gen)
        cap = self._watch_capture(state)
        if self._watch_stale(path, player, gen):
            return WATCH_TICK
        if cap is not None and cap[2] < state["quiet_from"]:
            cap = None                   # it still holds sound from before the stop
        if cap is not None:
            resumed = self._watch_listen(state, path, player, gen, *cap)
            if resumed is not None:
                return resumed
        if self._watch_stale(path, player, gen):
            return WATCH_TICK
        now = self._now()
        if state["swap_at"] is not None and now >= state["swap_at"]:
            # still paused: a stop worth showing the streamer for
            state["swap_at"] = None
            self.q.put(("swap", True, "pause with the stream: the film's sound stopped"))
        if now >= state["far_next"] and not state["far_busy"]:
            self._watch_far_start(state, path, gen, now)
        return WATCH_TICK

    def _watch_listen(self, state, path, player, gen, samples, sr, t0):
        """Paused, one look for the stream coming back. A look that hears
        the film well and clear of any other alignment is a candidate; the
        film plays once a look WATCH_RESUME_GAP or more later agrees with
        it on where the stream is. That second look is taken where the
        candidate says the stream has got to by then, so a resume found at
        the edge of the look back where it stopped is not lost as the
        stream moves on past it. Each look reaches WATCH_RESUME_REACH either
        side (after a longer pause, the look where it would be had it played
        on reaches WATCH_REJOIN_REACH), so a stream back a second or two
        from where it is looked for is found there, and a stretch of film
        that merely repeats the stream's sound nearby does not stand clear
        of the real one - nor, where the repeat is strong (a steady beat),
        does the real one, and the resume waits for a later look or a wide
        search. Looks stop at the film's start. They hear the film's mix
        alone, even once the film is heard by its centre too while it plays
        (_centre_look): a voice over a stopped stream is speech, as the
        centre is. Over 3360 stops with streamers' and audiobook voices laid
        on two films' pauses (20 hours), looks taking the better of the two
        restarted the film 6 times, the mix alone 2 - as before. Returns
        watch_step's wait once the film plays, else None."""
        heard = max(WATCH_RULES[self.watch_rule]["heard"], WATCH_RESUME_HEARD)
        reach = WATCH_RESUME_REACH
        use_feats = getattr(audio_matcher.film_presence, "_accepts_feats", False)
        prepped = None

        def look(at, lo, hi):
            nonlocal prepped
            if use_feats:
                if (prepped is None and isinstance(samples, np.ndarray)
                        and float(np.abs(samples).max(initial=0.0)) > 1e-5):
                    prepped = audio_matcher.prep_capture(samples, sr)
                return audio_matcher.film_presence(path, samples, sr, at, lo=lo, hi=hi,
                                                   heard=heard, centre=False, feats=prepped)
            return audio_matcher.film_presence(path, samples, sr, at, lo=lo, hi=hi,
                                               heard=heard, centre=False)

        cand = state["cand"]
        if cand is not None and t0 - cand[1] > 1.0:
            cand = state["cand"] = None      # never confirmed: start over
        if cand is not None:
            pred = cand[0] + (t0 - cand[1])
            # a look reaching back past the film's start would answer quiet
            p = look(pred, max(-reach, -pred), reach)
            if _resumable(p) and abs(p.shift) <= WATCH_RESUME_AGREE:
                if t0 - cand[1] >= WATCH_RESUME_GAP:
                    # two looks, apart enough to hear different sound,
                    # agreeing on where the stream is: play the film
                    return self._watch_resume(state, pred + p.shift, t0,
                                              "the film's sound is back",
                                              path=path, player=player, gen=gen)
                return None                  # agrees, too soon to count as a second
        # back where it stopped (the resume can be anywhere in the look), and
        # where it would be had it played on: a "pause" that was a stretch of
        # talk-over the looks could not hear through, or Twitch rejoining
        # live after an ad. Close together, one look covers both, so each
        # spot's alignment is weighed against the other's
        pp = state["pp"]
        looks = [(pp, -(WATCH_LOOK + reach), reach)]
        if state["heard"] is not None:
            hf, ht = state["heard"]
            cont = hf + (t0 - ht)
            state["cont"] = cont
            if abs(cont - pp) <= 2 * reach:
                looks = [(pp, min(-(WATCH_LOOK + reach), cont - pp - reach),
                          max(reach, cont - pp + reach))]
            elif cont > pp:
                looks.append((cont, -WATCH_REJOIN_REACH, WATCH_REJOIN_REACH))
        best = None
        for at, lo, hi in looks:
            p = look(at, max(lo, -at), hi)
            if _resumable(p) and (best is None or p.ncc > best[0].ncc):
                best = (p, at)
        if best is not None:
            p, at = best
            where = at + p.shift         # the film time the stream carried at t0
            if cand is None or abs((where - cand[0]) - (t0 - cand[1])) > WATCH_RESUME_AGREE:
                state["cand"] = (where, t0)  # the first look, or one that disagrees
            elif t0 - cand[1] >= WATCH_RESUME_GAP:
                return self._watch_resume(state, where, t0, "the film's sound is back",
                                          path=path, player=player, gen=gen)
        return None

    def _watch_far_start(self, state, path, gen, now):
        since = now - state["paused_at"]
        every = next(e for limit, e in WATCH_FAR_EVERY if since < limit)
        state["far_next"] = now + every
        state["far_n"] += 1
        if (since >= WATCH_FAR_WHOLE and state["far_n"] % 4 == 0
                and not state["whole_busy"]):
            lo = hi = None               # the whole film: a jump anywhere
        else:
            # where it would be had it played on, up to WATCH_FAR_REACH: a
            # long pause (the streamer away an hour, music on) must not
            # scan ever more of the film at every search
            pp = state["pp"]
            lo = pp - WATCH_FAR_BACK
            hi = min(max(pp, state.get("cont") or pp), pp + WATCH_FAR_REACH) + WATCH_FAR_AHEAD
        # the whole film on its own flag: the near searches go on meanwhile
        state["whole_busy" if lo is None else "far_busy"] = True
        self._spawn(self._watch_far, state, state["token"], path, lo, hi,
                    state["quiet_from"], gen)

    def _watch_far(self, state, token, path, lo, hi, quiet_from, gen=None):
        """A wide search, on a thread of its own: the stream's last
        WATCH_FAR_LISTEN seconds matched from lo to hi (None: the whole
        film), once all of them were heard after quiet_from and only if
        they end in unbroken sound (the stream did not stop inside them,
        and has not only just come back). A trusted
        match is left in state["far_hit"] for the next look to play the
        film from."""
        try:
            samples, sr, t0, _ = self._loopback().capture_span(WATCH_FAR_LISTEN, timeout=2.0)
            if t0 < quiet_from:
                return            # it still holds film from before the stop: not yet
            # quiet_from only knows the stop the watcher paused for. The
            # stream can stop (again) while the film is already paused - a
            # real stop inside a pause it did not cause (the film's sound
            # missed where the stream's copy differs): the recording then
            # holds the film up to that stop, matches it there, and the
            # film would play while the stream stays stopped (seen live,
            # 2026-11-20: played 2.5 s before the stream did). A stream
            # that still plays does not end in silence - and one just
            # back from a stop is left for the next search, which will
            # hold enough of it to place.
            if _tail_silent(samples, sr):
                return
            feats = audio_matcher.prep_capture(samples, sr)
            # Once the film is heard by its centre as well (_centre_look:
            # the stream's copy sounds different), it is looked for in its
            # centre alone. In the mix, a recording the stream's music or
            # effects fill is found where the file has that sound - in
            # such a copy, seconds from where the stream is - and with a
            # score that passes: the film played from 9.2 s ahead (seen
            # live, 2026-11-22; the 2026-11-12 replays land there too).
            #   Of 1237 recordings across that film while its stream
            # played, searched as here, the mix placed 962 right and 35
            # wrong, the centre 1042 and 24 - and the centre first, the mix
            # where it finds nothing, 1067 and 37: no fallback. Replayed,
            # that hour's wide searches left the film off the stream 3-5
            # times against 8-11 (the 9.7 s one gone; one of 8.7 s new in
            # one replay), and it played over 0.5 s off for 103-127 s
            # against 140-143, with 5-6 more pauses in 160-166. The centre
            # does not cure it: for a few stretches of that film its own
            # sound sits 1.5-2 s from the stream's. A voice with no film
            # under it passed for the film in neither (134 recordings,
            # 1742 searches each: none by the centre, one by the mix).
            centre = self._centre_on()
            t, score, z = audio_matcher.find_match_audio(path, feats, lo, hi, centre=centre)
            if (trusted(score, z) and state["token"] == token
                    and not self._closing and self.video_path == path
                    and (gen is None or self._gen == gen)
                    and not self._busy and not self.session_running()
                    and self._far_hit_still_live(t0)):
                self._log("watch", "audio", lo, hi, t, score, z, WATCH_FAR_LISTEN,
                          applied=True, **({"by": "centre"} if centre else {}))
                state["far_hit"] = (token, t, t0)
        except RuntimeError:
            pass      # a silent stream or a gap (MatchError too): nothing to find yet
        except Exception as e:
            diagnostics.log(f"watch: a wide search failed: {type(e).__name__}: {e}")
        finally:
            state["whole_busy" if lo is None else "far_busy"] = False

    def _watch_resume(self, state, where, t0, why, span=WATCH_LOOK,
                      path=None, player=None, gen=None):
        """Play the film from `where`, the film time the stream carried at
        t0 - the start of the recording it was found in, `span` long."""
        path = self.video_path if path is None else path
        player = self.player if player is None else player
        gen = self._gen if gen is None else gen
        if self._watch_stale(path, player, gen):
            return WATCH_TICK
        paused = self._now() - state["paused_at"]
        where, note, kept = self._watch_place(state, where, t0, span)
        why += note
        if not kept:
            self._line_break(t0, "a return")
        try:
            player.sync_seek(where, t0, self.placement_offset())
        except VLCError as e:
            diagnostics.log(f"watch: could not play the film again: {e}")
            self._say(f"Pause with the stream: couldn't play the film again ({e}).")
            state.update(far_hit=None, cand=None)    # found afresh before another try
            return 1.0
        self._lined_up = (path, player)
        self._watch_reset(state, "playing")
        state["gen"] = gen
        state["heard"] = (where, t0)
        self._stream_heard = (path, where, t0)
        self.q.put(("swap", False, "pause with the stream: the stream resumed"))
        self.q.put(("synced", {"match": where, "at": t0, "trusted": True,
                               "applied": True, "source": "resume"}))
        self._watch_show(state, "heard")
        diagnostics.log(f"watch: resumed at {fmt_time(where)} after {paused:.1f} s - {why}")
        return WATCH_TICK

    def _watch_survey(self):
        """Once per film, on a thread: stretches heard from across it, so
        its typical level holds from the first look (survey_typical)."""
        path = self.video_path
        if self._surveyed == path or not Path(path).is_file():
            return
        self._surveyed = path

        def run():
            try:
                audio_matcher.survey_typical(path)
            except Exception as e:
                diagnostics.log(f"watch: could not survey the film's level: "
                                f"{type(e).__name__}: {e}")
        self._spawn(run)

    def _watch_prefetch(self, at, path=None):
        """The film's next block of sound, decoded ahead on a thread, so a
        look never waits on ffmpeg as playback moves into it."""
        path = self.video_path if path is None else path
        nxt = audio_matcher.presence_block_start(at + 20.0)
        if self._prefetching or audio_matcher.presence_cached(path, nxt):
            return
        self._prefetching = True

        def run():
            try:
                audio_matcher.film_block(path, nxt)
            except Exception as e:
                diagnostics.log(f"watch: could not decode ahead at {fmt_time(nxt)}: {e}")
            finally:
                self._prefetching = False
        self._spawn(run)

    def _watch_failed(self, state, e):
        """A look that raised `e`; returns seconds until the next. Logged
        once a run, with a traceback; said on the line once it repeats."""
        sig = (type(e).__name__, str(e))
        n = state["fail_n"] + 1 if sig == state["fail_sig"] else 1
        state.update(fail_sig=sig, fail_n=n)
        if n == 1:
            diagnostics.log_block("pause with the stream: a look failed:", "".join(
                traceback.format_exception(type(e), e, e.__traceback__)))
        if n >= 3:
            self._watch_show(state, "error" if isinstance(e, (OSError, matcher.MatchError))
                             else "fault")
        return 2.0 if n >= 3 else 0.5

    def _watch_loop(self):
        state = self.watch_state()
        while not self._closing:
            try:
                wait = self.watch_step(state)
            except Exception as e:
                wait = self._watch_failed(state, e)
            else:
                state.update(fail_sig=None, fail_n=0)
            time.sleep(wait)

    # ------------------------------------------------------ picture timing

    @property
    def measuring(self):
        return self._measuring

    def measure_stream_picture(self, stream_rect, key):
        """Time the stream's picture against its sound, on a thread: about
        MEASURE_SECONDS of its window, grabbed, against the stream's sound
        heard over the same time. stream_rect() gives the window's inside
        on screen (None once it is gone or hidden); key names the stream.
        Posts ("picture", {"what": "stream", "ok", "key", ...}) when done.
        Returns False if a measurement is already running or this
        platform cannot grab the screen."""
        if self._measuring or self.grab is None or not self.video_path:
            return False
        self._measuring = True
        threading.Thread(target=self._measure_stream_worker, args=(stream_rect, key),
                         daemon=True).start()
        return True

    def _grab_stream_cuts(self, stream_rect):
        """When the stream's video showed each cut (perf_counter times),
        and how many grabs a second saw them.

        First the whole window, to find the video in it: MEASURE_FIND
        seconds, and on a step at a time while nothing in it has moved
        enough. Those grabs time nothing - a whole window is too slow to
        grab at every refresh (picture_timing.band). Then a band through
        the video, a step at a time, until MEASURE_SECONDS have passed all
        told and MEASURE_CUTS clear cuts have been seen, or MEASURE_MAX.
        Only each band grab's change from the one before is kept, so a
        minute of them costs little."""
        pt = picture_timing
        rect = stream_rect()
        if rect is None:
            raise RuntimeError("the stream's window is not on screen")
        whole, found, spent = [], None, 0.0
        while found is None:
            if spent >= MEASURE_MAX:
                raise RuntimeError("no moving picture in the stream's window")
            step = MEASURE_STEP if whole else MEASURE_FIND
            whole.append(self.grab(rect, step, GRAB_WIDTH)[1])
            spent += step
            found = pt.video_rect(np.concatenate(whole))
        x0, y0, x1, y1 = found
        sx, sy = rect[2] / whole[0].shape[2], rect[3] / whole[0].shape[1]
        video = (rect[0] + int(x0 * sx), rect[1] + int(y0 * sy),
                 int((x1 - x0) * sx), int((y1 - y0) * sy))
        whole = None
        area, _ = pt.band(video)
        changes, last = [], None        # (times, change) per step; the last grab seen
        while True:
            times, images = self.grab(area, MEASURE_STEP, GRAB_WIDTH)
            spent += MEASURE_STEP
            norm = pt.normalize(images)
            if last is not None:
                times = np.concatenate([[last[0]], times])
                norm = np.concatenate([last[1][None], norm])
            changes.append((times[1:], pt.change(norm)))
            last = (times[-1], norm[-1])
            if spent < MEASURE_SECONDS:
                continue
            t = np.concatenate([c[0] for c in changes])
            sig = np.concatenate([c[1] for c in changes])
            if (len(pt.cuts(t, sig, threshold=pt.CLEAR_CUT)) >= MEASURE_CUTS
                    or spent >= MEASURE_MAX):
                return pt.cuts(t, sig), pt.grab_rate(t)

    def _measure_stream_worker(self, stream_rect, key):
        info = {"what": "stream", "ok": False, "key": key}
        path = self.video_path
        player = self.player
        try:
            mon = self._loopback()
            start = mon.mark()
            began = time.perf_counter()
            seen, rate = self._grab_stream_cuts(stream_rect)
            heard = time.perf_counter() - began
            samples, sr, t0, _ = mon.capture_span(heard, start=start, timeout=5.0)
            here = player.time() if self.player is player else None
            lo, hi = (None, None)
            if here is not None:
                here -= self.placement_offset()
                lo, hi = here - SEARCH_WINDOW, here + SEARCH_WINDOW
            match_t, score, z = audio_matcher.find_match_audio(
                path, audio_matcher.prep_capture(samples, sr), lo, hi)
            if not trusted(score, z):
                raise RuntimeError("the film's sound was not clear in the stream")
            match_t, _ = self._refine(samples, sr, match_t, "picture timing", path=path)
            lag_lo, lag_hi = picture_timing.LAG_RANGE
            pts, frames = picture_timing.decode_frames(
                path, match_t - lag_hi - 0.1, heard + lag_hi - lag_lo + 0.2, (64, 36))
            film_cuts = picture_timing.cuts(
                pts[1:], picture_timing.change(picture_timing.normalize(frames)))
            res = picture_timing.stream_lag(seen, lambda t: match_t + (t - t0), film_cuts)
            if res is None:
                raise RuntimeError(f"too few scene changes to go by ({len(seen)} seen)")
            before = self.placement_offset()
            with self._lock:
                self.picture_lags[key] = {"lag": round(res["lag"], 4), "cuts": res["cuts"],
                                          "when": time.strftime("%Y-%m-%d %H:%M")}
                self.stream_key = key
            if (not self._closing and self.video_path == path
                    and self.player is player and not self.session_running()):
                self._shift(self.placement_offset() - before)
            info.update(ok=True, lag=res["lag"], cuts=res["cuts"], seen=res["seen"])
            diagnostics.log(f"picture: {key or 'the stream'}'s picture runs "
                            f"{res['lag'] * 1000:+.0f} ms behind its sound ({res['cuts']} of "
                            f"{res['seen']} cuts agree, spread {res['spread'] * 1000:.0f} ms; "
                            f"grabbed {rate:.0f} times a second; "
                            f"sound matched at {match_t:.3f}, z {z:.1f})")
        except Exception as e:
            info["why"] = str(e)
            diagnostics.log(f"picture: timing {key or 'the stream'} failed: {e}")
        finally:
            self._measuring = False
            self.q.put(("picture", info))

    def _refine(self, samples, sr, match_t, what, path=None):
        """(match_t made exact from the recording, True) - audio_matcher.
        refine_match - or (match_t, False) when the recording is not clear
        enough for that. A refinement is a line in the log (its size says
        how far out the matcher was), and so is a refinement that failed
        outright."""
        path = self.video_path if path is None else path
        try:
            fine = audio_matcher.refine_match(samples, sr, path, match_t)
        except Exception as e:
            diagnostics.log(f"{what}: refining match {match_t:.3f} failed: {e}")
            return match_t, False
        if fine is None:
            return match_t, False
        diagnostics.log(f"{what}: match {match_t:.3f} refined to {fine:.4f} "
                        f"({(fine - match_t) * 1000:+.1f} ms)")
        return fine, True

    def _after_sync(self, gen, path=None, player=None, refine=False):
        """What follows a sync, on a thread: with refine, the sync made
        exact on fresh sound (its own recording could not do it); then the
        film window's own picture timed against the player's clock - only
        the built-in player's window is StreamSync's to grab. One after the
        other, as each moves the film and must not measure while the other
        does."""
        path = self.video_path if path is None else path
        player = self.player if player is None else player
        film = (self.grab is not None and self.film_picture_rect is not None
                and player is self.embedded and not self._closing)
        if not (refine or film):
            return

        def run():
            if refine:
                self._refine_worker(gen, path=path, player=player)
            if film:
                self._time_film_worker(gen, path=path)
        threading.Thread(target=run, daemon=True).start()

    def _refine_worker(self, gen, path=None, player=None):
        """A sync whose own recording was not clear enough to make exact (a
        quiet scene, a voice over it, a stream still settling after a jump)
        is only as good as the matcher's 16 ms steps - one left the film 21
        ms off the stream. So the stream is heard again, REFINE_LISTEN s at
        a time, up to REFINE_TRIES times, that sound made exact against
        where the film has put it, and the film moved by the difference.
        A difference over REFINE_FIX is the stream itself having moved
        since the match - a stand-in VLC's sound settled 68 ms from where a
        sync just after its seek heard it - and is followed only once a
        second look agrees with it, so a stream still on the move is not
        chased."""
        path = self.video_path if path is None else path
        player = self.player if player is None else player
        moved_on = lambda: (self._gen != gen or self._closing or self.video_path != path
                            or self.player is not player or self.session_running())
        try:
            mon = self._loopback()
            seen = None                 # a big difference, waiting on a second look
            for _ in range(REFINE_TRIES):
                give_up = time.monotonic() + LEAD_SETTLE
                while player.settling() and time.monotonic() < give_up:
                    if moved_on():
                        return
                    time.sleep(0.1)
                if moved_on():
                    return
                start = mon.mark()
                samples, sr, t1, _ = mon.capture_span(REFINE_LISTEN, start=start,
                                                      timeout=REFINE_LISTEN + 5.0)
                pos = playing_position_at(player, t1)
                if moved_on():
                    return
                if pos is None or player.settling():
                    continue                # paused, or being corrected meanwhile
                off = self.placement_offset()
                fine = audio_matcher.refine_match(samples, sr, path, pos - off)
                if moved_on():
                    return
                if fine is None:
                    continue
                drift = fine + off - pos
                if abs(drift) > REFINE_FIX and (seen is None
                                                or abs(drift - seen) > REFINE_SAME):
                    seen = drift            # the stream moved: is it still moving?
                    continue
                if moved_on():
                    return
                diagnostics.log(f"sync: made exact on {REFINE_LISTEN:.0f} s more of the "
                                f"stream - the film moved {drift * 1000:+.1f} ms"
                                + (" (the stream had moved since the match; seen twice)"
                                   if abs(drift) > REFINE_FIX else ""))
                self._shift(drift)
                return
            if seen is not None:
                diagnostics.log(f"sync: the stream's sound moved {seen * 1000:+.0f} ms from "
                                "the match and no second look agreed; the film stays as "
                                "matched")
            else:
                diagnostics.log(f"sync: not made exact - the stream's sound was not clear "
                                f"enough in {REFINE_TRIES} more looks; the film stays as "
                                "matched")
        except Exception as e:
            diagnostics.log(f"sync: making the match exact stopped: {e}")

    def _time_film_worker(self, gen, path=None):
        path = self.video_path if path is None else path
        player = self.embedded
        moved_on = lambda: (self._gen != gen or self._closing or self.video_path != path
                            or self.player is not player or self.session_running())
        try:
            time.sleep(1.0)
            for attempt in range(LEAD_TRIES):
                if attempt:
                    end = time.monotonic() + LEAD_RETRY
                    while time.monotonic() < end:
                        if moved_on():
                            return
                        time.sleep(0.2)
                res = self._time_film_once(player, moved_on, path)
                if res is None:
                    return              # moved on, or not to be timed now (logged)
                if res:
                    break
            else:
                diagnostics.log(f"picture: the film window could not be timed in {LEAD_TRIES} "
                                "tries (still or dark scenes)"
                                + ("" if self.film_lead is None else
                                   f"; still allowing {self.film_lead * 1000:.1f} ms"))
                return
            if moved_on():
                return
            before = self.placement_offset()
            self.film_lead = (res["lead"] if self.film_lead is None
                              else 0.5 * self.film_lead + 0.5 * res["lead"])
            self._shift(self.placement_offset() - before)
            diagnostics.log(f"picture: the film window shows frames {res['lead'] * 1000:.1f} ms "
                            f"after the player's clock ({res['frames']} frames, spread "
                            f"{res['spread'] * 1000:.1f} ms, grabbed {res['rate']:.0f} times a "
                            f"second); allowing {self.film_lead * 1000:.1f} ms")
            self.q.put(("picture", {"what": "film", "ok": True, "lead": self.film_lead}))
        except Exception as e:
            diagnostics.log(f"picture: timing the film window failed: {e}")

    def _time_film_once(self, player, moved_on, path):
        """One look at the film window: picture_timing.film_lead's result;
        {} when the frames were not clear enough this time (try again); None
        when it is not to be timed now - moved on, or why logged."""
        give_up = time.monotonic() + LEAD_SETTLE
        while player.settling() and time.monotonic() < give_up:
            if moved_on():
                return None
            time.sleep(0.1)
        rect = self.film_picture_rect()
        skip = ("" if moved_on() else
                "the sync was still settling" if player.settling() else
                "the film is not playing" if not player.is_playing() else
                "the film window is not showing" if rect is None else None)
        if skip is not None:
            if skip:
                diagnostics.log(f"picture: the film window was not timed: {skip}")
            return None
        clk_before = player.clock()
        if clk_before is None:
            return {}
        band, crop = picture_timing.band(rect)      # as the stream's is grabbed
        times, images = self.grab(band, LEAD_SECONDS, LEAD_WIDTH)
        clk_after = player.clock()
        if moved_on():
            return None
        if (player.settling() or clk_after is None
                or abs((clk_after[0] - clk_before[0]) - (clk_after[1] - clk_before[1])) > 0.015):
            return {}                   # corrected or drifted meanwhile: look again
        pos = clk_after[0] + (times - clk_after[1])
        lo = float(pos.min()) - 0.5
        pts, frames = picture_timing.decode_frames(
            path, lo, float(pos.max()) - lo + 0.5, (images.shape[2], images.shape[1]),
            crop=crop)
        if moved_on():
            return None
        res = picture_timing.film_lead(times, picture_timing.normalize(images), pos,
                                       pts, picture_timing.normalize(frames))
        if res is None or not LEAD_RANGE[0] <= res["lead"] <= LEAD_RANGE[1]:
            return {}
        res["rate"] = picture_timing.grab_rate(times)
        return res

    # ----------------------------------------------------------- sessions

    def host(self, relay_url, password, from_player, mic_name, delay_hint, title,
             remember_relay=True):
        """remember_relay=False for this computer's own relay: its address
        lasts one party, and must not replace the relay saved for joining.
        It also means the tunnel and relay in ctl.hosting are this party's
        own (begin_hosting made them), so only the rest of the last party
        is ended."""
        self._end_last_party(keep=None if remember_relay else self.hosting)
        if remember_relay:
            self.relay_url = relay_url
        src = None
        if from_player:
            player = self.player
            src = player.clock_state
        self.session = session.HostSession(
            relay_url, self.video_path, self.q, password=password,
            position_source=src, mic_name=mic_name,
            speaker_name=self.audio_device, default_delay=delay_hint,
            title=title)
        self.session.start()

    def join(self, relay_url, code, password, mute):
        self._end_last_party()
        self._lined_up = None          # the host places the film now, not the stream
        self.relay_url = relay_url
        self.session = session.ViewerSession(
            relay_url, code, self.video_path, self.player, self.q,
            password=password, speaker_name=self.audio_device)
        self.session.start()
        self.player.set_mute(mute)

    def leave(self):
        if self.session is not None:
            self._end_session()
        elif self.hosting is not None:
            self.stop_hosting()       # left while the tunnel was still opening

    def _end_last_party(self, keep=None):
        """What is left of the last party, ended before another starts. A
        session that ends by itself (a lost relay, a refused join) stays
        until Leave - the Watch party window says why it ended from it -
        and a tunnel host's tunnel and relay stay with it. Started over
        them, the new party's Start hosting never turned into Cancel (the
        window reads an opening tunnel as one with no session), and
        begin_hosting() dropped the old tunnel without stopping it: its
        cloudflared outlived StreamSync. `keep`: a Hosting the new party
        opened itself, left alone."""
        if self.session is not None:
            own = self.hosting if self.hosting is keep else None
            if own is not None:
                self.hosting = None          # out of _end_session's reach
            self._end_session()              # the session, and its tunnel with it
            if own is not None:
                self.hosting = own
        if self.hosting is not None and self.hosting is not keep:
            self.stop_hosting()              # a tunnel still opening: a second press

    # Hosting through this computer: hosting.Hosting runs the relay inside
    # StreamSync and a quick tunnel to it. The host's session then talks to
    # the relay directly, and viewers come in through the tunnel.

    def find_cloudflared(self):
        """(path, version, own) - see hosting.find. A few file checks and a
        `cloudflared --version`: quick enough for the Tk thread."""
        return hosting.find()

    def begin_hosting(self):
        """The Hosting for a party from this computer, made on the Tk thread
        before open_tunnel runs: a Cancel pressed at once finds it to stop,
        and the window reads 'opening' from the start. What is left of
        the last party is ended first (_end_last_party)."""
        self._end_last_party()
        h = hosting.Hosting()
        h.on_down = lambda: self._tunnel_down(h)
        self.hosting = h
        return h

    def open_tunnel(self, h, exe, download, say):
        """thread: begin_hosting()'s `h` opened - the relay here and a quick
        tunnel to it, once cloudflared is downloaded if `download`. Returns
        (local_url, public_url) once the tunnel's address resolves. Raises
        hosting.Cancelled if stop_hosting() came first, otherwise
        RuntimeError (a DownloadError for the download) with the reason.
        say(text) reports progress."""
        try:
            if download:
                say(f"Downloading cloudflared from Cloudflare's releases on GitHub "
                    f"(about {hosting.APPROX_MB} MB)...")
                shown = [0]

                def progress(done, total):
                    if h.cancelled:
                        raise hosting.Cancelled()
                    pct = int(done * 100 / total) if total else 0
                    if pct >= shown[0] + 10:
                        shown[0] = pct
                        say(f"Downloading cloudflared... {pct}%")
                exe, version = hosting.download(progress=progress)
                diagnostics.log(f"hosting: downloaded cloudflared {version} to {exe}, "
                                "checksum and Cloudflare's signature checked")
            public = h.start(exe, say)
        except BaseException as e:
            h.stop()
            if self.hosting is h:
                self.hosting = None
            if not isinstance(e, hosting.Cancelled):
                detail = getattr(e, "detail", "")
                diagnostics.log(f"hosting: could not open the tunnel: {e}"
                                + (f" ({detail})" if detail else ""))
            raise
        live = (f"in DNS after {h.dns_seconds:.1f} s" if h.dns_live
                else f"not in DNS yet after {h.dns_seconds or 0:.0f} s")
        diagnostics.log(f"hosting: relay at {h.local_url}, tunnel at {public} ({live})")
        return h.local_url, public

    def stop_hosting(self):
        """Close this computer's tunnel and relay, or cancel them opening.
        In the background: cloudflared can take seconds to exit."""
        with self._lock:
            h, self.hosting = self.hosting, None
            self.public_relay = None
            if h is not None:
                self._ended_hosting.append(h)
        if h is not None:
            threading.Thread(target=h.stop, daemon=True).start()

    def _tunnel_down(self, h):
        """cloudflared ended by itself in the middle of a party (its thread)."""
        diagnostics.log("hosting: cloudflared stopped by itself")
        if self.hosting is h and self.session_running():
            self.q.put(("session", "The Cloudflare tunnel stopped, so viewers can't reach "
                                   "the party now. Leave, then host again for a new address."))

    def _end_session(self):
        """Stop the session in the background. Stopping says goodbye to
        the relay and waits out the websocket's closing handshake - seconds
        on an unreachable relay, which is just when people reach for Leave
        - and the shells call this on the UI thread. The stop flag goes up
        before this returns, so the session's loops (a viewer's drives the
        player) stand down at their next check of it. The thread is kept
        for close(): quitting straight after Leave must not stop the
        player under a goodbye still going out."""
        sess, self.session = self.session, None
        sess.stop_flag.set()
        # this computer's relay and tunnel go after the session: its goodbye
        # goes out through them
        h, self.hosting = self.hosting, None
        self.public_relay = None
        if h is not None:
            self._ended_hosting.append(h)

        def stop():
            try:
                sess.stop()
            except Exception as e:
                diagnostics.log(f"session stop failed: {e!r}")
            if h is not None:
                try:
                    h.stop()
                except Exception as e:
                    diagnostics.log(f"hosting stop failed: {e!r}")
        closer = threading.Thread(target=stop, daemon=True)
        closer.start()
        self._closers = [t for t in self._closers if t.is_alive()] + [closer]

    # ------------------------------------------------------------ logging

    def _log(self, what, method, a, b, t, score, z, seconds, **extra):
        """One line per match decision, so a real session leaves the
        evidence needed to tune thresholds instead of nothing at all."""
        def f(v, spec):
            return "-" if v is None else format(v, spec)
        parts = [f"{what} {method}", f"window {f(a, '.1f')}..{f(b, '.1f')}",
                 f"match {f(t, '.3f')}", f"score {f(score, '.3f')}",
                 f"z {f(z, '.1f')}", f"rec {f(seconds, '.0f')}s"]
        for k, v in extra.items():
            parts.append(f"{k} {v:+.3f}" if isinstance(v, float) else f"{k} {v}")
        diagnostics.log("  ".join(parts))

    # ------------------------------------------------------------ settings

    @staticmethod
    def _finite_num(val):
        return (not isinstance(val, bool)
                and isinstance(val, (int, float))
                and math.isfinite(val))

    def save_config(self, ui):
        """Write the controller's settings plus the shell's `ui` dict."""
        with self._lock:
            picture_lags = {k: dict(v) if isinstance(v, dict) else v
                            for k, v in self.picture_lags.items()}
        cfg = dict(ui)
        cfg.update({
            "video_path": self.video_path,
            "audio_device": self.audio_device,
            "auto_interval": self.auto_interval,
            "pause_with_stream": self.watch_enabled,
            "pause_rule": self.watch_rule,
            "relay_url": self.relay_url,
            "host_via": self.host_via,
            "position_from": self.position_from,
            "line_up": self.line_up,
            "picture_lags": picture_lags,
            "stream_key": self.stream_key,
            "film_lead": self.film_lead,
        })
        ext = self.external
        handle = ext_handle({"port": getattr(ext, "port", None),
                             "password": getattr(ext, "password", None)}) or self._ext_saved
        if handle:
            cfg["external_vlc"] = handle
        payload = json.dumps(cfg)
        try:
            fd, tmp_name = tempfile.mkstemp(prefix=".streamsync-", suffix=".tmp",
                                            dir=str(CONFIG_PATH.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                os.replace(tmp_name, CONFIG_PATH)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError:
            # The log is the only witness: a save that fails silently on
            # exit looks identical to one that worked.
            diagnostics.log_block("config save FAILED:",
                                  traceback.format_exc())
            return
        diagnostics.log(f"config saved (auto={self.auto_enabled} "
                        f"pause_with_stream={self.watch_enabled} rule={self.watch_rule})")

    def load_config(self):
        """Apply the controller's saved settings; return the whole dict so
        the shell can restore its own. Loads the saved film if it still
        exists (the shell must be ready for that - macOS shows its video
        window first)."""
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(cfg, dict):
            return {}
        dev = cfg.get("audio_device")
        self.audio_device = dev if isinstance(dev, str) else ""
        raw_interval = cfg.get("auto_interval", 30)
        try:
            if isinstance(raw_interval, bool):
                raise ValueError
            self.auto_interval = max(10, int(raw_interval))
        except (TypeError, ValueError, OverflowError):
            self.auto_interval = 30
        # Pause with the stream replaced auto mode's "Follow the stream's
        # pauses", and starts as that was left (on, unless switched off)
        self.watch_enabled = bool(cfg.get("pause_with_stream", cfg.get("auto_follow", True)))
        rule = cfg.get("pause_rule")
        if isinstance(rule, str) and rule in WATCH_RULES:
            self.watch_rule = rule
        relay = cfg.get("relay_url")
        if isinstance(relay, str) and relay:
            self.relay_url = relay
        via = cfg.get("host_via")
        if isinstance(via, str) and via in ("tunnel", "relay"):
            self.host_via = via
        pf = cfg.get("position_from")
        if isinstance(pf, str) and pf in ("listen", "player"):
            self.position_from = pf
        lu = cfg.get("line_up")
        if isinstance(lu, str) and lu in ("sound", "picture"):
            self.line_up = lu
        lags = cfg.get("picture_lags")
        if isinstance(lags, dict):
            lo, hi = picture_timing.LAG_RANGE
            self.picture_lags = {
                str(k): v for k, v in lags.items()
                if isinstance(v, dict) and self._finite_num(v.get("lag"))
                and lo <= v["lag"] <= hi}
        sk = cfg.get("stream_key")
        self.stream_key = sk if isinstance(sk, str) else ""
        lead = cfg.get("film_lead")
        if self._finite_num(lead) and LEAD_RANGE[0] <= lead <= LEAD_RANGE[1]:
            self.film_lead = float(lead)
        self._ext_saved = ext_handle(cfg.get("external_vlc"))
        return cfg

    def film_to_restore(self, cfg):
        path = cfg.get("video_path")
        if not isinstance(path, str) or not path:
            return None
        try:
            return path if Path(path).is_file() else None
        except (OSError, ValueError):
            return None

    # ------------------------------------------------------------ shutdown

    def close(self):
        self._closing = True
        if self.session is not None:
            self._end_session()
        elif self.hosting is not None:
            self.stop_hosting()
        # give each goodbye - this session's, or one still going out from
        # a Leave just before - a moment to go out before the player
        # stops, but a dead relay must not hold the window open for its
        # whole close timeout: SESSION_CLOSE_WAIT in all, not each
        deadline = time.monotonic() + SESSION_CLOSE_WAIT
        for closer in self._closers:
            closer.join(max(0.0, deadline - time.monotonic()))
        # cloudflared is a process of its own: one still exiting now would
        # outlive StreamSync, holding a dead tunnel open
        for h in self._ended_hosting:
            h.kill()
        if self._monitor is not None:
            self._monitor.stop()
        if self.external is not None:
            try:
                self.external.stop()
            except Exception:
                pass
        try:
            self.embedded.stop()
        except Exception:
            pass
