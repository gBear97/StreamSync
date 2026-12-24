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
    ("lock", info)       how well the film keeps step (track_step), on every
                         change of "locked" and every few seconds: info is
                         {"error": seconds the film is ahead (+) or behind (-)
                         of where it belongs, None while that is not known,
                         "at": the perf_counter time it was measured,
                         "locked": it is known, and the film is in step}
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
CLOCK_NOTES_EVERY = 300.0  # how often the log says how well the film's clock could be read: on
                           # three real nights 18-40% of auto checks could not read it, on two
                           # others under 2%, and nothing on record said why
TRACKS_TRIED = 4           # a film's soundtracks tried before a sync gives up,
TRACKS_AGAIN = 600.0       # ...and not again for this long: a whole 3 h film takes half a
                           # minute each, and it is mostly the stream that is at fault
# A recording the stream stopped or jumped in holds film from before that, and
# placed the film there: Sync pressed within 3 s of a stop or a jump landed on
# the old line. So a recording is used from its last break on, if that leaves
# AUTO_RECORD_SECONDS, and is started afresh there if not (_hear). Digital
# silence is a break where the film, by the match, has sound: a film's own
# silence is in its stream too, and a clean track is silent between any two
# lines (counted as breaks, those made a sync wait 15 s where 0.2 will do).
BREAK_SILENCE = 0.2        # digital silence this long is a break
BREAK_LEVEL = 1e-5         # ...(under this, not SILENCE: with the stream's volume turned down, a
                           # film's quiet moments peak under that),
BREAK_TRIES = 3            # ...and a recording is started afresh at most this often
JUMP_PIECE = 1.0           # a match whose film is not heard in the recording's last piece this
                           # long is checked against what comes next (_past_a_jump)
AUTO_RECORD_SECONDS = 4.0  # auto-mode recording length
AUTO_RETRY_SECONDS = 8.0   # one longer look before counting a failure
AUTO_WIDEN = 3             # from this many misses running it looks WATCH_FAR_REACH either way,
AUTO_WHOLE = 4             # ...and every so many of those over the whole film
AUTO_FAIL_GIVEUP = 3       # an auto check failing the same way this many
                           # times running is not a blip: stop, and say so
# Drift over this is put right by auto mode's checks (the watcher's looks and
# the tracker go by finer ones: WATCH_DRIFT_OVER, TRACK_BANDS). The film is
# often watched muted against the stream's own sound, where lips show a slip
# of a tenth of a second. On the 2026-11-04 live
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
# A heard look standing less than this clear may be a voice that resembles
# the film: it does not say where the stream is (the film's place, a drift,
# the end of a Play by hand). On the 2026-11-04 live test a streamer talking
# through his pause made such looks now and then.
WATCH_HEARD_CLEAR = 0.15
# The watcher's looks measure drift too, for a stream the tracker cannot hear
# (track_step: a copy at another speed, or mixed anew). One look standing
# WATCH_RESUME_CLEAR (a voice that passes for the film moves nothing) puts the
# stream within 7 ms 99 times in 100, the middle of ten within 3: so ten that
# share no sound and agree this well move the film by their middle, once it is
# this far off. Three looks 0.1 s apart used to do, for 0.1 s: 0.8 s of sound,
# and 8 of 18 such moves on real nights were undone within a minute; a passage
# 0.23 s out of place for 0.7 s moved the film in 8 of 12 tries.
WATCH_DRIFT_LOOKS = 10
WATCH_DRIFT_AGREE = 0.02
WATCH_DRIFT_OVER = 0.025
WATCH_DRIFT_KEEP = 30.0    # none of the looks older than this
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
# A wide search can find the film where the stream is not: a loop of music or a
# stream's interlude matches the same spot of the film again and again. A stream
# moves on with the clock, so once the film was played from such a match and
# then not heard there, a match this near it is followed only if it and the one
# before it are as far apart in the film as in time.
WATCH_FAR_SAME = 5.0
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

# When it pauses. Every look is weighed as evidence for one of three things
# (watch_weigh): the film is plainly in the stream; it is there, hidden
# under a voice; or it is gone. What the looks before it said is carried
# along, so what counts is how likely "gone" has become against the other
# two, not how many looks in a row missed the film: a streamer talking over
# the film makes long runs of misses, a run of nine about 11 times in five
# minutes of heavy commentary, each of which paused the film.
#   WATCH_EVIDENCE says how much a look's best correlation tells (rows: up to
# WATCH_NCC_STEPS), and whether that best lies where the film was last heard
# (within WATCH_SAME_PLACE) or elsewhere in the look's reach. The film, however
# faint, correlates best at its own place; a voice alone does so anywhere, at
# the film's place 1 time in 8. Each pair is ln(how often such a look comes
# with the film plain, and with it gone, against with it hidden), a natural
# log so that looks add up. Measured on simulated streams (generated
# films under two voices, 6-12 dB over the film, ducked, compressed, coded);
# to measure again after a change to film_presence, record its looks beside
# the truth and count them.
WATCH_NCC_STEPS = (0.15, 0.25, 0.35, 0.45, 0.60)
WATCH_SAME_PLACE = 0.05
WATCH_EVIDENCE = {
    "elsewhere": ((-3.0, 1.5), (-3.7, 0.9), (-3.2, 0.7), (-2.3, 0.7), (-1.2, 0.7), (0.0, 0.0)),
    "in place": ((-2.1, 0.6), (-3.3, -0.4), (-3.8, -1.6), (-4.0, -2.3), (-2.6, -3.0), (4.5, -0.5)),
}
# A look that stands clear somewhere else in its reach may be the film,
# slipped. Or it is a beat: a stream that had jumped 15 s looked like the film
# a third of a second off, a bar of the same drums away, at 0.43-0.52, was
# "corrected" onto that and played there for 16 s. So it is the film only at
# this much or more of what the film has lately reached at its own place.
WATCH_MOVED_PART = 0.75
# Looks 0.1 s apart share five sixths of their sound, so a look counts for
# only this much of what it would alone, times the seconds since the last.
# Time is what is counted, not looks: five looks a second pause no sooner or
# later than ten.
WATCH_SHARE = 3.0
# Where the film itself is faint against its typical level (dB), a miss says
# less, to the waveform too: a room's hum covers it as well as a voice does.
# From nothing at the first of these to all it says at the second. By the
# spectrum, or as much as the share of such looks that lately heard it, where
# that is more: on a clean stream a film 28 dB down is heard as well as any.
# Not by the waveform, whose few misses of a film that is there are all here.
WATCH_FAINT_DB = (-28.0, -14.0)
WATCH_FAINT_LOOKS = 50     # ...of this many, once there are 10
WATCH_PLAIN_S = 2.7        # the film stays plain this long on average while a streamer talks,
WATCH_HIDDEN_S = 1.5       # ...then hidden this long (1.0 as measured; more, as pausing by
                           # mistake shows and pausing half a second late hardly does),
WATCH_STOP_S = 100.0       # ...and a stream stops about this seldom
WATCH_ODDS_LEAST, WATCH_ODDS_MOST = -5.5, 6.0   # the odds are held within these, so that
                           # an hour of film heard is not an hour's worth of proof to undo
# Sound far under what the film alone would make there says the film is gone,
# whatever the correlations say: between a streamer's words there is film, or
# there is nothing. The film's own level at each moment is known (its track),
# and how loud the stream has lately carried it (WATCH_LEVEL_*). A stretch
# this far below that is empty: of 71,000 looks at films under talk that
# ducked them by up to 24 dB none held one, and half the looks at a voice
# alone did (a third where the streamer's room hummed under it).
WATCH_EMPTY_DB = 20.0
WATCH_EMPTY_FROM = 0.06    # s of it that count for nothing: an underrun's gap of up to 90 ms
WATCH_EMPTY_WORTH = 32.0   # ...and what each second after that adds to the odds
WATCH_SILENT_WORTH = 6.4   # a look at a digitally silent stream: two pause (Balanced)
WATCH_LEVEL_LOOKS = 60     # looks that heard the film, their quieter quarter: how loud
WATCH_LEVEL_MIN = 10       # ...the stream carries it (fewer than this many: nothing is called empty)
# The waveform (Presence.wave, where film_presence gives one) decides alone
# where it can. On a stream playing the same recording of the film it hears
# the film in every look, whatever the streamer says over it, and nothing
# else reaches WATCH_WAVE_Z: 5.3 at most over stopped streams. A look that
# lines up to within WATCH_WAVE_SAME of where the film was last heard is the
# film at any height. So once it has heard the film in this stream lately
# (WATCH_WAVE_SHARE of the last WATCH_WAVE_LOOKS looks that heard the film at
# all, WATCH_WAVE_MIN of them or more), looks it misses the film in are worth
# WATCH_WAVE_MISS a second: three pause at ten looks a second, two at five
# (Balanced). Two in a row at ten a second paused by mistake under a voice
# 12-18 dB over the film, 0.7 times in five minutes, three never. A copy of
# another pitch or speed never earns that, and there the evidence above
# decides.
#   Where the film's own waveform would stand under WATCH_WAVE_OWN, or as high
# in several places - a held note, a hum, a bare loop - missing it means
# nothing, and the evidence above decides: such a look is taken as one
# without a waveform.
#   It is lost the same way: looks that hear the film clearly by its spectrum
# and not by its waveform are another copy, and count for neither side until
# they are more than one in ten. So is a film played again on anything but
# the waveform's word: that starts it afresh.
#   Within a slip of its place (DRIFT_TOLERANCE) less height will do: chance
# comes that near one time in four, and a stream that slips 40 ms under a
# voice stood at 5.3-6.4 there for half a second, and was paused.
#   Music made of samples repeats itself to the sample: a drum loop stood at
# 8-12 a third of a second from a film that had jumped 8 s, where the film
# itself stood at 20-46. So away from its place it is only the film if it
# stands at least WATCH_WAVE_PART as high as it lately has there, and if no
# place within WATCH_BEAT_REACH stands WATCH_BEAT_PART times as high: a film
# half a second behind its stream after a hiccup, or its own player's, would
# play on there for as long as such music lasts, taking each beat for the
# next. Its place is the stream's line - film time less clock time - which
# nothing done to the film moves, so a film in step is never asked twice.
WATCH_WAVE_Z = 6.5
WATCH_WAVE_NEAR_Z = 5.3
WATCH_WAVE_SAME = 0.003
WATCH_WAVE_PART = 0.5
WATCH_WAVE_OWN = 25.0
WATCH_BEAT_REACH = 3.0
WATCH_BEAT_PART = 1.25
WATCH_WAVE_LOOKS = 50
WATCH_WAVE_MIN = 20
WATCH_WAVE_SHARE = 0.9
WATCH_WAVE_MISS = 30.0
#   A copy with the film's own dialogue and its music elsewhere would earn it
# in every scene that is all talk, and be paused by the next cue. So a pause
# on the waveform's word that turns out to be no stop - the stream is back
# where it would be had it played on - takes its word away for this long, and
# twice as long each time after.
WATCH_WAVE_DOUBT = 120.0
# Paused, a return the waveform hears needs no long proof: two looks this far
# apart that agree this well (a browser catching up plays 3% fast), each
# standing clear of the film's other places: a loop of music has several
# equally good.
WATCH_WAVE_GAP = 0.15
WATCH_WAVE_AGREE = 0.02
WATCH_WAVE_CLEAR = 0.7     # its next best place is at most this much of the best
# A streamer who skips ten seconds back or on is the commonest stop that is
# none. By its waveform the film is found that far off in one look: with the
# film 1-26 s from where it was looked for, 426 of 427 looks reaching 28 s
# put it there, at 9 or more, and 226 at voices and other sound reached 6.6.
# So paused on the waveform's word, looks in turn reach this far ahead of
# where the stream stopped and this far behind (as far as one decoded block
# always holds), this often: each costs some 50 ms.
WATCH_SKIP_REACH = 27.5
WATCH_SKIP_Z = 9.0
WATCH_SKIP_EVERY = ((15.0, 0.5), (math.inf, 2.0))   # (paused under s, s between)
# Paused, the film is looked for as well where it would be had the stream
# played on: a pause that was the streamer's voice after all. The same odds
# go on being weighed there, and once "gone" is this unlikely it plays on.
WATCH_ODDS_BACK = -2.0

# How quickly it pauses (Settings): at what odds of "gone", ln(P gone / P not).
# `heard` and `missing` are what a look's correlation is called by
# (film_presence). Measured on simulated streams, ten looks a second (five give
# the same), by the spectrum alone and with the waveform's word:
#
#              false pauses in 5 minutes     a stop noticed after, median / p90 s
#              of talk over the film         (silence, a voice, other sound)
#              spectrum     waveform         spectrum              waveform
#   instant    14 .. 39     0 .. 1.8         0.3-0.5 / 0.3-1.0     0.3-0.7 / 0.5-0.8
#   fast       4 .. 21      0 .. 1.8         0.3-0.6 / 0.4-1.2     0.3-0.7 / 0.5-0.8
#   balanced   0.2 .. 2.2   0 .. 0.2         0.4-0.8 / 0.6-2.1     0.4-0.8 / 0.7-0.9
#   steady     0 .. 0.5     0                0.5-1.0 / 0.7-2.9     0.5-0.9 / 0.9-1.1
#
# (By the waveform, none but where the voice ducks the film by 18-24 dB.)
# Counting looks in a row, as it did before - 3 misses or 9 not heard -
# Balanced paused 11 to 21 times and noticed a stop after 0.6-1.1 / 1.1-1.8 s.
# What the spectrum alone pays for that is a stream that jumps to another
# scene under talk: noticed after 2.6 s on average, where it was 1.8 s.
WATCH_RULES = {
    "instant": {"heard": 0.35, "missing": 0.35, "odds": -1.0},
    "fast": {"heard": 0.35, "missing": 0.15, "odds": 0.0},
    "balanced": {"heard": 0.30, "missing": 0.15, "odds": 3.0},
    "steady": {"heard": 0.30, "missing": 0.15, "odds": 5.0},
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
# Keeping step (track_step). A sync is exact to a few ms, but the stream's sound
# does not stay where the sync found it: a browser's hiccup, an ad break or the
# streamer's own mixer slips it 20-70 ms at a time (the 2026-11-04 live test:
# -0.5 s over 1.5 h), and a sound card's clock runs 30-100 ppm off the system's
# (up to 6 ms a minute). So while the film plays, the tracker listens to the
# stream's last TRACK_LISTEN seconds every TRACK_EVERY and measures where its
# sound is (audio_matcher.measure_offset, under a ms where it answers).
#   What it keeps is the stream's line: film time less clock time, a constant
# while the stream plays on, whatever the film does. A nudge, a trim, a pause
# of the film cannot make a measurement stale; only the stream itself can, by
# slipping, stopping or jumping.
#   On 16 simulated 5-minute streams whose sound slipped 20-60 ms twice a minute,
# under a voice, the film was within 15 ms of the stream 88% of the time with
# this and 35% without; a slip was followed 1.5 s after it in the median, and
# none of the 133 moves made in 48 streams left the film further off.
TRACK_EVERY = 0.5          # ...and twice as often while a result is off, waiting for more
TRACK_LISTEN = 1.0
TRACK_REACH = 0.4          # s either side of the film's place it is looked for
TRACK_AGREE = 0.003        # results within this of the newest are on the same line
TRACK_LOCKED = 0.015       # an error up to this is a film in step (("lock", info))
# The film is moved - eased there by a rate trim, never a seek - once its error
# is over a band and the newest results have agreed for a while: the smaller the
# error, the longer (a film 10 ms off does no harm meanwhile), and longer
# again for a step over TRACK_STEP, more than a stream's own slips come to:
# that may be a passage of sound laid in elsewhere, which goes as it came.
# (Nothing under 8 ms: libvlc takes a rate up and gives it up again some tenths
# of a second late, never the same twice, so a trim is itself good to 4 ms on
# the average and 10 at worst. Resumes trimmed for 2-6 ms ended up 16 ms off.)
TRACK_BANDS = ((0.012, 1.7), (0.008, 10.0))     # (error over, s of sound that agree)
TRACK_STEP = 0.075
TRACK_STEP_APART = 0.05    # ...for a copy that sounds different, whose sound does sit elsewhere
TRACK_STEP_HEARD = 4.0
TRACK_MOVING = 3.0         # sound found on neither the old line nor the new one within this
                           # long is a browser catching up: twice the wait
TRACK_BEAT = 1.25          # ...and one that stands this much higher within TRACK_CONFIRM_REACH
                           # says the nearer place is only a repeat of the film's sound
TRACK_SAID = 0.04          # a copy's dialogue this close to a step of its music made it too
TRACK_EXACT = 0.008        # after a sync that was not exact, or a resume: down to this at once
TRACK_EXACT_FOR = 45.0     # ...if the stream is clear enough within this long
# A sync or a resume can also be plainly wrong: its recording held a skip or a
# stall of the stream (without a silent piece, 42-91% of such matches are
# trusted, and wrong at the recording's end), or a repeat of the film's sound.
# So until the film has once been heard on its line, it is looked for this far
# either side as well, and put there as soon as two results from separate
# sound agree, by a seek if it takes one.
TRACK_CONFIRM_REACH = 3.0
# A slip moves all of the stream's sound. So while any of it is still heard on
# the line the film was last sure of - exactly there, within TRACK_AGREE, and
# not as faint as a drum loop's next beat is (WATCH_WAVE_PART) - it is that
# line that counts: this copy's music sits elsewhere, cue by cue, under
# dialogue that does not. A film that had followed a cue meanwhile goes back
# at once, and from then on (stereo files too, which have no centre to tell) a
# step waits as long as for such a copy. On two generated films whose music
# sat 0.2-1.9 s elsewhere, a minute or two at a time, the film was over 0.1 s
# off its dialogue for 10-28 s of 11 minutes, and 97-179 s without this.
TRACK_HOME_REACH = 0.01    # s either side of that line it is listened to,
TRACK_HOME_KEEP = 60.0     # ...until it has not been heard for this long
# External VLC tells its position over HTTP, to 10-20 ms, and takes its rate the
# same way: only an error well clear of that is worth a move.
TRACK_EXT_BAND = 0.05
TRACK_CLOCK = 0.006        # the player's clock says where the film is once it has kept to this
TRACK_CLOCK_FOR = 0.7      # ...for this long since the film was last moved
TRACK_KEEP = 60.0          # results are kept this long,
TRACK_FRESH = 6.0          # ...and the tracker has the stream in hand this long after one:
                           # the watcher and auto mode leave errors within reach to it
TRACK_SLOPE = 20.0         # the line followed for this long says how fast it runs (for the log)
TRACK_POST = 3.0           # s between "lock" events while nothing changes

# One result: heard from t0 to t1 (perf_counter), the line, the longest
# digital silence in the recording (s) - a gap is how a browser that ran dry
# sounds, and says why the sound slipped - and how sure it is (Offset.conf).
Heard = collections.namedtuple("Heard", "t0 t1 line gap conf")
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


class NothingHeard(RuntimeError):
    """The stream is silent, or cannot be heard."""


def _silences(samples, sr):
    """[(start, end)] of the recording's stretches of digital silence of
    BREAK_SILENCE and more, in seconds into it."""
    piece = max(1, int(WATCH_FAR_PIECE * sr))
    n = len(samples) // piece
    loud = np.abs(samples[:n * piece]).reshape(n, -1).max(axis=1) >= BREAK_LEVEL
    edges = np.flatnonzero(np.diff(np.concatenate([[True], loud, [True]]).astype(np.int8)))
    need = int(round(BREAK_SILENCE / WATCH_FAR_PIECE))
    return [(i * piece / sr, len(samples) / sr if j == n else j * piece / sr)
            for i, j in edges.reshape(-1, 2) if j - i >= need]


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


def _wave(p):
    """The waveform's own answer to a look: (z, shift, next) - how high its
    best alignment stands, how far that is from the film's place, and how
    high the next one more than 0.1 s from it. None where film_presence
    gives none (no such look, a quiet film, a silent stream)."""
    return getattr(p, "wave", None)


def film_levels(path, samples, sr, at):
    """How far above the film's own level the stream's is, frame by frame
    through a look (dB, one per audio_matcher.HOP_S; the film's quietest
    within 3 frames, as the two line up only so well). None without sound."""
    block = audio_matcher.film_block(path, audio_matcher.presence_block_start(at))
    if block is None:
        return None
    x = samples.mean(axis=1) if samples.ndim > 1 else samples
    mags = audio_matcher._band_mags(audio_matcher.resample(x, sr), audio_matcher.SR)
    level = 10.0 * np.log10((mags.astype(np.float64) ** 2).sum(axis=1) + 1e-20)
    i = int(round((at - block.start) / audio_matcher.HOP_S))
    if i < 3 or i + len(level) + 3 > block.frames:
        return None
    film = np.lib.stride_tricks.sliding_window_view(
        block.level_db[i - 3:i + len(level) + 3], 7).min(axis=1)
    return level - film


def _one_place(w):
    """The waveform hears the film at one place only (WATCH_WAVE_CLEAR)."""
    return w.next <= WATCH_WAVE_CLEAR * w.z


def watch_evidence(ncc, in_place):
    """What a look's best correlation tells: (plain, gone), each an ln
    likelihood against the film being there but hidden (WATCH_EVIDENCE)."""
    row = sum(ncc >= step for step in WATCH_NCC_STEPS)
    return WATCH_EVIDENCE["in place" if in_place else "elsewhere"][row]


def watch_weigh(odds, dt, plain=0.0, gone=0.0):
    """`odds` - ln P(gone)/P(not), and of what is not, the share hidden - a
    look later: `dt` seconds on, with evidence `plain` and `gone` (ln
    likelihoods against the film being hidden). A streamer's talk comes and
    goes meanwhile, and a stream may stop."""
    out, hidden = odds
    g = 1.0 / (1.0 + math.exp(-out))
    begins, ends, stops = (1.0 - math.exp(-dt / s)
                           for s in (WATCH_PLAIN_S, WATCH_HIDDEN_S, WATCH_STOP_S))
    hidden += (1.0 - hidden) * begins - hidden * ends
    there = (1.0 - g) * (1.0 - stops)
    p, h, g = (there * (1.0 - hidden) * math.exp(plain), there * hidden,
               (1.0 - there) * math.exp(gone))
    out = math.log(g / (p + h))
    return min(WATCH_ODDS_MOST, max(WATCH_ODDS_LEAST, out)), h / (p + h)


WATCH_THERE = (WATCH_ODDS_LEAST, 0.0)      # watch_weigh's odds with the film just heard


class SyncOvertaken(Exception):
    """A sync's work is for nothing: stopped, or another film, player or party
    has the playhead."""


def playing_position_at(player, perf):
    """Where `player` was at perf_counter() time `perf`, if it is playing.

    players.clock() pairs a position with the instant it was true, so
    this is exact to the player's own clock rather than off by however
    long ago time() happened to be read.
    """
    if getattr(player, "settling", lambda: False)():
        return None          # on its way to a line: reckoned, and up to 0.05 s from the picture
    clk = player.clock()
    if clk is None:
        return None
    pos, at = clk
    return pos + (perf - at)


def _same_line(fixes):
    """(the newest of `fixes` that are on one line, that line): back from the
    last for as long as each is within TRACK_AGREE of the middle of the
    last three. Sound on the move - a browser catching up at 1.03x moves it
    15 ms a look - is on none until it settles."""
    line = float(np.median([h.line for h in fixes[-3:]]))
    n = len(fixes)
    while n and abs(fixes[n - 1].line - line) <= TRACK_AGREE:
        n -= 1
    return fixes[n:], line


def _slope(fixes):
    """How fast the stream's line has run since it last stepped, in s of film
    per s of clock (a sound card's clock against the system's: 0.0001 at most;
    a 23.976 fps stream of a 24 fps film: 0.001), or None from under
    TRACK_SLOPE of it."""
    n = len(fixes)
    while n > 1 and abs(fixes[n - 2].line - fixes[n - 1].line) <= TRACK_AGREE:
        n -= 1
    fixes = fixes[max(n - 1, 0):]
    if len(fixes) < 8 or fixes[-1].t0 - fixes[0].t0 < TRACK_SLOPE:
        return None
    t = np.array([h.t0 for h in fixes])
    return float(np.polyfit(t - t[0], np.array([h.line for h in fixes]) - fixes[0].line, 1)[0])


def _longest_gap(samples, sr):
    """The longest stretch of digital silence in the recording, in seconds,
    to 5 ms (0.0: none of 20 ms)."""
    piece = max(1, int(0.005 * sr))
    n = len(samples) // piece
    loud = np.abs(samples[:n * piece]).reshape(n, -1).max(axis=1) >= BREAK_LEVEL
    edges = np.flatnonzero(np.concatenate([[True], loud, [True]]))
    run = int(np.diff(edges).max()) - 1
    return run * piece / sr if run >= 4 else 0.0


class SyncController:
    """The sync engine's orchestration. One per app window."""

    def __init__(self, events, embedded, monitor_factory=None):
        self.q = events
        self.embedded = embedded
        self.external = None
        self.player = embedded
        self.video_path = None
        self._embedded_path = None   # the film the built-in player holds
        self.missing_film = None     # the saved film, if it could not be found this time
        self._track_known = None     # the film whose soundtrack a sync has matched
        self._tracks_failed = {}     # film -> when its other soundtracks may be tried again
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
        # Keeping step (track_step): the perf time a sync or a resume last put
        # the film where the stream was heard - its line is measured from there
        # on - and whether that still has to be made exact, and made sure of
        # (_track_again)
        self._track_from = -math.inf
        self._track_refine = self._track_confirm = False
        self._tracked = None         # (film, player, perf time, line): the tracker's last result
        self._hold_still = False     # the film's own picture is being timed: no moves
        self._watch_mode = "idle"    # the watcher's mode, as of its last step
        # until this perf time the waveform's silence says nothing about a stop:
        # the tracker has just put the film where only part of the stream's sound
        # is (a copy with its music elsewhere). Trusted at once, it paused the film
        # again, the watcher played it from the music, the tracker brought it back,
        # and the film jumped 1.9 s to and fro for half a minute
        self._wave_doubt = -math.inf
        self._dialogue = None        # (perf time, line): where a look's centre last heard the film
        self._film_muted = True      # an unmuted film can be in what the loopback hears
        # the stream is known to have stopped or jumped before this perf time:
        # sound heard earlier says nothing of where it is (_hear)
        self._unbroken = -math.inf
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
        self._track_thread = None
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
        self._track_thread = threading.Thread(target=self._track_loop, daemon=True)
        self._track_thread.start()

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
        self._film_muted = bool(mute)
        self.player.set_mute(mute)

    def _film_heard(self):
        """Whether the film's own sound may be in what the loopback records:
        it is not muted, and plays where it is recorded (macOS leaves out
        StreamSync's own sound, not external VLC's). Such a recording hears
        the film exactly where the film is, so it cannot say where it should
        be: chased, a film nudged by 60 ms walked off by 60 ms every 6 s."""
        if self.player is self.external:
            heard = getattr(self.player, "sounding", lambda: None)()    # unmuted in its own window
            return not self._film_muted if heard is None else heard
        # (the Mac's own recorder leaves StreamSync out; BlackHole or a microphone don't)
        apart = (IS_MAC and self.audio_device in ("", audio_capture.SYSTEM_AUDIO)
                 and audio_capture.tap_supported())
        return not apart and not self._film_muted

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
        args = (a, b, path, player, gen, mute, party)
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

    def _hear(self, mon, path, seconds, start, lo, hi, stale=lambda: False, **find):
        """Record `seconds` of the stream (from frame `start` on) and match
        them from lo to hi: (samples, sr, t0, start, match, score, z), of
        sound the stream carried without a break. From the last break on -
        digital silence where the matched film has sound, or the stop or
        jump the stream was last known to make (self._unbroken) - if that
        leaves AUTO_RECORD_SECONDS; if not, the recording is started afresh
        there. Raises NothingHeard for a silent stream, or none."""
        for left in range(BREAK_TRIES, -1, -1):
            try:
                samples, sr, t0, start = mon.capture_span(seconds, start=start)
                broke = self._unbroken - t0
                if broke <= 0.0:
                    feats = audio_matcher.prep_capture(samples, sr)
            except RuntimeError as e:
                raise NothingHeard(str(e)) from e
            if stale():
                return samples, sr, t0, start, 0.0, 0.0, 0.0
            if broke <= 0.0:
                hit = audio_matcher.find_match_audio(path, feats, lo, hi, **find)
                if not trusted(*hit[1:]):
                    break
                broke = next((b for a, b in reversed(_silences(samples, sr))
                              if not audio_matcher.film_silent(path, hit[0] + a, hit[0] + b)), 0.0)
                if broke <= 0.0:
                    break
            n = min(int(round(broke * sr)), len(samples))
            if len(samples) - n >= AUTO_RECORD_SECONDS * sr:
                samples, t0 = samples[n:], t0 + n / sr
                start = mon.frame_at(t0)
                hit = audio_matcher.find_match_audio(
                    path, audio_matcher.prep_capture(samples, sr), lo, hi, **find)
                break
            if left:
                start = mon.frame_at(t0 + broke)
            else:
                hit = audio_matcher.find_match_audio(
                    path, audio_matcher.prep_capture(samples, sr), lo, hi, **find)
        return (samples, sr, t0, start) + tuple(hit)

    def _other_soundtrack(self, path, samples, sr, near, tell):
        """A recording found nowhere in the film as it is heard, looked for
        in the film's other soundtracks: the match (time, score, z), and that
        soundtrack listened to from here on - or None, and the one before. A
        file can lead with a dub, or a commentary. Each is looked through
        `near` first (from, to; None for a search without a hint), which
        takes a second, then whole. Not for a film the stream was found in
        before: it is listened to right."""
        if self._track_known == path or self._now() < self._tracks_failed.get(path, -math.inf):
            return None
        count = audio_matcher.soundtracks(path)
        if count < 2:
            return None
        was = audio_matcher.soundtrack(path)
        feats = audio_matcher.prep_capture(samples, sr)
        others = [n for n in range(count)
                  if n != was and not audio_matcher.is_heard(path, n)][:TRACKS_TRIED - 1]
        found = None
        try:
            for lo, hi in ([near] if near is not None else []) + [(None, None)]:
                for n in others:
                    say = lambda msg, n=n: tell(f"Not found - trying soundtrack {n + 1} of "
                                                f"{count}. {msg}")
                    say("")
                    audio_matcher.listen_to(path, n)
                    try:
                        hit = audio_matcher.find_match_audio(path, feats, lo, hi, progress=say)
                    except matcher.MatchError:
                        continue
                    if trusted(*hit[1:]):
                        found = hit
                        diagnostics.log(f"sync: the stream plays soundtrack {n + 1} of this "
                                        f"film's {count} - listening to that one")
                        return found
            self._tracks_failed[path] = self._now() + TRACKS_AGAIN
        finally:
            if found is None:
                audio_matcher.listen_to(path, was)
        return None

    def stop_sync(self):
        """Stop the sync under way: the film stays where it is. False if there
        is none. The worker sees it at its next step - each quarter of an hour
        of film searched is one, a recording it waits for another - and
        "busy_off" follows then."""
        with self._lock:
            if not self._busy:
                return False
            self._gen += 1
        self._say("Sync stopped - the film stays where it was.")
        return True

    def _past_a_jump(self, mon, path, samples, sr, t0, match_t, a, b, stale):
        """(samples, t0, match_t) of a trusted match - or, when the recording's
        end does not carry the film at that match, of the sound from there on,
        if that is found elsewhere: the stream jumped (a player that skips makes
        no silence), and the match is of what it played before. Where nothing
        else is found, or the same place, the match stands."""
        n, end = int(JUMP_PIECE * sr), len(samples)
        while end >= n:
            at = match_t + (end - n) / sr
            piece = samples[end - n:end]
            if (audio_matcher.measure_offset(path, piece, sr, at) is not None
                    or audio_matcher.film_presence(path, piece, sr, at).state == "quiet"):
                break
            end -= n // 2
        if end == len(samples) or end < n:
            return samples, t0, match_t
        try:
            late, sr, t1, _, where, score, z = self._hear(
                mon, path, AUTO_RECORD_SECONDS, mon.frame_at(t0 + end / sr), a, b, stale)
            if stale():
                return samples, t0, match_t
        except RuntimeError:          # silence, or a gap: the stream has stopped
            return samples, t0, match_t
        moved = (where - match_t) - (t1 - t0)
        if not trusted(score, z) or abs(moved) <= DRIFT_TOLERANCE:
            return samples, t0, match_t
        diagnostics.log(f"sync: the stream jumped {moved:+.1f} s while it was listened to")
        self._unbroken = t1
        return late, t1, where

    def _audio_worker(self, a, b, path, player, gen, mute, party=None):
        # (`party`: the watch party this sync was started in, if any. A host
        # places the film for everyone with it - only a party that began
        # since takes the film away from it)
        stale = lambda: (self._closing or self._gen != gen or self.video_path != path
                         or self.player is not player
                         or (self.session_running() and self.session is not party))

        def tell(msg):
            if stale():
                raise SyncOvertaken
            self._say(msg.strip())
        near = None if a is None and b is None else (a, b)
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
                try:
                    samples, sr, t0, start, match_t, score, z = self._hear(
                        mon, path, seconds, start, a, b, stale, progress=tell)
                except matcher.MatchError as e:
                    # (a hint past this film's end leaves nothing to search there)
                    if (a is None and b is None) or isinstance(e, audio_matcher.OtherSpeed):
                        raise
                    a = b = near = None
                    samples, sr, t0, start, match_t, score, z = self._hear(
                        mon, path, seconds, start, a, b, stale, progress=tell)
                if stale():
                    return
                ok = trusted(score, z)
                self._log("sync", "audio", a, b, match_t, score, z, seconds,
                          applied=ok or first, offset=self.placement_offset())
                if ok:
                    break
            if not ok and not (a is None and b is None):
                # Not there. A "start searching near" time outlives the film
                # and the evening it was typed for, and a streamer can be
                # further off than a resync looks: before anyone is told the
                # commentary is to blame, the same recording is looked for in
                # the whole film. Only a match that passes counts - over so
                # much more film, a weak one says less than the one it has
                self._say("Not found near there - searching the whole film...")
                wide = audio_matcher.find_match_audio(
                    path, audio_matcher.prep_capture(samples, sr), progress=tell)
                if stale():
                    return
                if trusted(*wide[1:]):
                    match_t, score, z = wide
                    ok, a, b = True, None, None
                    self._log("sync", "audio", a, b, match_t, score, z, seconds,
                              applied=True, offset=self.placement_offset())
            if not ok:
                other = self._other_soundtrack(path, samples, sr, near, tell)
                if stale():
                    return
                if other is not None:
                    match_t, score, z = other
                    ok, a, b = True, None, None
                    self._log("sync", "audio", a, b, match_t, score, z, seconds,
                              applied=True, offset=self.placement_offset())
            apply = ok or first
            exact = False
            if ok:
                samples, t0, match_t = self._past_a_jump(mon, path, samples, sr, t0, match_t,
                                                         a, b, stale)
                match_t, exact = self._refine(samples, sr, match_t, "sync", path=path)
            if stale():
                return
            if apply:
                self._say("Seeking...")
                # (the offset as it is now: one read when Sync was pressed lost a
                # nudge made in the up to 36 s it listened)
                player.sync_seek(match_t, t0, self.placement_offset(),
                                 waiting=lambda: self._say(self._opening_hint()))
                if stale():
                    return
                self._lined_up = (path, player)
                self._stream_heard = (path, match_t, t0) if ok else None
                if ok:
                    self._track_known = path
                self._line_break(t0, "a sync")
                # (from the recording's end: a skip in it is no part of the match)
                self._track_again(t0 + len(samples) / sr, ok and not exact)
                self._film_muted = bool(mute)
                player.set_mute(mute)
                self.q.put(("swap", False, "a sync moved the film"))
                self._after_sync(gen, path=path, player=player)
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
        except SyncOvertaken:
            pass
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
                samples, sr, t0, start, t, score, z = self._hear(
                    mon, path, seconds, start, lo, hi, centre=centre)
            except NothingHeard:    # a miss
                return None
            if trusted(score, z):
                return t, score, z, t0
        return None

    def auto_step(self, state):
        """One check of auto mode; returns seconds until the next.

        It listens around where the film places the stream and corrects
        any drift over DRIFT_TOLERANCE (up to TRACK_REACH is the tracker's
        to put right while it hears the stream). A miss is tried again in
        10 s, counted in state["failures"]: following the stream's pauses is
        the watcher's job (watch_step), and auto mode no longer pauses the
        film. From AUTO_WIDEN misses running, it looks further each way, and
        now and then through the whole film: a streamer who skipped back a
        minute was never found again, and nothing said so. What it finds
        there moves the film once a second look finds the stream on the same
        line (state["far"]: the film time matched, and when it was heard).
        Split out of the loop so tests can drive it without threads or sleeps.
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
        if getattr(player, "settling", lambda: False)():
            return 2                      # being put somewhere: checked once it is there
        off = self.placement_offset()
        here = clk[0] - off               # where the stream should be
        far = state.pop("far", None)
        lo, hi = self._auto_window(state["failures"], here)
        if far is not None:
            there = far[0] + (clk[1] - far[1])
            lo, hi = there - 10.0, there + 15.0
        hit = self._auto_probe(path, lo, hi)
        stale = lambda: (self._stale(gen, path, player)
                         or (was_auto and not self.auto_enabled))
        if hit and not stale():
            t, score, z, t0 = hit
            # Read in this order: the film moved or paused by anyone from here
            # on - the watcher, Space - is not moved by what follows
            epoch = player.epoch()
            # the player is meant to sit at stream + offset
            off = self.placement_offset()
            pos_t0 = playing_position_at(player, t0)
            drift = None if pos_t0 is None else (t + off) - pos_t0
            if (drift is not None and state["failures"] >= AUTO_WIDEN and abs(drift) > 45.0
                    and (far is None or abs((t - far[0]) - (t0 - far[1])) > DRIFT_TOLERANCE)):
                self._log("auto", "audio", lo, hi, t, score, z, AUTO_RECORD_SECONDS,
                          drift=drift, offset=off, applied=False, far=True)
                self._say(f"Auto: the stream may be at {fmt_time(t)} - checking...")
                state["far"] = (t, t0)
                return 1
            state["failures"] = 0
            # (the tracker measures it far more finely, and is on it - or
            # heard the stream where the film is within this very recording,
            # and what was matched is a repeat of the film's sound, or a
            # second stream)
            move = (drift is not None and abs(drift) > DRIFT_TOLERANCE
                    and not (self._tracking(self._now()) and (abs(drift) <= TRACK_REACH or (
                        self._tracked[2] >= t0 + 0.5 * AUTO_RECORD_SECONDS
                        and abs(pos_t0 - off - t0 - self._tracked[3]) <= TRACK_REACH)))
                    and not (self._film_heard() and abs(t - pos_t0) <= DRIFT_TOLERANCE))
            if (drift is not None and WATCH_DISP_TOL < abs(drift) <= WATCH_DISP_MAX
                    and self._on_line(t0)):
                # Pause with the stream has the film on the stream's time,
                # heard at its own place: sound found this near and not at
                # it is displaced sound (WATCH_DISP_MAX), not drift. Moved
                # onto it, the film left the stream by that much (seen live,
                # 2026-11-22: -1.9 s at film 38:18, and a 41 s pause after)
                self._log("auto", "audio", lo, hi, t, score, z,
                          AUTO_RECORD_SECONDS, drift=drift, offset=off, applied=False,
                          displaced=True)
                self._note_displaced(drift, t0, f"near {fmt_time(t - drift)} (auto mode)")
                return self.auto_interval
            self._log("auto", "audio", lo, hi, t, score, z,
                      AUTO_RECORD_SECONDS, drift=drift, offset=off, applied=move)
            if stale():
                return 1
            if move:
                if not player.sync_seek(t, t0, off, epoch=epoch):
                    return 1         # paused or moved meanwhile: look again
                self._track_again(t0, True)         # a match is only good to 10-20 ms
                if abs(drift) > WATCH_DISP_TOL:
                    self._unbroken = t0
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
                                       "applied": move, "source": "auto"}))
            return self.auto_interval
        if hit:
            return 1     # a manual sync, load, switch or session overtook this one
        state["failures"] += 1
        self._log("auto", "audio", lo, hi, None, None, None,
                  AUTO_RETRY_SECONDS, failures=state["failures"])
        if state["failures"] == AUTO_WIDEN:
            self._say("Auto: can't hear the film in the stream near here - looking further "
                      "from here on.")
        return 10 if state["failures"] < 3 * AUTO_WIDEN else max(10, self.auto_interval)

    @staticmethod
    def _auto_window(failures, here):
        """Where a check looks for the stream (None, None: the whole film)
        after `failures` misses running."""
        wide = failures - AUTO_WIDEN + 1
        if wide <= 0:
            return here - 45, here + 50
        if wide % AUTO_WHOLE == 0:
            return None, None
        # on a grid, so that the next check of a film that plays on finds
        # the stretch already decoded
        lo = max(0.0, math.floor((here - WATCH_FAR_REACH) / 300.0) * 300.0)
        return lo, lo + 2 * WATCH_FAR_REACH + 300.0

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
            if isinstance(e, audio_matcher.OtherSpeed):
                why = str(e).rstrip(".")
            elif isinstance(e, (OSError, matcher.MatchError)):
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

    # ------------------------------------------------------- keeping step
    #
    # The tracker (see TRACK_EVERY): what keeps the film exactly where a sync
    # put it. It works while Keep in sync automatically or Pause with the
    # stream is on - both promise a film in step - or a sync still has to be
    # made sure of and exact, and only while the film plays along with the
    # stream: paused, played by hand over a paused stream, or in a watch
    # party, it is not the tracker's to move.

    @staticmethod
    def track_state():
        """A fresh tracker state for track_step."""
        return {"from": None, "heard": [], "until": 0.0, "held": None, "film": None,
                "shown": (None, 0.0), "home": None, "apart": False, "gen": None}

    def _track_again(self, t, refine):
        """The film was put on the stream's line, as heard at `t`: the tracker
        starts over from there, and first makes sure of it
        (TRACK_CONFIRM_REACH). refine: it was not exact, so the first results
        are applied down to TRACK_EXACT."""
        self._track_refine, self._track_confirm = refine, True
        self._track_from = t

    def _tracking(self, now):
        """Whether the tracker has lately measured where the stream is."""
        seen = self._tracked
        return (seen is not None and seen[0] == self.video_path and seen[1] is self.player
                and now - seen[2] <= TRACK_FRESH)

    def _track_wanted(self, path, player):
        if (self._closing or not path or self._busy or self.session_running()
                or self._lined_up != (path, player) or not player.is_playing()):
            return False
        if self._film_heard():
            return False
        if self.watch_enabled:
            return self._watch_mode == "playing"
        return self.auto_enabled or self._track_refine or self._track_confirm

    def track_step(self, state):
        """One look of the tracker; returns seconds until the next. `state`
        is track_state()'s, carried across looks. Split out of the loop so
        tests can drive it without threads or sleeps."""
        path, player, gen = self.video_path, self.player, self._gen
        if not self._track_wanted(path, player):
            state["heard"] = []       # whatever plays the film next, its line is measured afresh
            self._track_show(state, None, False)
            return TRACK_EVERY
        start = self._track_from
        if state["gen"] != gen:           # another film, or a sync by hand
            state.update(gen=gen, home=None, apart=False)
        if state["from"] != start:
            state.update({"from": start, "heard": [], "held": None,
                          "until": self._now() + TRACK_EXACT_FOR})
        try:
            samples, sr, t0, _ = self._loopback().capture_span(
                TRACK_LISTEN, timeout=TRACK_LISTEN + 1.0, allow_silence=True)
        except RuntimeError:              # nothing arriving, or a gap
            self._track_judge(state, path, player, self._now())
            return TRACK_EVERY
        if t0 < start:
            return max(0.05, start - t0)      # it holds sound from before the film was put here
        # where the film is, or is heading: the stream's sound is near there
        pos = getattr(player, "heading", lambda at: None)(t0)
        if pos is None:
            pos = playing_position_at(player, t0)
        if pos is None:
            return TRACK_EVERY
        at = pos - self.placement_offset()
        found = audio_matcher.measure_offset(path, samples, sr, at, reach=TRACK_REACH)
        if found is None and self._track_confirm:
            found = audio_matcher.measure_offset(path, samples, sr, at, reach=TRACK_CONFIRM_REACH)
        elif found is not None and self._track_repeat(state, found, path, samples, sr, at, t0):
            found = None
        home = state["home"]
        if home is not None and (found is None or abs(
                at + found.shift - t0 - home[0]) > TRACK_AGREE):
            still = audio_matcher.measure_offset(path, samples, sr, home[0] + t0,
                                                 reach=TRACK_HOME_REACH)
            other = ([found.conf] if found is not None else
                     [h.conf for h in state["heard"][-10:]] or [0.0])
            if (still is not None and abs(still.shift) <= TRACK_AGREE
                    and still.conf >= WATCH_WAVE_PART * np.median(other)):
                found = still._replace(shift=home[0] + t0 + still.shift - at)
        if (self._gen != gen or self._track_from != start
                or not self._track_wanted(path, player)):
            return TRACK_EVERY
        t1 = t0 + len(samples) / sr
        if found is not None:
            state["heard"] = [h for h in state["heard"] if t1 - h.t1 <= TRACK_KEEP]
            state["heard"].append(Heard(t0, t1, at + found.shift - t0, _longest_gap(samples, sr),
                                        found.conf))
            line = state["heard"][-1].line
            self._tracked = (path, player, t1, line)
            if home is not None and abs(line - home[0]) <= TRACK_AGREE:
                state["home"] = (line, t1)
        if home is not None and t1 - state["home"][1] > TRACK_HOME_KEEP:
            state["home"] = None          # it moved on for good
        waiting = (self._track_judge(state, path, player, t1)
                   or (found is not None and abs(state["heard"][-1].line - _same_line(
                       state["heard"])[1]) > TRACK_AGREE))      # (one off the line: a step?)
        return TRACK_EVERY / 2 if waiting else TRACK_EVERY

    def _track_repeat(self, state, found, path, samples, sr, at, t0):
        """Whether a result off the line of the last ones is a repeat of the
        film's sound - a drum loop's next beat - and not the stream: it
        stands less than WATCH_WAVE_PART as high as they did, or something
        further off stands higher. (Off by more than the tracker reaches, a
        film found itself in its own music on 57 of 58 looks.)"""
        before = state["heard"][-10:]
        if before and abs(at + found.shift - t0 - before[-1].line) <= TRACK_AGREE:
            return False
        if len(before) >= 5 and found.conf < WATCH_WAVE_PART * np.median([h.conf for h in before]):
            return True
        far = audio_matcher.measure_offset(path, samples, sr, at, reach=TRACK_CONFIRM_REACH)
        return (far is not None and far.conf > TRACK_BEAT * found.conf
                and abs(far.shift - found.shift) > TRACK_AGREE)

    def _track_judge(self, state, path, player, now):
        """What the results so far ask for: the film eased onto the stream's
        line, or nothing. True when more results could ask for it soon."""
        heard = state["heard"]
        if not heard or now - heard[-1].t1 > TRACK_FRESH:
            self._track_show(state, None, False)
            if now > state["until"]:
                if self._track_refine:
                    diagnostics.log("track: not made exact - the stream's sound was not clear "
                                    f"enough for {TRACK_EXACT_FOR:.0f} s; the film stays as "
                                    "matched")
                self._track_refine = self._track_confirm = False
            return False
        run, line = _same_line(heard)
        # Read in this order: a film paused, nudged or moved by anyone after its
        # epoch is read is not moved by what was worked out from here on
        epoch = player.epoch()
        settling = getattr(player, "settling", lambda: False)()
        clk = player.clock()
        if settling:                     # on its way: judged once it is there, but for a
            head = player.heading(now)   # line that is plainly the wrong one
            clk = None if head is None or not self._track_confirm else (head, now)
        if clk is None:
            return False
        if not settling:
            # The film's own line, as the player's clock has it, stays put too
            # between moves. The clock goes by libvlc's reports, and some come
            # 0.05-0.15 s late: a few of those in a row put a film 2 ms off 64 ms
            # behind, and it was moved. So it is believed once it has said the
            # same for a while
            film, was = clk[0] - clk[1], state["film"]
            if was is None or was[0] != epoch or abs(was[1] - film) > TRACK_CLOCK:
                was = state["film"] = (epoch, film, now)
            if now - was[2] < TRACK_CLOCK_FOR:
                return True
        error = clk[0] - clk[1] - self.placement_offset() - line
        size, span = abs(error), run[-1].t1 - run[0].t0 if run else 0.0
        ext = player is self.external
        if settling and size <= TRACK_REACH:
            return False
        self._track_show(state, error, size <= (TRACK_EXT_BAND if ext else TRACK_LOCKED))
        if self._hold_still or self._displaced(now) is not None:
            return False
        soon, apart = TRACK_BANDS[0][1], self._centre_on() or state["apart"]
        home = state["home"] is not None and abs(line - state["home"][0]) <= TRACK_AGREE
        step = size > (TRACK_STEP_APART if apart else TRACK_STEP)
        if step and home:
            need, state["apart"] = soon, True
        elif step and self._track_confirm and not apart:
            need = soon                  # a wrong place, not a slip (nor displaced sound)
        elif self._track_refine and not ext and not step:
            need = soon if span < soon or size > TRACK_EXACT else None
        elif step:
            need = TRACK_STEP_HEARD
            if apart:
                # This copy's music sits elsewhere, cue by cue: a step of its
                # mix is the stream's only if its dialogue made it too
                need *= 3
                said = self._dialogue
                if self._centre_on() and (not run or said is None or said[0] < run[0].t0
                                          or abs(said[1] - line) > TRACK_SAID):
                    return False
        else:
            need = next((n for band, n in TRACK_BANDS if size > band), None)
            if ext:
                need = TRACK_STEP_HEARD if size > TRACK_EXT_BAND else None
        if need is None:
            state["held"] = line
            if run:
                self._track_refine = self._track_confirm = False
                if state["home"] is None:
                    state["home"] = (line, run[-1].t1)
            return False
        if not home and any(h.t1 > now - TRACK_MOVING and min(abs(h.line - line), abs(h.line - state["held"]))
               > TRACK_AGREE for h in heard if state["held"] is not None):
            need *= 2                    # it came by way of other places: still on the move?
        if span < need - 1e-6:
            return need <= 2 * TRACK_STEP_HEARD
        if size > TRACK_REACH:
            return self._track_reseat(state, path, player, run, line, error, epoch)
        if not player.ease(line + clk[1] + self.placement_offset(), clk[1], epoch):
            return False
        self._track_note(state, run, line, error)
        state["held"] = line
        self._track_refine = self._track_confirm = False
        return False

    def _track_reseat(self, state, path, player, run, line, error, epoch):
        """The film was put in the wrong place: a seek to where the stream has
        been heard since. Once for each sync or resume."""
        t1 = run[-1].t1
        if not player.sync_seek(line + t1, t1, self.placement_offset(), epoch=epoch):
            return False
        state["held"], self._track_confirm = line, False
        self._track_refine = True        # (the seek itself settles to a few ms)
        self._unbroken = run[0].t0
        self._stream_heard = (path, line + t1, t1)
        self._line_break(t1, "the tracker")
        self._wave_doubt = t1 + WATCH_WAVE_DOUBT
        self._say(f"Corrected {-error:+.1f} s: the stream had moved.")
        diagnostics.log(f"track: the film was put {error:+.2f} s off the stream, heard since at "
                        f"{fmt_time(line + t1)} ({len(run)} looks agree) - moved there")
        self.q.put(("synced", {"match": line + t1, "at": t1, "trusted": True,
                               "applied": True, "source": "auto"}))
        return False

    def _track_note(self, state, run, line, error):
        """One line in the log for each move: what the stream did, and what
        might say why."""
        held, first = state["held"], run[0]
        if self._track_refine or held is None:
            what = "made exact"
        elif abs(line - held) > TRACK_AGREE:
            what = f"the stream's sound moved {(line - held) * 1000:+.0f} ms"
        else:
            what = "a small error put right"
        slope = _slope(state["heard"])
        gap = max(h.gap for h in state["heard"] if h.t1 > first.t0 - TRACK_LISTEN)
        diagnostics.log(
            f"track: {what} near {fmt_time(line + run[-1].t1)}"
            + (f", after {gap * 1000:.0f} ms of silence" if gap else "")
            + ("" if slope is None else f", running {slope * 1000:+.2f} ms/s")
            + f" - film eased {-error * 1000:+.1f} ms ({len(run)} looks over "
              f"{run[-1].t1 - first.t0:.1f} s agree)")

    def _track_show(self, state, error, locked):
        """Post how the film keeps step: on a change, and every TRACK_POST."""
        was, at = state["shown"]
        now = self._now()
        if was == locked and (error is None or now - at < TRACK_POST):
            return
        state["shown"] = (locked, now)
        self.q.put(("lock", {"error": error, "at": now, "locked": locked}))

    def _track_loop(self):
        state, failed = self.track_state(), None
        note_at = time.monotonic() + CLOCK_NOTES_EVERY
        while not self._closing:
            if time.monotonic() >= note_at:
                note_at = time.monotonic() + CLOCK_NOTES_EVERY
                note = getattr(self.player, "clock_notes", lambda: "")()
                if note:
                    diagnostics.log(note)
            try:
                wait = self.track_step(state)
                failed = None
            except Exception as e:
                wait = 5.0
                if failed != (type(e).__name__, str(e)):      # once a run
                    failed = (type(e).__name__, str(e))
                    diagnostics.log_block("track: a look failed:", "".join(
                        traceback.format_exception(type(e), e, e.__traceback__)))
            time.sleep(wait)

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
        return {"mode": "idle", "odds": WATCH_THERE, "weighed": None, "place": None,
                "since": None, "empty": None, "heard": None,
                "wave": collections.deque(maxlen=WATCH_WAVE_LOOKS),
                "heights": collections.deque(maxlen=WATCH_WAVE_LOOKS),
                "nccs": collections.deque(maxlen=WATCH_WAVE_LOOKS),
                "faint": collections.deque(maxlen=WATCH_FAINT_LOOKS),
                "by_wave": False, "film_off": False, "wave_wrong": 0, "wave_from": 0.0,
                "levels": collections.deque(maxlen=WATCH_LEVEL_LOOKS),
                "drift": [], "cand": None, "shown": None,
                "token": 0, "far_busy": False, "whole_busy": False, "far_hit": None,
                "far_n": 0, "fails": 0, "fail_sig": None, "fail_n": 0, "swap_at": None,
                "disp_next": 0.0, "disp_busy": False,
                "epoch": None, "far_tried": None, "far_last": None}

    def _watch_show(self, state, key):
        if state["shown"] != key:
            state["shown"] = key
            self.q.put(("watch", key, WATCH_LINES[key]))

    def _watch_reset(self, state, mode):
        """Into `mode`, with nothing held against the film. The token moves
        on, so a wide search still running for the last pause finds nothing."""
        state.update(mode=mode, cand=None, far_hit=None,
                     cont=None, token=state["token"] + 1, swap_at=None)
        state["drift"] = []
        self._watch_there(state)

    @staticmethod
    def _watch_there(state):
        """The film is taken to be in the stream: the weighing starts over."""
        state.update(odds=WATCH_THERE, since=None, empty=None)

    def _watch_idle(self, state, why):
        if state["mode"] != "idle":
            self._watch_reset(state, "idle")
            state["heard"] = state["place"] = None
            state["wave"].clear()        # another film, another stream: neither
            state["heights"].clear()
            state["nccs"].clear()
            state["faint"].clear()
            state["levels"].clear()      # its sound nor its loudness is known
            state.update(wave_wrong=0, wave_from=0.0)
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
        self._watch_mode = state["mode"]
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
                state["place"] = None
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
            self._watch_there(state)
            state["place"] = None
            state["drift"] = []
            heard = self._stream_heard
            if heard is not None and heard[0] == path:
                state["heard"] = heard[1:]
            if state["mode"] == "override":
                state["mode"] = "playing"
        if not player.is_playing():
            # paused by the user (or the film ended): theirs to play again
            self._watch_there(state)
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
        # (The tracker's own small trims are not corrections of this kind: the
        # film is within hundredths of a second of the line all along, and
        # every look counts.)
        settling = getattr(player, "settling", lambda: False)()
        easing = settling and getattr(player, "easing", lambda: False)()
        epoch = player.epoch()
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
        if p.state == "quiet":
            self._watch_there(state)
            self._watch_show(state, "quiet")
            return WATCH_TICK
        if state["place"] is None:
            state["place"] = at - t0     # (where a sync, or the user, has put the film)
        w = self._wave_says(state, p, at, t0)
        if w is not None and self._wave_repeat(state, w, path, samples, sr, at, t0):
            w = None
        p = self._wave_or_none(state, p, w, path, at)
        empty = self._watch_empty(state, p, w, path, samples, sr, at, t0)
        if settling and not easing and not (_silent(p) or empty or self._wave_known(state)):
            self._watch_there(state)
            return WATCH_TICK
        if (p.state != "heard" and w is None and not _silent(p) and not empty
                and state["mode"] != "override"
                and self._watch_held(state, path, player, gen, samples, sr, at, t0, rule)):
            return WATCH_TICK
        here = self._watch_weigh(state, p, w, empty, at, t0)
        if state["odds"][0] >= rule["odds"] and state["mode"] != "override":
            if self._watch_turned_down(state, path, samples, sr, at, t0, rule):
                state["levels"].clear()
                self._watch_there(state)
                return WATCH_TICK
            self._watch_pause(state, p, path, player, gen, at, t0, epoch)
            return WATCH_TICK
        if w is not None:
            # exact, and nobody else's sound: what follows goes by it
            p = p._replace(state="heard", shift=w.shift, clear=1.0 if _one_place(w) else 0.0)
        elif p.state != "heard" or (p.clear is not None and p.clear < WATCH_HEARD_CLEAR):
            if state["mode"] == "override":
                self._watch_show(state, "override")
            return WATCH_TICK
        if here:
            state["heard"] = (at + p.shift, t0)
        elif abs(self._off_place(state, at + p.shift, t0)) > WATCH_SAME_PLACE:
            return WATCH_TICK
        if settling:
            return WATCH_TICK
        with self._line_lock:
            line = self._line
            line.append(t0)              # heard at its own place (WATCH_LINE_LOOKS)
            while line and t0 - line[0] > WATCH_LINE_KEEP:
                line.popleft()
            if self._line_since is None:
                self._line_since = t0    # ...for the first time since it was put there
        if state["mode"] == "override":
            state["mode"] = "playing"
            self._watch_there(state)
            diagnostics.log("watch: the film is heard again - following the stream's pauses")
        self._watch_show(state, "heard")
        self._watch_drift(state, p, at, t0, path, player, gen, epoch)
        return WATCH_TICK

    @staticmethod
    def _off_place(state, where, t0):
        """How far a stream that carries the film time `where` at t0 is from
        where it was last heard to be: state["place"], its line. (0.0 before
        it has been heard at all.)"""
        return 0.0 if state["place"] is None else where - t0 - state["place"]

    def _wave_known(self, state):
        """Whether the waveform has lately heard this film in this stream,
        so that a look it misses the film in means something (WATCH_WAVE_*)."""
        looks = state["wave"]
        return (len(looks) >= WATCH_WAVE_MIN and sum(looks) >= WATCH_WAVE_SHARE * len(looks)
                and state["weighed"] >= max(state["wave_from"], self._wave_doubt))

    def _wave_says(self, state, p, at, t0):
        """The waveform's answer to a look where it hears the film, or None:
        at the film's place, or as high elsewhere as only the film stands
        (WATCH_WAVE_PART)."""
        w, lately = _wave(p), state["heights"]
        if w is None:
            return None
        if abs(self._off_place(state, at + w.shift, t0)) <= DRIFT_TOLERANCE:
            return w if w.z >= WATCH_WAVE_NEAR_Z else None
        if w.z < WATCH_WAVE_Z or (len(lately) >= WATCH_WAVE_MIN
                                  and w.z < WATCH_WAVE_PART * np.median(lately)):
            return None
        return w

    def _wave_or_none(self, state, p, says, path, at):
        """p, without its waveform where that misses a film whose waveform is
        nothing of its own there (WATCH_WAVE_OWN)."""
        if says is None and _wave(p) is not None and self._wave_known(state):
            own = audio_matcher.own_wave(path, at, WATCH_LOOK)
            if own is None or own.z < WATCH_WAVE_OWN or not _one_place(own):
                return p._replace(wave=None)
        return p

    def _wave_repeat(self, state, w, path, samples, sr, at, t0):
        """Whether what the waveform found off the film's place is a repeat
        of the film's sound: the film itself stands higher further off."""
        if abs(self._off_place(state, at + w.shift, t0)) <= WATCH_WAVE_SAME:
            return False
        far = _wave(audio_matcher.film_presence(path, samples, sr, at, lo=max(-WATCH_BEAT_REACH, -at),
                                                hi=WATCH_BEAT_REACH, centre=False))
        return (far is not None and far.z > WATCH_BEAT_PART * w.z
                and abs(far.shift - w.shift) > WATCH_WAVE_SAME)

    def _watch_weigh(self, state, p, says, empty, at, t0):
        """Weigh one look (watch_weigh) into state["odds"]: what its
        correlation says, or its waveform (`says`, _wave_says) where that is
        known to hear this stream, and `empty` seconds of new sound too quiet to hold the film.
        Returns whether the look shows the film where it was last heard, or
        clearly somewhere else in reach - the stream slipped, not stopped.
        Meanwhile remembers since when no look has (state["since"]: the
        first one's (film time, t0))."""
        dt = WATCH_TICK if state["weighed"] is None else t0 - state["weighed"]
        dt = min(max(dt, 0.0), 1.0)
        state["weighed"] = t0
        if _silent(p):
            state["odds"] = watch_weigh(state["odds"], dt, gone=WATCH_SILENT_WORTH)
            if state["since"] is None:
                state["since"] = (at, t0)
            return False
        w, known = _wave(p), self._wave_known(state)
        off = lambda look: abs(self._off_place(state, at + look.shift, t0))
        gone = WATCH_EMPTY_WORTH * empty
        near, lately = off(p) <= WATCH_SAME_PLACE, state["nccs"]
        clear = (p.state == "heard" and _clear(p) and p.ncc >= WATCH_RESUME_HEARD
                 and (near or len(lately) < WATCH_WAVE_MIN
                      or p.ncc >= WATCH_MOVED_PART * np.median(lately)))
        in_place = clear or near
        if says is not None or (w is not None and known and state["mode"] == "playing"
                                and off(w) <= WATCH_WAVE_SAME):
            here, plain, out = True, WATCH_ODDS_MOST - WATCH_ODDS_LEAST, 0.0
            state["wave"].append(True)
            if says is not None:
                state["place"] = at + w.shift - t0
                state["heights"].append(w.z)
        else:
            here = in_place and p.ncc >= WATCH_NCC_STEPS[2]
            share = WATCH_SHARE * min(dt, 0.3)
            plain, out = (share * v for v in watch_evidence(p.ncc, in_place))
            if in_place and p.clear is not None and p.clear < (
                    WATCH_RESUME_CLEAR if state["mode"] == "paused" else WATCH_HEARD_CLEAR):
                # as likely a voice that resembles it: nothing in the film's favour
                here, plain, out = False, min(plain, 0.0), max(out, 0.0)
            if known and w is not None and not (here and p.state == "heard"):
                plain, out = 0.0, WATCH_WAVE_MISS * min(dt, 0.2)
            if out > 0.0:
                by_wave = known and w is not None
                out *= self._watch_faint(p.level_db, () if by_wave else state["faint"])
            if clear:
                if w is not None:
                    state["wave"].append(False)
                state["place"] = at + p.shift - t0
        if here and says is None:
            lately.append(p.ncc)
        if p.level_db < WATCH_FAINT_DB[1] and state["mode"] == "playing":
            state["faint"].append(here)
        if here and state["empty"] is not None:
            plain = out = 0.0                # it heard the film before the empty stretch
        state["odds"] = watch_weigh(state["odds"], dt, plain, out + gone)
        if here:
            state["since"] = None
        elif state["since"] is None:
            state["since"] = (at, t0)
        return here

    @staticmethod
    def _watch_faint(level_db, looks):
        """How much a look that misses the film says, 0 to 1, by how loud
        the film is there (WATCH_FAINT_DB) and which of the last faint
        `looks` heard it."""
        faint, full = WATCH_FAINT_DB
        lately = sum(looks) / len(looks) if len(looks) >= 10 else 0.0
        return min(1.0, max(0.0, lately, (level_db - faint) / (full - faint)))

    def _watch_empty(self, state, p, says, path, samples, sr, at, t0):
        """Seconds of sound, new since the last look, in which the stream is
        WATCH_EMPTY_DB quieter than it carries this film (state["levels"]):
        there is no film in it. A stretch counts from WATCH_EMPTY_FROM on;
        when it began is kept in state["empty"] while it lasts to the look's
        end. Learns how loud the stream carries the film from the looks that
        hear it."""
        if p.shift is None or not isinstance(samples, np.ndarray):
            state["empty"] = None
            return 0.0
        above = film_levels(path, samples, sr, at)
        levels, hop = state["levels"], audio_matcher.HOP_S
        if above is None:
            state["empty"] = None
            return 0.0
        new, run, first = 0, 0, WATCH_EMPTY_FROM / hop
        if len(levels) >= WATCH_LEVEL_MIN:
            since = WATCH_TICK if state["weighed"] is None else t0 - state["weighed"]
            fresh = len(above) - max(1, int(round(since / hop)))
            for i, under in enumerate(above < np.percentile(levels, 25) - WATCH_EMPTY_DB):
                run = run + 1 if under else 0
                new += run > first and i >= fresh
        state["empty"] = t0 + (len(above) - run) * hop if run > first else None
        if not run and (says is not None or (p.state == "heard" and _clear(p))):
            levels.append(float(np.percentile(above, 25)))
        return new * hop

    def _watch_turned_down(self, state, path, samples, sr, at, t0, rule):
        """About to pause, is the empty stretch the look ends in empty? It
        is listened to alone: the film heard in it, at its place, says the
        stream has been turned down, not stopped."""
        if state["empty"] is None:
            return False
        skip = max(0.0, min(state["empty"] - t0, WATCH_LOOK / 2))
        p = audio_matcher.film_presence(path, samples[int(skip * sr):], sr, at + skip,
                                        heard=rule["heard"], missing=rule["missing"])
        place = (at + skip, t0 + skip)
        if self._wave_says(state, p, *place) is not None:
            return True
        return (p.state == "heard" and _clear(p) and abs(
            self._off_place(state, place[0] + p.shift, place[1])) <= WATCH_SAME_PLACE)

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
                self._watch_there(state)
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

    def _watch_drift(self, state, p, at, t0, path, player, gen, epoch=None):
        """Heard looks that agree the film is off its place move it there: the
        last WATCH_DRIFT_LOOKS (state["drift"]: when each was taken, and where
        it put the stream's line - film time less clock time, which stays put
        while the stream plays on, whatever the film does). Not while the
        tracker hears the stream: it measures the same thing far more finely
        (track_step), and two hands on the film would undo each other's moves.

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
        if self._film_heard():
            state["drift"] = []
            return
        if not _clear(p):
            return                       # might be a voice: neither for nor against
        where = at + p.shift             # the film time the stream carried at t0
        line = where - t0
        if p.centre is not None:
            self._dialogue = (t0, line)
        if self._tracking(t0 + WATCH_LOOK):
            state["drift"] = []
            return
        recent = [d for d in state["drift"] if t0 - d[0] <= WATCH_DRIFT_KEEP]
        if recent and abs(line - float(np.median([d[1] for d in recent]))) > WATCH_DRIFT_AGREE:
            recent = []                  # somewhere else: counted from here
        if recent and t0 - recent[-1][0] < WATCH_LOOK - 1e-6:
            return                       # (a look sharing the last one's sound adds nothing)
        recent = state["drift"] = (recent + [(t0, line)])[-WATCH_DRIFT_LOOKS:]
        where = float(np.median([d[1] for d in recent])) + t0
        if len(recent) < WATCH_DRIFT_LOOKS or abs(where - at) <= WATCH_DRIFT_OVER:
            return
        if self._watch_stale(path, player, gen):
            return
        if not player.sync_seek(where, t0, self.placement_offset(), epoch=epoch):
            return                       # paused, or moved, while the look was judged
        self._lined_up = (path, player)
        self._track_again(t0, True)
        state["drift"] = []
        self._say(f"Pause with the stream: corrected {where - at:+.2f} s drift.")
        diagnostics.log(f"watch: corrected {where - at:+.3f} s drift at {fmt_time(where)} "
                        f"(ncc {p.ncc:.2f}{', centre' if p.centre is not None else ''})")
        self.q.put(("synced", {"match": where, "at": t0, "trusted": True,
                               "applied": True, "source": "auto"}))

    def _watch_pause(self, state, p, path, player, gen, at, t0, epoch=None):
        if self._watch_stale(path, player, gen):
            return
        if epoch is not None and player.epoch() != epoch:
            return           # moved, or paused by hand (his to play again), meanwhile
        # The stream stopped after the last look that heard the film and by
        # the first that did not: about half a look into that one, or a
        # sixth, where it was the waveform that did not (it hears a film
        # that fills a sixth of a look) - or where the empty stretch began.
        first_at, first_t0 = state["since"] or (at, t0)
        by_wave = self._wave_known(state) and _wave(p) is not None
        stopped = first_t0 + WATCH_LOOK * (1 / 6 if by_wave else 0.5)
        far_over = first_t0 + WATCH_LOOK
        over = t0 + 0.5 * WATCH_LOOK if by_wave else max(far_over, t0 + 0.5 * WATCH_LOOK)
        if state["empty"] is not None:
            stopped = min(stopped, state["empty"])
            over = far_over = state["empty"] + WATCH_EMPTY_FROM
        pp = first_at + (stopped - first_t0)
        odds, off = state["odds"], abs(self._off_place(state, at, t0))
        player.pause()
        now = self._now()
        self._watch_reset(state, "paused")
        # where the film would be had it played on, the odds go on being
        # weighed (_watch_listen), from where the last look heard it
        heard = state["heard"]
        state.update(odds=odds, by_wave=by_wave, film_off=off > DRIFT_TOLERANCE,
                     place=pp - stopped if heard is None else heard[0] - heard[1])
        # Sound heard before `over` can still hold film from before the
        # stop: a look or a wide search over it would "find" the stream
        # where it was, and play the film while the stream stays paused (the
        # waveform does on 50 ms of it). Only what was heard after counts:
        # after the empty stretch began, or half way through this look. The
        # stop itself may lie well after the first look that missed the
        # film, if a voice was hiding it by then. A wide search listens for
        # so long that a last word of the film does not lead it back: it
        # may start from that first look's end, and is sent for then.
        # The stream's window comes forward only if the pause lasts
        # (WATCH_SWAP_HOLD): _watch_paused sends for it.
        # (far_n: as if the two searches a pause of old sent before there was
        # sound for one had gone out, so the whole film's turn comes 30 s in)
        state.update(gen=gen, pp=pp, paused_at=now, far_n=2,
                     far_next=max(now, far_over + WATCH_FAR_LISTEN + 0.05),
                     quiet_from=over, stop_t0=first_t0, skip_next=0.0, skips=0,
                     far_from=far_over,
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

    def _far_repeats(self, state, where, t0):
        """Whether a wide search's match (the stream at `where` at t0) is one
        that has already played the film wrongly (see WATCH_FAR_SAME)."""
        tried, last = state["far_tried"], state["far_last"]
        state["far_last"] = (where, t0)
        if tried is None or state["heard"] is not tried:
            return False                 # none did, or the film was heard there since
        along = lambda a: abs((where - a[0]) - (t0 - a[1])) <= WATCH_DISP_TOL
        if abs(where - tried[0]) > WATCH_FAR_SAME or along(tried):
            return False
        if last is not None and t0 - last[1] >= 1.0 and along(last):
            return False                 # moving with the clock since the last match: a stream
        diagnostics.log(f"watch: a wide search finds the film at {fmt_time(where)} again, where "
                        "it was played from and not heard - a repeat, not the stream")
        return True

    def _watch_paused(self, state, path, player, gen):
        state["epoch"] = player.epoch()      # what follows is about the film as it is now
        hit = state["far_hit"]
        if hit is not None:
            state["far_hit"] = None
            if (hit[0] == state["token"] and not self._far_repeats(state, *hit[1:])
                    and self._far_hit_still_live(hit[2])):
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
        restarted the film 6 times, the mix alone 2 - as before.
          Where the waveform answers, its look counts for more: two of them
        WATCH_WAVE_GAP apart play the film, exactly where they say, and a
        stream that skipped is looked for further off (WATCH_SKIP_REACH).
        And a pause that was no stop ends as it began, by the odds
        (WATCH_ODDS_BACK) of looks where the stream would be had it played
        on. Returns watch_step's wait once the film plays, else None."""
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

        def found(at, p):
            """Where this look puts the stream against where it looked, and
            whether the waveform says so; None if it does not say."""
            w = self._wave_says(state, p, at, t0)
            if w is not None and _one_place(w):
                return w.shift, True
            return (p.shift, False) if _resumable(p) else None

        def play(where, exact, why="the film's sound is back"):
            return self._watch_resume(state, where, t0, why, path=path, player=player,
                                      gen=gen, exact=exact)

        cont = None
        if state["heard"] is not None:
            # where it would be had it played on: was it only hidden?
            hf, ht = state["heard"]
            cont = state["cont"] = hf + (t0 - ht)
            p = look(cont, -audio_matcher.PRESENCE_SEARCH, audio_matcher.PRESENCE_SEARCH)
            if p.state != "quiet":
                says = self._wave_says(state, p, cont, t0)
                p = self._wave_or_none(state, p, says, path, cont)
                here = self._watch_weigh(state, p, says, 0.0, cont, t0)
                if (here and state["odds"][0] <= WATCH_ODDS_BACK and says is None
                        and abs(self._off_place(state, cont, t0)) <= WATCH_SAME_PLACE):
                    return play(state["place"] + t0, False, "the film was there all along")
        cand = state["cand"]
        if cand is not None and t0 - cand[1] > 1.0:
            cand = state["cand"] = None      # never confirmed: start over
        if cand is not None:
            pred = cand[0] + (t0 - cand[1])
            # a look reaching back past the film's start would answer quiet
            hit = found(pred, look(pred, max(-reach, -pred), reach))
            if hit is not None:
                off, exact = hit
                both = exact and cand[2]
                if abs(off) <= (WATCH_WAVE_AGREE if both else WATCH_RESUME_AGREE):
                    if t0 - cand[1] >= (WATCH_WAVE_GAP if both else WATCH_RESUME_GAP):
                        # two looks, apart enough to hear different sound,
                        # agreeing on where the stream is: play the film
                        return play(pred + off, exact)
                    return None              # agrees, too soon to count as a second
        # back where it stopped (the resume can be anywhere in the look), and
        # where it would be had it played on: a "pause" that was a stretch of
        # talk-over the looks could not hear through, or Twitch rejoining
        # live after an ad. Close together, one look covers both, so each
        # spot's alignment is weighed against the other's
        pp = state["pp"]
        looks = [(pp, -(WATCH_LOOK + reach), reach)]
        if cont is not None:
            if abs(cont - pp) <= 2 * reach:
                looks = [(pp, min(-(WATCH_LOOK + reach), cont - pp - reach),
                          max(reach, cont - pp + reach))]
            elif cont > pp:
                looks.append((cont, -WATCH_REJOIN_REACH, WATCH_REJOIN_REACH))
        best = None
        for at, lo, hi in looks:
            p = look(at, max(lo, -at), hi)
            hit = found(at, p)
            if hit is not None and (best is None or (hit[1], p.ncc) > best[:2]):
                best = (hit[1], p.ncc, at + hit[0])
        if best is not None:
            exact, _, where = best           # the film time the stream carried at t0
            if exact and len(looks) == 1 and cont is not None and abs(
                    where - cont) <= WATCH_WAVE_AGREE:
                # there and nowhere else, back where it stopped included:
                # one look will do
                return play(where, True, "the film was there all along")
            if (cand is None or (exact and not cand[2])
                    or abs((where - cand[0]) - (t0 - cand[1])) > WATCH_RESUME_AGREE):
                state["cand"] = (where, t0, exact)  # the first look, or one that disagrees
            elif t0 - cand[1] >= WATCH_RESUME_GAP:
                return play(where, exact)
        elif state["by_wave"] and cand is None and t0 >= state["skip_next"]:
            # nowhere near: skipped ahead, or back?
            since = t0 - state["paused_at"]
            state["skip_next"] = t0 + next(e for limit, e in WATCH_SKIP_EVERY if since < limit)
            state["skips"] += 1
            lo, hi = ((-0.5, WATCH_SKIP_REACH) if state["skips"] % 2
                      else (-WATCH_SKIP_REACH, 0.5))
            p = look(pp, max(lo, -pp), hi)
            w = self._wave_says(state, p, pp, t0)
            if w is not None and w.z >= WATCH_SKIP_Z and _one_place(w):
                state["cand"] = (pp + w.shift, t0, True)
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
                    state["far_from"], gen)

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
                      path=None, player=None, gen=None, exact=False):
        """Play the film from `where`, the film time the stream carried at
        t0 - the start of the recording it was found in, `span` long.
        exact: the waveform says so. Without its word the stream may carry
        another copy of the film now, and it has to be heard again before
        its silence means anything (WATCH_WAVE_*)."""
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
            if not player.sync_seek(where, t0, self.placement_offset(), epoch=state["epoch"]):
                return WATCH_TICK        # played by hand while this look was judged
        except VLCError as e:
            diagnostics.log(f"watch: could not play the film again: {e}")
            self._say(f"Pause with the stream: couldn't play the film again ({e}).")
            state.update(far_hit=None, cand=None)    # found afresh before another try
            return 1.0
        self._lined_up = (path, player)
        heard = state["heard"]
        if heard is None or abs((where - heard[0]) - (t0 - heard[1])) > DRIFT_TOLERANCE:
            self._unbroken = t0          # it had stopped, or jumped: sound from before is void
        self._track_again(t0, True)      # found by one short look: made exact next
        self._watch_reset(state, "playing")
        state["gen"] = gen
        state["place"] = where - t0
        state["levels"].clear()          # it may be back louder or quieter than it was
        if state["by_wave"] and not state["film_off"] and heard is not None and abs(
                where - (heard[0] + (t0 - heard[1]))) <= DRIFT_TOLERANCE:
            state["wave_wrong"] += 1
            doubt = WATCH_WAVE_DOUBT * 2 ** (state["wave_wrong"] - 1)
            state["wave_from"] = t0 + doubt
            why += f"; the waveform missed it, and is not believed alone for {doubt:.0f} s"
        if not exact:
            state["wave"].clear()
            state["heights"].clear()
        state["heard"] = (where, t0)
        state["far_tried"] = state["heard"] if span == WATCH_FAR_LISTEN else None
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

    def _after_sync(self, gen, path=None, player=None):
        """What follows a sync, on a thread: the film window's own picture
        timed against the player's clock - only the built-in player's window
        is StreamSync's to grab. (A sync its own recording could not make
        exact is made so by the tracker: _track_again.)"""
        path = self.video_path if path is None else path
        player = self.player if player is None else player
        if (self.grab is not None and self.film_picture_rect is not None
                and player is self.embedded and not self._closing):
            threading.Thread(target=self._time_film_worker, args=(gen, path),
                             daemon=True).start()

    def _time_film_worker(self, gen, path=None):
        path = self.video_path if path is None else path
        player = self.embedded
        moved_on = lambda: (self._gen != gen or self._closing or self.video_path != path
                            or self.player is not player or self.session_running())
        try:
            time.sleep(1.0)
            give_up = time.monotonic() + LEAD_SETTLE
            while self._track_refine and not self._film_heard() and time.monotonic() < give_up:
                if moved_on():             # (the tracker first: it moves the film)
                    return
                time.sleep(0.1)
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
        band, crop = picture_timing.band(rect)      # as the stream's is grabbed
        self._hold_still = True          # the tracker would move the film under the grab
        try:
            clk_before = player.clock()
            if clk_before is None:
                return {}
            times, images = self.grab(band, LEAD_SECONDS, LEAD_WIDTH)
            clk_after = player.clock()
        finally:
            self._hold_still = False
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
            # (a film whose drive was away at the start is still the film)
            "video_path": self.video_path or self.missing_film,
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
            if not isinstance(cfg, dict):
                raise ValueError("not a set of settings")
        except FileNotFoundError:
            return {}
        except OSError as e:
            diagnostics.log(f"config: could not be read ({e}); starting with the defaults")
            return {}
        except ValueError as e:
            # damaged: the next save would write over it, so it is put aside
            # for whoever wants to see what was in it
            kept = CONFIG_PATH.with_name(CONFIG_PATH.name + ".bad")
            try:
                os.replace(CONFIG_PATH, kept)
            except OSError:
                kept = CONFIG_PATH
            diagnostics.log(f"config: damaged ({e}); starting with the defaults - the old "
                            f"file is {kept.name}")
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
        """The saved film if it is there to open, else None. One that is not -
        its drive asleep or unplugged - stays the saved film (missing_film),
        until another is opened: it was forgotten at the first save, and
        still gone once the drive was back."""
        path = cfg.get("video_path")
        self.missing_film = None
        if not isinstance(path, str) or not path:
            return None
        try:
            found = Path(path).is_file()
        except (OSError, ValueError):
            return None
        if not found:
            self.missing_film = path
            diagnostics.log("the saved film was not found - is its drive connected? It stays "
                            "the saved film")
        return path if found else None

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
