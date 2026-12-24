"""System-audio capture.

Windows: WASAPI loopback via the `soundcard` package - records whatever is
playing on a speaker/headphone device, no setup needed - with each packet
dated by WASAPI's own timestamp of when it plays (PlayoutRecorder).

macOS 14.2+: "This Mac's sound" - a Core Audio process tap, run by a small
Swift helper (mac/sstap.swift, built into the app as sstap). It records
everything the Mac plays except StreamSync itself, so the film's own sound
never counts, and hands over each block with the time CoreAudio captured
it. Nothing to install or route; macOS asks once for permission to record
the computer's audio. BlackHole or a microphone can still be picked under
Settings > Listen to - on macOS a "speaker name" is then an input-device
name, recorded like a microphone. Nothing falls back to a microphone on
its own: a mic hears the room (another device playing the stream ahead,
say), late by its own processing.

Timing is the point of this module, not just the samples. Sync is
"the stream was at X when this recording started", so an error in *when*
lands one-for-one in the sync. Reading the clock and then opening the
device - what this used to do - stamps every recording with however long
the device took to open, which varies from call to call. AudioMonitor
instead keeps the device open, counts samples, and timestamps each one
from when its block was delivered. A recording is then a slice of a
continuous buffer with a known start time, and a sync can use audio that
was already captured instead of waiting for more.
"""

import collections
import json
import math
import os
import platform
import struct
import subprocess
import sys
import threading
import time

import numpy as np

CAPTURE_SR = 48000  # native rate on virtually all devices
IS_MAC = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"
SILENCE = 1e-4      # peak below this is "nothing is playing"
BLOCK_S = 0.02      # device read size
STAMP_SPAN = 2.0    # seconds of later blocks used to date a sample
GAP_TOLERANCE = 0.25  # a real stall is far longer than scheduling jitter
OPEN_TIMEOUT = 60.0   # a source may take this long to start delivering: macOS
                      # checking a new helper, or its permission prompt
                      # waiting on the user, the first time it records
BUFFER_S = 1.0        # what Windows holds for us while the PC is too busy to fetch
                      # it. soundcard asks for one device period and gets 22 ms:
                      # with every core busy that lost 28% of the sound, 8-58 ms at
                      # a time (some 30 holes in 2 s; 2026-12-23). With 1 s nothing
                      # was lost, though the reader was held up for 120 ms. Sound
                      # still comes every 10 ms, with the same stamps
LOST_MIN = 0.004      # less than this missing by a source's own frame counter, s, is
                      # rounding: whole packets are lost (8 ms the shortest seen,
                      # sstap's 11 ms)
FILLER = 2 * SILENCE  # how loud what stands in for lost sound is (AudioMonitor._take)
LOST_SAY = 60.0       # lost sound is a line in the log at most this often, s
UNPLUG_WAIT = 1.0     # a device that fails may have been unplugged: how long Windows
                      # gets to name another default output, s
FOLLOW_S = 1.0        # how often a monitor on the default output looks whether it is
                      # still the default (5 ms a look on a busy PC)

SYSTEM_AUDIO = "This Mac's sound"   # the tap, as Settings > Listen to names it
TAP_MACOS = (14, 2)                 # Core Audio process taps arrived in 14.2
HELPER = "sstap"
PERMISSION_FIX = ("System Settings > Privacy & Security > Screen & System "
                  "Audio Recording > System Audio Recording Only, and turn on "
                  "StreamSync")


def macos_version():
    """(major, minor) of the running macOS; (0, 0) off macOS."""
    try:
        return tuple(int(p) for p in platform.mac_ver()[0].split(".")[:2])
    except ValueError:
        return (0, 0)


def tap_supported():
    return IS_MAC and macos_version() >= TAP_MACOS


def helper_path():
    """The sstap helper: beside the executable in the built app, or
    mac/build/sstap in a source checkout (sh mac/build_sstap.sh)."""
    places = [os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "mac", "build", HELPER)]
    if getattr(sys, "frozen", False):
        places.insert(0, os.path.join(os.path.dirname(sys.executable), HELPER))
    return next((p for p in places if os.access(p, os.X_OK)), None)


def system_audio_problem():
    """Why this Mac's sound cannot be recorded here, or None if it can."""
    if not IS_MAC:
        return "Recording through an audio tap is macOS-only."
    if not tap_supported():
        return ("Hearing this Mac's sound needs macOS 14.2 or later. On this "
                "macOS, install BlackHole (existential.audio/blackhole), send "
                "the sound to it with a Multi-Output Device, and pick it "
                "under Settings > Listen to.")
    if helper_path() is None:
        return ("StreamSync's recorder for this Mac's sound (sstap) is "
                "missing. Running from source? Build it once with: "
                "sh mac/build_sstap.sh")
    return None


# What each speaker of a device counts for in the mono mix, in the order of
# Windows' channel mask bits, which is also the order of the channels: the
# mean of the left and right a player would mix a 5.1 film down to (the
# front pair as it is, the centre and the surrounds 3 dB down in their sides,
# the bass channel left out). A browser's stereo stream sits in the front
# pair with the rest silent, and comes out as loud as from a stereo device.
# The plain mean had it 12 dB down on a 7.1 device, where a quiet stream
# passed for silence.
FRONT, CENTRE, BASS, SURROUND = 0.5, math.sqrt(0.5), 0.0, math.sqrt(0.5) / 2
SPEAKERS = (FRONT, FRONT, CENTRE, BASS,
            SURROUND, SURROUND,       # back left, back right
            SURROUND, SURROUND,       # front left of centre, front right of centre
            0.5,                      # back centre: one surround shared by both sides
            SURROUND, SURROUND)       # side left, side right


def mono_weights(channels, mask=None):
    """What each channel of a device with more than two counts for in the
    mono mix. mask is its Windows channel mask. Without one that fits (a
    virtual cable or an audio interface on macOS numbers its channels and
    names none), the first two are the front pair and the rest surrounds: no
    channel is dropped, as the stream may be on any of them."""
    bits = [b for b in range(32) if mask >> b & 1] if mask else []
    if len(bits) == channels and bits[-1] < len(SPEAKERS):
        weights = [SPEAKERS[b] for b in bits]
    else:
        weights = [FRONT, FRONT] + [SURROUND] * (channels - 2)
    return np.array(weights, np.float32)


_com = None                   # held for the process, once made


def _soundcard():
    """The soundcard module, fit for use on any thread.

    soundcard starts COM on the thread that first imports it, and Windows
    stops it when that thread ends (a listing of the devices, a monitor
    closed for idleness). From then on every device call failed with
    0x800401f0, unless something else in the process kept COM up - as VLC
    does once it plays. So it is kept up from here."""
    global _com
    import soundcard
    if IS_WINDOWS and _com is None:
        import ctypes
        _com = ctypes.c_void_p()
        try:
            ctypes.windll.ole32.CoIncrementMTAUsage(ctypes.byref(_com))
        except (AttributeError, OSError):
            pass
    return soundcard


def list_speakers():
    """Names of capturable sources (Windows: speakers; macOS: this Mac's
    sound, then inputs - BlackHole first)."""
    sc = _soundcard()
    if IS_MAC:
        names = [m.name for m in sc.all_microphones()]
        names.sort(key=lambda n: 0 if "blackhole" in n.lower() else 1)
        if tap_supported():
            names.insert(0, SYSTEM_AUDIO)
        return names
    return [s.name for s in sc.all_speakers()]


def default_speaker_name():
    sc = _soundcard()
    if IS_MAC:
        if not tap_supported():
            for m in sc.all_microphones():
                if "blackhole" in m.name.lower():
                    return m.name
        # never a microphone by default - without a tap this explains why
        return SYSTEM_AUDIO
    return sc.default_speaker().name


def list_microphones():
    """Real input devices (the host's mic for voice fingerprinting)."""
    sc = _soundcard()
    return [m.name for m in sc.all_microphones()]


def _input_hint(name):
    if "blackhole" in name.lower():
        return (f"Captured only silence from '{name}'. BlackHole hears only "
                "what is sent to it: make a Multi-Output Device (your "
                "speakers + BlackHole) the sound output - or pick "
                f"{SYSTEM_AUDIO} under Settings > Listen to, which needs no "
                "setup.")
    return f"Captured only silence from '{name}' - is the stream audible there?"


def _open_source(kind, name):
    """(source, silence hint) for a capture source: a soundcard microphone,
    or this Mac's sound. The hint may be a callable, asked when needed.

    kind "loopback" is the stream's audio; "mic" is the host's own voice.
    """
    sc = _soundcard()
    if kind == "mic":
        for m in sc.all_microphones():
            if name and name.lower() in m.name.lower():
                return m, None
        return sc.default_microphone(), None
    if IS_MAC:
        if not name or name == SYSTEM_AUDIO:
            if not tap_supported():
                for m in sc.all_microphones():
                    if "blackhole" in m.name.lower():
                        return m, _input_hint(m.name)
            problem = system_audio_problem()
            if problem:
                raise RuntimeError(problem)
            src = SystemAudioSource()
            return src, src.hint
        for m in sc.all_microphones():
            if name.lower() in m.name.lower():
                return m, _input_hint(m.name)
        raise RuntimeError(f"'{name}' is not connected. Pick what StreamSync "
                           "listens to under Settings > Listen to.")
    spk = moved = None
    if name:
        for s in sc.all_speakers():
            if name.lower() in s.name.lower():
                spk = s
                break
    if spk is None:
        spk = sc.default_speaker()
        moved = lambda was=spk.id: sc.default_speaker().id != was
    return (LoopbackSource(sc.get_microphone(spk.name, include_loopback=True), moved=moved),
            f"Captured only silence from '{spk.name}' - is the stream "
            "audible on that device?")


class SystemAudioSource:
    """This Mac's sound, in the shape soundcard gives a microphone: a name
    and a recorder() context. Its silence hint depends on what the
    recorder has seen, so it is asked when needed, not fixed at open."""

    name = SYSTEM_AUDIO

    def __init__(self, cmd=None):
        self.cmd = cmd
        self.rec = None

    def recorder(self, samplerate=CAPTURE_SR):
        self.rec = SystemAudioRecorder(samplerate, cmd=self.cmd)
        return self.rec

    def hint(self, problem="silence"):
        if problem == "gap":
            return "The recording of this Mac's sound skipped - sync again."
        if self.rec is not None and self.rec.playing:
            return ("StreamSync hears only silence from this Mac, though "
                    "something is playing - macOS may not be letting it "
                    f"record. Allow it in {PERMISSION_FIX}, then sync again.")
        return ("Nothing is playing on this Mac - is the stream paused or "
                "muted? StreamSync follows the stream this Mac plays. (To "
                "follow one playing on another device, pick a microphone "
                "under Settings > Listen to.)")


class SystemAudioRecorder:
    """Runs the sstap helper and reads its records (see mac/sstap.swift).

    A context manager like soundcard's recorders, plus record_stamped(),
    which also says when each block was heard: CoreAudio's capture time
    plus the output device's own reported delay (device + safety offset +
    stream latency), on the time.perf_counter() clock - which is the clock
    CoreAudio's host times count on macOS. A tap hears the sound on its way
    to the speakers, a few ms (on Bluetooth headphones, a few hundred)
    before anyone does, and a sync wants the moment it is heard.

    Blocks come at the output device's rate; at another rate than the
    monitor's they are resampled onto its grid, keeping their timing. A
    new sound output ends the recording (sstap exits): its clock and delay
    are different, and the next sync starts a fresh one.

    sstap drops a block rather than hold CoreAudio up; `lost` says how many
    of the monitor's samples went missing so just before the last block.
    """

    name = SYSTEM_AUDIO

    def __init__(self, samplerate=CAPTURE_SR, cmd=None):
        self.sr = samplerate
        self.cmd = cmd or [helper_path(), "--exclude-parent"]
        self.proc = None
        self.playing = None       # anything but StreamSync playing, per sstap
        self.latency = 0.0        # seconds from capture to heard
        self.rate = float(samplerate)
        self.hello = None
        self._changed = False     # sstap said the sound output changed
        self._aborted = False     # abort() called (possibly before Popen)
        self._abort_lock = threading.Lock()
        self._next_t = None       # resampling: when the next sample falls
        self._prev = None         # (time, value) of the last input sample
        self._next = None         # (sample time, capture time) of the next block, if
        self.lost = 0             # none is dropped before it

    def __enter__(self):
        self._launch()
        return self

    def __exit__(self, *exc):
        self.abort()
        return False

    def _launch(self):
        if not self.cmd or not self.cmd[0]:
            raise RuntimeError(system_audio_problem()
                               or "StreamSync's recorder for this Mac's sound is missing.")
        with self._abort_lock:
            if self._aborted:
                raise RuntimeError("Audio capture stopped.")
            self.proc = subprocess.Popen(
                self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL)
        try:
            while True:
                kind, rec = self._read()
                if kind == "json":
                    if rec.get("type") == "hello":
                        self._take_hello(rec)
                        return
                    self._note(rec)
        except BaseException:
            self.abort()
            raise

    def _take_hello(self, h):
        self.hello = h
        tap = h.get("tap") or {}
        self.rate = float(tap.get("aggregate_rate") or tap.get("rate")
                          or self.sr)
        lat = (h.get("output") or {}).get("latency") or {}
        r = float(lat.get("rate") or self.rate)
        frames = sum(int(lat.get(k, 0)) for k in ("device", "safety", "stream"))
        self.latency = frames / r if r > 0 else 0.0

    def abort(self):
        """Stop sstap: closing its stdin is its cue; then make sure."""
        with self._abort_lock:
            self._aborted = True
            p, self.proc = self.proc, None
        if p is None:
            return
        try:
            if p.stdin is not None:
                p.stdin.close()
        except Exception:
            pass
        try:
            p.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                p.kill()
                p.wait(timeout=1.0)
            except Exception:
                pass
        except Exception:
            pass
        try:
            if p.stdout is not None:
                p.stdout.close()
        except Exception:
            pass

    # ------------------------------------------------------------ records

    def _exact(self, p, n):
        if p is None or p.stdout is None:
            raise EOFError
        buf = b""
        while len(buf) < n:
            try:
                chunk = p.stdout.read(n - len(buf))
            except (ValueError, OSError):
                raise EOFError
            if not chunk:
                raise EOFError
            buf += chunk
        return buf

    def _read(self):
        """The next record: ("json", dict) or ("audio", (source, host,
        sample time, now, flags, samples)). The end of sstap's output raises."""
        p = self.proc
        try:
            magic = self._exact(p, 4)
            if magic == b"SSJ1":
                (n,) = struct.unpack("<I", self._exact(p, 4))
                return "json", json.loads(self._exact(p, n))
            if magic == b"SSA1":
                source, host, st, now, n, flags = struct.unpack(
                    "<IdddII", self._exact(p, 36))
                return "audio", (source, host, st, now, flags,
                                 np.frombuffer(self._exact(p, 4 * n), dtype="<f4"))
        except EOFError:
            if self._changed:
                raise RuntimeError("The sound output changed - StreamSync "
                                   "listens again from the next sync.")
            code = p.poll() if p is not None else None
            raise RuntimeError("The recorder for this Mac's sound stopped"
                               + (f" (exit {code})." if code is not None else "."))
        raise RuntimeError(f"The recorder for this Mac's sound sent something "
                           f"unexpected ({magic!r}).")

    def _note(self, rec):
        kind = rec.get("type")
        if kind == "status" and "playing" in rec:
            self.playing = bool(rec["playing"])
        elif kind == "event" and rec.get("event") == "output-changed":
            self._changed = True
        elif kind == "error":
            raise RuntimeError(rec.get("message")
                               or "The recorder for this Mac's sound failed.")

    def record_stamped(self, numframes=None):
        """(mono float32 block, perf_counter time just after its last
        sample was heard). Blocks come in sstap's size, not numframes."""
        lost = 0
        while True:
            kind, rec = self._read()
            if kind == "json":
                self._note(rec)
                continue
            source, host, st, now, flags, data = rec
            if source != 0 or data.size == 0:
                continue                  # a --compare source, or nothing
            if ((flags & 1) and host > 0.0 and math.isfinite(host)
                    and (now <= 0.0 or (math.isfinite(now) and abs(host - now) < 5.0))):
                t_cap = host
            elif now > 0.0 and math.isfinite(now):
                t_cap = now
            else:
                t_cap = time.perf_counter()
            told = t_cap == host and flags & 2
            lost += self._dropped(st if told else None, host, data.size)
            t0 = t_cap + self.latency
            data = data.astype(np.float32)
            if self.rate != self.sr:
                due = self._next_t
                data, t0 = self._resample(data, t0)
                if data.size == 0:
                    continue
                if lost:              # in our samples: from where the next one was due
                    lost = int(round((t0 - due) * self.sr))
            self.lost = lost
            return data, t0 + data.size / self.sr

    def _dropped(self, st, host, n):
        """How many frames were dropped before a block of n frames: by its
        sample time, CoreAudio's own count, and only if its host time says
        that they are missing too."""
        due = self._next
        self._next = None if st is None or not math.isfinite(st) else (
            st + n, host + n / self.rate)
        if due is None or self._next is None:
            return 0
        lost = st - due[0]
        if lost < LOST_MIN * self.rate or host - due[1] < lost / self.rate / 2:
            return 0
        return int(round(lost))

    def record(self, numframes=None):
        return self.record_stamped(numframes)[0]

    def _resample(self, x, t_first):
        """x (at self.rate, first sample at t_first) onto self.sr's sample
        grid, continuing the last block's: (samples, time of the first)."""
        step = 1.0 / self.rate
        tin = t_first + np.arange(x.size) * step
        if self._prev is not None and abs(t_first - self._prev[0] - step) < step:
            tin = np.concatenate(([self._prev[0]], tin))
            x = np.concatenate(([self._prev[1]], x))
        else:
            self._next_t = t_first            # first block, or after a gap
        self._prev = (tin[-1], x[-1])
        n = int(np.floor((tin[-1] - self._next_t) * self.sr + 1e-9)) + 1
        if n <= 0:
            return np.zeros(0, np.float32), self._next_t
        tout = self._next_t + np.arange(n) / self.sr
        self._next_t = tout[-1] + 1.0 / self.sr
        return np.interp(tout, tin, x).astype(np.float32), float(tout[0])


TIMESTAMP_ERROR = 0x4          # AUDCLNT_BUFFERFLAGS_TIMESTAMP_ERROR
PLAYOUT_LEAD = (-0.05 - BUFFER_S, 1.0)   # plausible "plays at" minus "read at", s:
                               # a packet may have waited in the buffer
LEAD_MEMORY = 50               # stamped packets (~0.5 s) a fallback leans on
EARLY = 0.005                  # a stamp this much before its packet's turn, s, is wrong:
                               # under a packet (10 ms), or a clock that stands still
                               # would take the dating along, packet by packet
RETURN_PACKETS = (3, 6)        # sound back after a quiet stretch is held until this many
                               # packets are there, so that its place does not hang on
                               # one stamp - or until the second many, if none has one


def _log(message):
    try:
        import diagnostics
        diagnostics.log(message, echo=False)
    except Exception:
        pass


def _wasapi_hook(rec, note):
    """Have soundcard's WASAPI recorder keep each packet's timestamp.

    soundcard (pinned at 0.4.6) gets every packet from
    IAudioCaptureClient::GetBuffer but passes NULL where WASAPI would put
    the packet's time. This swaps that one call for one that keeps it and
    hands note(qpc, flags, position) each packet: qpc is when the packet's
    first frame plays, in 100 ns QueryPerformanceCounter units, position
    which of the device's frames it is. It reaches into
    soundcard's private parts, so anything amiss raises here, or - if the
    call itself will not bind - goes back to soundcard's own call and
    reports every packet unstamped. Either way blocks are then dated by
    arrival, as before."""
    from soundcard import mediafoundation as mf
    ffi, check = mf._ffi, mf._com.check_error
    client = rec._ppCaptureClient
    get_buffer = client[0][0].lpVtbl.GetBuffer
    original = rec._capture_buffer
    if not callable(getattr(rec, "_record_chunk", None)):
        raise AttributeError("soundcard's recorder has no _record_chunk")
    binding = (TypeError, AttributeError, getattr(ffi, "error", TypeError))
    broken = []

    def capture_buffer():
        if not broken:
            try:
                data = ffi.new("BYTE**")
                frames = ffi.new("UINT32*")
                flags = ffi.new("DWORD*")
                position = ffi.new("UINT64*")
                qpc = ffi.new("UINT64*")
                hr = get_buffer(client[0], data, frames, flags, position, qpc)
            except binding as e:      # the binding, not the device
                broken.append(e)
            else:
                check(hr)
                note(int(qpc[0]), int(flags[0]), int(position[0]))
                return data[0], frames[0], flags[0]
        note(0, TIMESTAMP_ERROR)
        return original()

    rec._capture_buffer = capture_buffer


def _wasapi_layout(rec):
    """(channel mask, frames a second) of the device a soundcard WASAPI
    recorder is on. The mask says which speaker each channel is: soundcard
    keeps the count and drops the mask, but leaves the device's own in the
    format it records in. The rate is what packets' positions count at,
    whatever rate they are recorded at (seen at 44.1 and 96 kHz)."""
    from soundcard import mediafoundation as mf
    client = rec._ptr
    fmt = mf._ffi.new("WAVEFORMATEXTENSIBLE**")
    mf._com.check_error(client[0][0].lpVtbl.GetMixFormat(client[0], fmt))
    layout = int(fmt[0][0].dwChannelMask), int(fmt[0][0].Format.nSamplesPerSec)
    mf._ole32.CoTaskMemFree(fmt[0])
    return layout


class LoopbackSource:
    """A speaker's loopback (Windows), in the shape soundcard gives a
    microphone: a name and a recorder() whose blocks are dated by when
    they play."""

    def __init__(self, mic, hook=None, log=None, moved=None):
        self.mic = mic
        self._moved = moved
        self.name = mic.name
        self._hook = hook
        self._log = log

    def recorder(self, samplerate=CAPTURE_SR):
        def plain():
            return self.mic.recorder(samplerate=samplerate)
        # only WASAPI takes a block size as room to fall behind in; to the
        # other systems it is how long to hold sound back
        rec = self.mic.recorder(samplerate=samplerate, blocksize=int(
            BUFFER_S * samplerate)) if IS_WINDOWS else plain()
        return PlayoutRecorder(rec, samplerate, name=self.name, hook=self._hook,
                               log=self._log, moved=self._moved,
                               plain=plain if IS_WINDOWS else None)


class PlayoutRecorder:
    """soundcard's WASAPI loopback recorder, plus record_stamped(): each
    block dated by when it plays, from WASAPI's own packet timestamp.

    A loopback packet reaches us before the speakers play it - about 10 ms
    before its first frame on a 10 ms device period (measured on Windows
    11, Realtek) - so stamping blocks on arrival dated the stream's sound
    about 20 ms early, and every sync put the film that far ahead of the
    sound it was matched to. macOS was already on it (CoreAudio's capture
    time plus the output's own delay). WASAPI states when each packet's
    first frame plays, on QueryPerformanceCounter's clock - the clock
    perf_counter() reads - to a hundredth of a millisecond.

    A block with no usable stamp (flagged, not plausible, or well before its
    turn) is dated by the later of its arrival plus the largest lead recent
    stamped packets showed, and the tightest recent stamp carried on by the
    samples since. Each errs late more readily than early, so the later of
    the two is safe, and AudioMonitor keeps the tightest bound - the stamped
    packets'. If no stamp can be had at all, blocks are dated by arrival,
    exactly as before, and read with soundcard's own buffer (`plain` opens
    such a recorder): what follows is then not to be had either, and
    soundcard's made-up zeros would come on top of the sound that waited.

    A recording is dated by counting samples from its start, so the count
    has to be right.

    Packets a busy PC did not fetch are gone. WASAPI counts the device's
    frames, and `lost` says how many of ours went missing just before the
    last block: by that counter, and only if the stamps show the hole too.
    A stamp alone is no evidence: one that is 20 ms late looks the same.

    A quiet device sends nothing, and soundcard makes up zeros by the time
    it has waited - but it stops counting when sound returns, up to 30 ms
    short, and a reader held up for 40 ms gets zeros although sound is
    waiting. So its zeros are handed over only up to where the next packet
    could start, and not at all with one waiting; and when sound is back,
    its stamps say how much silence was still to come before it.

    `moved`, if given, is asked by AudioMonitor whether the sound output is
    another one by now."""

    def __init__(self, rec, samplerate, name="", hook=None, log=None, layout=None,
                 moved=None, plain=None):
        self.rec = rec
        self.sr = samplerate
        self.name = name
        self._hook = hook or _wasapi_hook
        self._layout = layout or _wasapi_layout
        self._plain = plain
        self._log = log or _log
        self.moved = moved
        self.hooked = False
        self.channel_mask = None  # which speaker each channel is, if known
        self._rate = None         # what the packets' positions count at, if known
        self._packet = None
        self._leads = collections.deque(maxlen=LEAD_MEMORY)   # (start, end) - now
        self._n = 0               # frames so far, those lost included
        self._bounds = collections.deque()    # (frame, when frame 0 played by its stamp),
                                  # the tightest of the last STAMP_SPAN s first
        self._told = None         # the last packet's end by its own stamp, true or not
        self._next = None         # the position of the next packet if none is lost
        self._quiet = None        # silence handed over since the device went quiet, frames
        self._held = []           # packets back from that: (data, end or None, late end)
        self._ready = []          # blocks to hand over: (data, end, lost before it)
        self.lost = 0
        self.stamped = 0          # packets dated by their own stamp
        self.unstamped = 0        # packets dated by arrival + lead
        self._said = set()

    def __enter__(self):
        self.rec.__enter__()
        try:
            self._hook(self.rec, self._note)
            self.hooked = True
        except Exception as e:
            self._say("none", f"listening to {self.name}: WASAPI gives no "
                              f"packet times here ({e}); sound dated by arrival")
            if self._plain is not None:
                self.rec.__exit__(None, None, None)
                self.rec = self._plain()
                self.rec.__enter__()
        try:
            self.channel_mask, self._rate = self._layout(self.rec)
        except Exception:
            pass                  # mono_weights does without, and nothing counts as lost
        return self

    def __exit__(self, *exc):
        return self.rec.__exit__(*exc)

    def _note(self, qpc, flags, position=None):
        self._packet = (qpc, flags, position)

    def _say(self, key, message):
        if key not in self._said:
            self._said.add(key)
            self._log(message)

    def record(self, numframes=None):
        return self.record_stamped(numframes)[0]

    def record_stamped(self, numframes=None):
        """(block, perf_counter time just after its last sample plays).
        Blocks are WASAPI's packets, or silence for a quiet device - an
        empty one if there is nothing to hand over yet - not numframes."""
        if not self.hooked:
            return self.rec.record(numframes=numframes), time.perf_counter()
        if self._ready:
            data, end, self.lost = self._ready.pop(0)
            return data, end
        self.lost = 0
        self._packet = None
        chunk = self.rec._record_chunk()
        now = time.perf_counter()
        channels = self.rec.channelmap
        data = np.reshape(chunk, (-1, len(set(channels))))[:, channels]
        if data.shape[0] == 0:
            return data, now
        if self._packet is None:
            if self._held:                # quiet again already
                self._release()
            self._silence(data, now)
        else:
            self._sound(data, now, *self._packet)
        if not self._ready:
            return data[:0], now
        data, end, self.lost = self._ready.pop(0)
        return data, end

    # how the count of frames stands on the clock

    def _due(self):
        """When the next frame plays, by the tightest recent stamp."""
        return self._bounds[0][1] + self._n / self.sr if self._bounds else None

    def _bound(self, end):
        """A stamp: the last frame so far has played by `end`."""
        zero = end - self._n / self.sr
        while self._bounds and self._bounds[-1][1] >= zero:
            self._bounds.pop()
        self._bounds.append((self._n, zero))
        while self._bounds[0][0] < self._n - STAMP_SPAN * self.sr:
            self._bounds.popleft()

    def _sound(self, data, now, qpc, flags, position):
        n = data.shape[0]
        end = self._believed(qpc, flags, n, now)
        lost = self._counted(position, n, end)
        guess = now + max((e for _, e in self._leads), default=0.0)
        if end is None:
            self.unstamped += 1
            if self.unstamped == 100 and not self.stamped:
                self._say("bad", f"listening to {self.name}: WASAPI's packet "
                                 "times are not usable here; sound dated by "
                                 "arrival")
        else:
            self.stamped += 1
            if self.stamped == LEAD_MEMORY:
                lead = 1000 * float(np.median([e for _, e in self._leads]))
                self._say("ok", f"listening to {self.name}: sound dated by "
                                f"when WASAPI plays it ({lead:.1f} ms after "
                                "it arrives)")
        if self._quiet is not None:
            if not lost:
                self._held.append((data, end, guess))
                enough, most = RETURN_PACKETS
                if (len(self._held) >= enough and any(e for _, e, _ in self._held)
                        or len(self._held) >= most):
                    self._release()
                return
            self._release()
        self._n += lost + n
        if end is not None:
            self._bound(end)
        elif not self.stamped:
            self._bounds.clear()          # no stamps here at all: nothing to count from
        elif self._bounds and self._n - self._bounds[-1][0] <= STAMP_SPAN * self.sr:
            guess = max(guess, self._due())
        self._ready.append((data, guess if end is None else end, lost))

    def _believed(self, qpc, flags, n, now):
        """When a packet of n frames has played by its stamp, or None if the
        stamp is no good. One that starts well before the packets so far
        have ended is not - unless the packet before it said the same: then
        it is those that were stamped late."""
        end = qpc * 1e-7 + n / self.sr
        told, self._told = self._told, None
        if not (qpc > 0 and not flags & TIMESTAMP_ERROR
                and PLAYOUT_LEAD[0] <= end - now <= PLAYOUT_LEAD[1]):
            return None
        start = end - n / self.sr
        self._leads.append((start - now, end - now))
        self._told, due = end, self._due()
        if due is not None:
            due += sum(d.shape[0] for d, _, _ in self._held) / self.sr
            if start < due - EARLY and (told is None or abs(start - told) > LOST_MIN):
                return None
        return end

    def _counted(self, position, n, end):
        """How many of our frames were lost before a packet of n: by the
        device's count, if the packet's stamp is late as well."""
        if not self._rate or position is None:
            return 0
        step = self._rate / self.sr            # its frames to one of ours
        due, self._next = self._next, position + n * step
        if due is None or self._quiet is not None and not self._held:
            return 0                           # what it counts in the quiet is not known
        lost = int(round((position - due) / step))
        if lost < LOST_MIN * self.sr:
            return 0
        if end is None:                        # let the next stamp say
            self._next = due + n * step
            return 0
        start = self._due()
        if start is None or end - n / self.sr - start < lost / self.sr / 2:
            return 0
        return lost

    def _release(self):
        """Hand over the packets held since sound came back, after the rest
        of the silence before them."""
        frames = sum(d.shape[0] for d, _, _ in self._held)
        ends, guesses, left = [], [], frames
        for data, end, guess in self._held:
            left -= data.shape[0]
            guesses.append(guess + left / self.sr)
            if end is not None:
                ends.append(end + left / self.sr)
        end, due = min(ends or guesses, default=None), self._due()
        block = [d for d, _, _ in self._held]
        # With none handed over so far, the device may not have been quiet at
        # all, only its reader held up. Had it been, a packet or more is
        # missing: less than that is only the stamps' own jitter.
        least = 1 if self._quiet or not block else 0.8 * block[0].shape[0]
        self._quiet, self._held = None, []
        if not block:
            return
        if due is not None:
            rest = int(round((end - due) * self.sr)) - frames
            if least <= rest <= BUFFER_S * self.sr:
                block.insert(0, np.zeros((rest, block[0].shape[1]), block[0].dtype))
        block = np.concatenate(block)
        self._n += block.shape[0]
        if ends:
            self._bound(end)
        self._ready.append((block, end, 0))

    def _silence(self, zeros, now):
        """What to hand over of soundcard's made-up zeros."""
        if self._quiet is None:
            self._quiet = 0
        try:
            waiting = self.rec._capture_available_frames() > 0
        except Exception:
            waiting = False
        if waiting:
            return
        due, frames = self._due(), zeros.shape[0]
        if due is not None:
            # The next packet may start where this moment is, or before it, as
            # recent ones did: packets that come in bunches, or late, have
            # played by the time they are here. Silence goes up to there.
            # soundcard's count drops a fraction of a frame each time: one
            # more is allowed, or a long silence would fall behind the clock.
            ahead = max(-0.1, min((s for s, _ in self._leads), default=0.0))
            frames = min(int((now + min(ahead, 0.0) - due) * self.sr), frames + 1)
            if frames <= 0:
                return
        self._quiet += frames
        self._n += frames
        if due is None:                   # quiet since it was opened
            self._bound(now)
        self._ready.append((np.zeros((frames, zeros.shape[1]), zeros.dtype), self._due(), 0))


class AudioMonitor:
    """A capture device kept open, with every sample dated.

    Each delivered block is stamped with perf_counter() on arrival. A
    sample cannot have been captured later than the block that carried
    it arrived, so every later block gives an upper bound on when a
    sample happened; the tightest of those over the next STAMP_SPAN
    seconds is its time. That bound only ever errs late by the device's
    own (constant) buffering, which a user's nudge offset absorbs -
    unlike the old open-then-record stamp, which erred by a different
    amount every time.

    A recorder that knows better says so: record_stamped() returns each
    block with the time just after its last sample is heard (this Mac's
    sound uses CoreAudio's own capture times plus the output's delay; a
    Windows loopback, WASAPI's playout times), and the same bound then
    holds exactly.

    Sound can be lost on the way: Windows drops packets a busy PC does not
    fetch, sstap a block rather than hold CoreAudio up. A sample's time is
    counted from the start of its recording, so closing the hole up would
    date all that follows early, by as much (28 ms lost early in a
    recording put the film 27 ms out, in a match that passed for exact). A
    recorder whose source counts its frames says how many were `lost` before
    a block, and their place is kept (_take). The stamps alone would not do:
    one that is late looks like a loss, where the tightest bound forgives it.

    `source` is a callable returning (recorder_context, silence_hint);
    tests pass a fake, the app passes nothing and gets soundcard. The hint
    may be a callable, asked at the moment it is needed.
    """

    def __init__(self, kind="loopback", name=None, sr=CAPTURE_SR, keep=90.0,
                 idle_timeout=120.0, source=None, log=None):
        self.kind = kind
        self.name = name
        self.sr = sr
        self.keep = keep
        self.idle_timeout = idle_timeout
        self._source = source
        self._log = log or _log
        self._lost = [0, 0.0]                # stretches lost and their length, s, not
        self._lost_said = None               # logged yet; and when some last were
        self._blocks = collections.deque()   # (end_frame, t_arrival, samples)
        self._total = 0                      # frames delivered so far
        self._first = 0                      # oldest frame still buffered
        self._cond = threading.Condition()
        self._thread = None
        self._run_id = 0
        self._stop = False
        self._active = False
        self._error = None
        self._hint = None
        self._rec = None
        self._live_at = None     # monotonic time the first block arrived
        self._last_use = time.monotonic()

    # ------------------------------------------------------- lifecycle

    def running(self):
        with self._cond:
            return self._active and self._thread is not None and self._thread.is_alive()

    _JOIN_TIMEOUT = 2.0

    def start(self):
        with self._cond:
            if self._active and self._thread is not None and self._thread.is_alive():
                return
            old = self._thread
        if old is not None and old is not threading.current_thread() and old.is_alive():
            old.join(timeout=self._JOIN_TIMEOUT)
        with self._cond:
            if self._active and self._thread is not None and self._thread.is_alive():
                return
            self._run_id += 1
            run_id = self._run_id
            self._stop = False
            self._active = True
            self._error = None
            self._clear()
            self._last_use = time.monotonic()
            self._rec = None
            self._thread = threading.Thread(target=self._run, args=(run_id,), daemon=True)
            self._thread.start()

    def _clear(self):
        self._blocks.clear()
        self._live_at = None
        self._first = self._total   # frames keep counting, so a mark()
                                    # from before stays valid

    def stop(self):
        with self._cond:
            self._stop = True
            self._active = False
            self._run_id += 1
            rec = self._rec
            self._rec = None
            t = self._thread
            self._cond.notify_all()
        abort = getattr(rec, "abort", None)
        if abort is not None:       # a helper process: do not wait on it
            try:
                abort()
            except Exception:
                pass
        if t is not None and t is not threading.current_thread():
            t.join(timeout=self._JOIN_TIMEOUT)

    def _open(self):
        if self._source is not None:
            return self._source()
        mic, hint = _open_source(self.kind, self.name)
        return mic.recorder(samplerate=self.sr), hint

    def _run(self, run_id):
        rec_ctx = None
        try:
            while True:
                with self._cond:
                    if self._stop or self._run_id != run_id:
                        return
                rec_ctx, hint = self._open()
                with self._cond:
                    if self._stop or self._run_id != run_id:
                        return
                    self._hint = hint
                    self._rec = rec_ctx
                if not self._read_from(rec_ctx, run_id):
                    return
                # the sound comes out elsewhere now: start again from there.
                # What was heard so far is on another device's clock and delay
                with self._cond:
                    if self._stop or self._run_id != run_id:
                        return
                    self._rec = None
                    self._clear()
        except Exception as e:  # device vanished, permission denied, ...
            with self._cond:
                if self._run_id == run_id and not self._stop:
                    self._error = e
                    self._cond.notify_all()
        finally:
            with self._cond:
                if self._run_id == run_id:
                    if self._rec is rec_ctx:
                        self._rec = None
                    self._active = False
                    self._cond.notify_all()

    def _read_from(self, rec_ctx, run_id):
        """Take blocks from an opened source until this run ends (False), or
        its device is no longer the default output (True)."""
        block = max(1, int(round(BLOCK_S * self.sr)))
        name = getattr(rec_ctx, "name", "") or self.name or "the stream"
        weights = None
        looked = time.monotonic()
        rec = rec_ctx.__enter__()
        try:
            stamped = getattr(rec, "record_stamped", None)
            moved = getattr(rec, "moved", None)
            while True:
                with self._cond:
                    if self._stop or self._run_id != run_id:
                        return False
                    if time.monotonic() - self._last_use > self.idle_timeout:
                        self._active = False
                        self._cond.notify_all()
                        return False
                if moved is not None and time.monotonic() - looked >= FOLLOW_S:
                    looked = time.monotonic()
                    if self._has_moved(moved, run_id):
                        self._log(f"listening to {name}: no longer the default sound "
                                  "output - going over to the new one")
                        return True
                try:
                    if stamped is not None:
                        data, t = stamped(block)
                    else:
                        data = rec.record(numframes=block)
                        t = time.perf_counter()
                except Exception as e:
                    # unplugged, most likely: the sound goes on elsewhere
                    if moved is None or not self._has_moved(moved, run_id, UNPLUG_WAIT):
                        raise
                    self._log(f"listening to {name}: gone ({e}) - going over to the new "
                              "default sound output")
                    return True
                data = np.asarray(data, dtype=np.float32)
                if data.ndim > 1:
                    if data.shape[1] > 2 and self.kind != "mic":
                        if weights is None:
                            weights = mono_weights(data.shape[1],
                                                   getattr(rec, "channel_mask", None))
                        data = data @ weights
                    else:
                        data = data.mean(axis=1)
                if data.size == 0:
                    continue
                with self._cond:
                    if self._stop or self._run_id != run_id:
                        return False
                    if self._live_at is None:
                        self._live_at = time.monotonic()
                    self._take(data, t, getattr(rec, "lost", 0))
                    self._cond.notify_all()
                self._say_lost(name)
        finally:
            self._say_lost(name, last=True)
            try:
                rec_ctx.__exit__(None, None, None)
            except Exception:
                pass                    # an unplugged device cannot be stopped either

    def _has_moved(self, moved, run_id, wait=0.0):
        """Whether the default sound output is another one by now, or gets
        to be within `wait` s. No, if that cannot be told."""
        give_up = time.monotonic() + wait
        while True:
            try:
                if moved():
                    return True
            except Exception:
                pass
            if time.monotonic() >= give_up or self._stop or self._run_id != run_id:
                return False
            time.sleep(0.1)

    def _take(self, data, t, lost=0):
        """Add a block whose last sample was heard at `t`, and before it what
        stands in for the `lost` samples the source knows to be missing
        there. A hole over GAP_TOLERANCE stays one, and a recording across it
        is refused."""
        if 0 < lost <= GAP_TOLERANCE * self.sr and self._total > self._first:
            self._fill(lost, data, t - data.size / self.sr)
            self._lost[0] += 1
            self._lost[1] += lost / self.sr
        self._append(data, t)
        limit = self._total - int(self.keep * self.sr)
        while self._blocks and self._blocks[0][0] - self._blocks[0][2].size < limit:
            self._first = self._blocks.popleft()[0]

    def _append(self, data, t):
        self._total += data.size
        self._blocks.append((self._total, t, data))

    def _fill(self, frames, data, t):
        """`frames` of filler up to `t`, before the block `data`.

        Digital silence there would read as the stream having stopped, which
        is what the watcher pauses the film for. So a hole with sound on
        both sides is filled with FILLER, up and down by turns: a tone at
        half the sample rate, over every band the matcher uses and past
        hearing, at -74 dB. A hole in or beside silence is silence."""
        filler = np.zeros(frames, np.float32)
        if all(float(np.abs(x).max(initial=0.0)) >= SILENCE
               for x in (self._blocks[-1][2], data)):
            filler[::2], filler[1::2] = FILLER, -FILLER
        self._append(filler, t)

    def _say_lost(self, name, last=False):
        """Lost sound in the log: at once, then a line a minute at most."""
        count, length = self._lost
        now = time.monotonic()
        if not count or not (last or self._lost_said is None
                             or now - self._lost_said >= LOST_SAY):
            return
        self._lost, self._lost_said = [0, 0.0], now
        self._log(f"listening to {name}: sound lost {count} time{'s' * (count > 1)}, "
                  f"{1000 * length:.0f} ms in all, the computer being too busy to fetch "
                  "it - its place is kept")

    def _hint_text(self, default, problem):
        hint = self._hint
        if callable(hint):
            try:
                hint = hint(problem)
            except Exception:
                hint = None
        return hint or default

    # ------------------------------------------------------- reading

    def mark(self):
        """Frame index of the next sample to arrive - a start point for
        capture() that guarantees audio recorded after this moment.

        That is not always the next to be handed over. After the PC has held
        the reader up, up to BUFFER_S of sound from before this moment is
        still on its way, and a sync after a stop must not take it for the
        stream playing on. So the mark goes where the stamps put this moment,
        and a capture from it waits for it.

        It counts as a use. A caller that marks and then works a while
        before capturing - a picture timing grabs the screen for 20 s
        first - found the device closed for idleness meanwhile, and the
        audio since its mark gone with it."""
        if not self.running():
            self.start()
        with self._cond:
            self._last_use = time.monotonic()
            t = self._stamp(max(self._first, self._total - self.sr))
            if t is None:
                return self._total
            here = max(self._first, self._total - self.sr) + int(
                math.ceil((time.perf_counter() - t) * self.sr))
            return min(max(self._total, here), self._total + int(BUFFER_S * self.sr))

    def stamp(self, frame):
        """perf_counter() time at which `frame` was captured."""
        with self._cond:
            return self._stamp(frame)

    def frame_at(self, perf):
        """The frame captured at perf_counter() time `perf` - the inverse
        of stamp(), and valid for times not yet recorded (a caller can ask
        for audio from a moment in the near future and wait for it)."""
        with self._cond:
            ref = max(self._first, self._total - self.sr)
            t = self._stamp(ref)
            if t is None:
                raise RuntimeError("No audio has arrived yet.")
            return ref + int(round((perf - t) * self.sr))

    def last_stamp(self):
        """When the newest sample was captured, or None - where a stalled
        loopback stopped."""
        with self._cond:
            return self._stamp(self._total - 1) if self._total > self._first else None

    def wait_for(self, frame, timeout):
        """Block until `frame` has been recorded; False on timeout/error."""
        deadline = time.monotonic() + timeout
        with self._cond:
            self._last_use = time.monotonic()
            while self._total <= frame:
                if (self._error is not None or self._stop or not self._active
                        or time.monotonic() > deadline):
                    return False
                self._cond.wait(0.25)
                self._last_use = time.monotonic()   # waiting is using it, as in capture_span
            return True

    def _stamp(self, frame):
        best = None
        horizon = frame + int(STAMP_SPAN * self.sr)
        for end, t, _ in self._blocks:
            if end <= frame:
                continue
            if end > horizon and best is not None:
                break
            bound = t - (end - frame) / self.sr
            if best is None or bound < best:
                best = bound
        return best

    def capture(self, seconds, start=None, timeout=None, allow_silence=False):
        """`seconds` of audio as (mono float32, sr, perf_counter at start);
        see capture_span()."""
        return self.capture_span(seconds, start, timeout, allow_silence)[:3]

    def capture_span(self, seconds, start=None, timeout=None,
                     allow_silence=False):
        """(mono float32, sr, perf_counter at start, start frame).

        start=None takes the most recent audio already buffered (waiting
        only if there is not enough yet); start=a mark() takes audio from
        that point on, waiting for it to arrive. Silence raises unless
        allowed: on a loopback it means the stream is not playing, while
        on a microphone it is just a pause between sentences. The start
        frame lets a caller extend the same recording later.

        The default timeout, seconds + 5, counts from when the source is
        delivering: a source still starting gets up to OPEN_TIMEOUT first,
        so a first sync is not lost to macOS checking the helper or to the
        user reading a permission prompt. An explicit timeout is the whole
        wait.
        """
        need = int(round(seconds * self.sr))
        if not self.running():
            self.start()
        strict = timeout is not None
        timeout = seconds + 5.0 if timeout is None else timeout
        called = time.monotonic()
        restarted = False
        while True:
            need_restart = False
            with self._cond:
                self._last_use = time.monotonic()
                while True:
                    if self._error is not None:
                        raise RuntimeError(f"Audio capture failed: {self._error}")
                    if start is None:
                        lo = max(self._first, self._total - need)
                    else:
                        lo = max(start, self._first)
                    if self._total - lo >= need:
                        break
                    if self._stop:
                        raise RuntimeError("Audio capture stopped.")
                    if not self._active:
                        if not restarted:
                            need_restart = True
                            break
                        raise RuntimeError("Audio capture stopped.")
                    if strict or (self._live_at is not None and self._live_at <= called):
                        deadline = called + timeout
                    elif self._live_at is not None:     # it started during this wait
                        deadline = self._live_at + timeout
                    else:                               # still starting
                        deadline = called + max(timeout, OPEN_TIMEOUT)
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise RuntimeError(
                            "No audio arrived from the capture device in time.")
                    self._cond.wait(min(left, 0.25))
                    # Waiting for audio is using the device: without this a
                    # capture that waits longer than idle_timeout had the
                    # device closed under it for idleness, and after the one
                    # restart it is allowed, failed as stopped.
                    self._last_use = time.monotonic()
                if not need_restart:
                    data = self._slice(lo, lo + need)
                    t0 = self._stamp(lo)
                    t1 = self._stamp(lo + need - 1)
                    break
            restarted = True
            self.start()
        if t0 is None:
            raise RuntimeError("Audio capture could not be timed.")
        # Delivery stalls (WASAPI loopback sends nothing while nothing
        # plays) break the sample-count clock: the slice is not
        # continuous audio, so it cannot be matched as such.
        if t1 is not None and (t1 - t0) - (need - 1) / self.sr > GAP_TOLERANCE:
            raise RuntimeError(self._hint_text("The recording had a gap.", "gap"))
        if not allow_silence and float(np.abs(data).max(initial=0.0)) < SILENCE:
            raise RuntimeError(self._hint_text("Captured only silence.", "silence"))
        return data, self.sr, t0, lo

    def _slice(self, lo, hi):
        out = []
        for end, _, d in self._blocks:
            b0 = end - d.size
            if end <= lo or b0 >= hi:
                continue
            out.append(d[max(lo - b0, 0):min(hi - b0, d.size)])
        return np.concatenate(out) if out else np.zeros(0, np.float32)


# One-shot helpers, for callers that want a single recording. They go
# through a monitor too, so their timestamps are sample-accurate.

def record_loopback(seconds, speaker_name=None, sr=CAPTURE_SR):
    """Record `seconds` of the stream's audio.

    Returns (mono float32 samples, sample_rate, perf_counter_at_start).
    """
    mon = AudioMonitor("loopback", speaker_name, sr=sr, keep=seconds + 5)
    try:
        return mon.capture(seconds, start=mon.mark())
    finally:
        mon.stop()


def record_mic(seconds, mic_name=None, sr=CAPTURE_SR):
    """Record from a microphone. Returns (mono float32, sr, perf_t0).

    Unlike record_loopback, silence is fine here - a streamer pausing
    between sentences is normal, not an error.
    """
    mon = AudioMonitor("mic", mic_name, sr=sr, keep=seconds + 5)
    try:
        return mon.capture(seconds, start=mon.mark(), allow_silence=True)
    finally:
        mon.stop()
