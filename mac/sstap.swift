// sstap - StreamSync's recorder for "this Mac's sound" (macOS 14.2+).
//
// Records everything the Mac plays, except the processes it is told to
// leave out (StreamSync itself, so the film's own sound never counts),
// through a Core Audio process tap, and writes it to stdout (or --out) as
// a stream of records for audio_capture.py:
//
//   "SSJ1" u32 length, JSON          - hello / status / event / error
//   "SSA1" u32 source, f64 host_time, f64 sample_time, f64 now_time,
//          u32 frames, u32 flags, f32 x frames   - mono audio
//
// host_time is when CoreAudio says the block's first sample was captured,
// in seconds of mach_absolute_time - the clock Python's time.perf_counter()
// reads on macOS - so the app gets capture times, not arrival times.
// now_time is when CoreAudio handed the block over (for diagnostics).
//
// --compare NAME also records an input device whose name contains NAME
// (BlackHole, a microphone) as another source, on the same clock: that is
// how the tap's timing is checked against the alternatives.

import CoreAudio
import Foundation
import os.lock

signal(SIGPIPE, SIG_IGN)

// MARK: - options

var excludePIDs: [pid_t] = []
var compareNames: [String] = []
var outPath = "-"
var seconds: Double? = nil

do {
    var args = Array(CommandLine.arguments.dropFirst())
    func value() -> String {
        guard !args.isEmpty else {
            FileHandle.standardError.write("missing value\n".data(using: .utf8)!)
            exit(64)
        }
        return args.removeFirst()
    }
    while !args.isEmpty {
        switch args.removeFirst() {
        case "--exclude-pid": excludePIDs.append(pid_t(value()) ?? 0)
        case "--exclude-parent": excludePIDs.append(getppid())
        case "--compare": compareNames.append(value())
        case "--out": outPath = value()
        case "--seconds": seconds = Double(value())
        case let other:
            FileHandle.standardError.write("unknown option \(other)\n".data(using: .utf8)!)
            exit(64)
        }
    }
}

// MARK: - output (decoupled from the real-time CoreAudio IOProc)

let outFile: UnsafeMutablePointer<FILE> = {
    if outPath == "-" { return stdout }
    guard let f = fopen(outPath, "wb") else { exit(73) }
    return f
}()
setvbuf(outFile, nil, _IOFBF, 1 << 16)

private let maxAudioFrames = 16384
private let audioRingCapacity = 96     // ~1 s at 512 frames / 48 kHz, preallocated

final class AudioSlot {
    var source: UInt32 = 0
    var hostTime: Double = 0
    var sampleTime: Double = 0
    var nowTime: Double = 0
    var flags: UInt32 = 0
    var count: Int = 0
    let samples: UnsafeMutablePointer<Float>

    init() {
        samples = UnsafeMutablePointer<Float>.allocate(capacity: maxAudioFrames)
    }

    deinit {
        samples.deallocate()
    }
}

/// Owns all writes to `outFile` on a dedicated thread so the CoreAudio IOProc
/// never blocks on stdio pipes or shares a lock held across blocking syscalls.
final class OutputWriter {
    private let file: UnsafeMutablePointer<FILE>
    private let closeFileOnExit: Bool
    private let slots: [AudioSlot]
    // Heap-allocated so os_unfair_lock keeps a stable address in Swift.
    private let lock: UnsafeMutablePointer<os_unfair_lock>
    private var jsonQueue: [Data] = []
    private var audioRead = 0
    private var audioWrite = 0
    private var audioCount = 0
    private var closed = false
    private var closing = false
    private var notified = false
    private var done = false
    private let wakeSem = DispatchSemaphore(value: 0)
    private let doneSem = DispatchSemaphore(value: 0)

    init(file: UnsafeMutablePointer<FILE>, closeOnExit: Bool) {
        self.file = file
        self.closeFileOnExit = closeOnExit
        self.slots = (0..<audioRingCapacity).map { _ in AudioSlot() }
        let lp = UnsafeMutablePointer<os_unfair_lock>.allocate(capacity: 1)
        lp.initialize(to: os_unfair_lock())
        self.lock = lp
        Thread.detachNewThread { [weak self] in
            self?.writerLoop()
        }
    }

    deinit {
        lock.deinitialize(count: 1)
        lock.deallocate()
    }

    func enqueueJSON(_ data: Data) {
        os_unfair_lock_lock(lock)
        if closed {
            os_unfair_lock_unlock(lock)
            return
        }
        jsonQueue.append(data)
        let wake = !notified
        notified = true
        os_unfair_lock_unlock(lock)
        if wake { wakeSem.signal() }
    }

    /// Non-blocking enqueue for the CoreAudio IOProc (single serial ioQueue).
    /// Drops the block on ring overrun or brief lock contention rather than
    /// blocking real-time audio delivery.
    func enqueueAudio(source: UInt32, hostTime: Double, sampleTime: Double,
                      nowTime: Double, flags: UInt32,
                      samples: UnsafeBufferPointer<Float>) {
        guard let base = samples.baseAddress else { return }
        let n = min(samples.count, maxAudioFrames)
        guard n > 0 else { return }

        guard tryLockBrief() else { return }
        if closed || audioCount >= audioRingCapacity {
            os_unfair_lock_unlock(lock)
            return
        }
        let idx = audioWrite
        os_unfair_lock_unlock(lock)

        let slot = slots[idx]
        slot.source = source
        slot.hostTime = hostTime
        slot.sampleTime = sampleTime
        slot.nowTime = nowTime
        slot.flags = flags
        slot.count = n
        slot.samples.update(from: base, count: n)

        guard tryLockBrief() else { return }
        if closed {
            os_unfair_lock_unlock(lock)
            return
        }
        audioWrite = (audioWrite + 1) % audioRingCapacity
        audioCount += 1
        let wake = !notified
        notified = true
        os_unfair_lock_unlock(lock)
        if wake { wakeSem.signal() }
    }

    private func tryLockBrief() -> Bool {
        for _ in 0..<4 {
            if os_unfair_lock_trylock(lock) { return true }
        }
        return false
    }

    /// Signal the writer thread to finish and wait up to `timeout` seconds.
    /// Returns true if the writer thread exited cleanly, false on timeout.
    @discardableResult
    func finish(timeout: Double, dropAudio: Bool) -> Bool {
        os_unfair_lock_lock(lock)
        if done {
            os_unfair_lock_unlock(lock)
            return true
        }
        closed = true
        closing = true
        if dropAudio {
            audioCount = 0
            audioRead = 0
            audioWrite = 0
        }
        let wake = !notified
        notified = true
        os_unfair_lock_unlock(lock)
        if wake { wakeSem.signal() }
        return doneSem.wait(timeout: .now() + timeout) == .success
    }

    private func writeAll(_ ptr: UnsafeRawPointer?, _ size: Int, _ count: Int) -> Bool {
        guard count > 0 else { return true }
        guard let p = ptr else { return false }
        return fwrite(p, size, count, file) == count
    }

    private func writeJSON(_ data: Data) -> Bool {
        var hdr: [UInt8] = [0x53, 0x53, 0x4A, 0x31, 0, 0, 0, 0]   // "SSJ1" + u32 len
        let len = UInt32(data.count).littleEndian
        hdr.withUnsafeMutableBytes {
            $0.storeBytes(of: len, toByteOffset: 4, as: UInt32.self)
        }
        let hdrOK = hdr.withUnsafeBytes { writeAll($0.baseAddress, 1, 8) }
        guard hdrOK else { return false }
        let bodyOK = data.withUnsafeBytes { writeAll($0.baseAddress, 1, data.count) }
        guard bodyOK else { return false }
        return fflush(file) == 0
    }

    private func writeAudio(_ slot: AudioSlot, header: inout [UInt8]) -> Bool {
        header.withUnsafeMutableBytes { buf in
            buf.storeBytes(of: slot.source.littleEndian, toByteOffset: 4, as: UInt32.self)
            buf.storeBytes(of: slot.hostTime.bitPattern.littleEndian, toByteOffset: 8, as: UInt64.self)
            buf.storeBytes(of: slot.sampleTime.bitPattern.littleEndian, toByteOffset: 16, as: UInt64.self)
            buf.storeBytes(of: slot.nowTime.bitPattern.littleEndian, toByteOffset: 24, as: UInt64.self)
            buf.storeBytes(of: UInt32(slot.count).littleEndian, toByteOffset: 32, as: UInt32.self)
            buf.storeBytes(of: slot.flags.littleEndian, toByteOffset: 36, as: UInt32.self)
        }
        let hdrOK = header.withUnsafeBytes { writeAll($0.baseAddress, 1, 40) }
        guard hdrOK else { return false }
        guard writeAll(slot.samples, 4, slot.count) else { return false }
        return fflush(file) == 0
    }

    private func writerLoop() {
        var audioHeader = [UInt8](repeating: 0, count: 40)
        audioHeader[0] = 0x53; audioHeader[1] = 0x53   // "SS"
        audioHeader[2] = 0x41; audioHeader[3] = 0x31   // "A1"
        var writeFailed = false

        while true {
            os_unfair_lock_lock(lock)
            if !jsonQueue.isEmpty {
                let data = jsonQueue.removeFirst()
                os_unfair_lock_unlock(lock)
                if !writeJSON(data) {
                    writeFailed = true
                    break
                }
                continue
            }
            if audioCount > 0 {
                let idx = audioRead
                os_unfair_lock_unlock(lock)
                if !writeAudio(slots[idx], header: &audioHeader) {
                    writeFailed = true
                    break
                }
                os_unfair_lock_lock(lock)
                if audioCount > 0 {
                    audioRead = (audioRead + 1) % audioRingCapacity
                    audioCount -= 1
                }
                os_unfair_lock_unlock(lock)
                continue
            }
            if closing {
                os_unfair_lock_unlock(lock)
                _ = fflush(file)
                break
            }
            notified = false
            os_unfair_lock_unlock(lock)
            wakeSem.wait()
        }

        os_unfair_lock_lock(lock)
        closed = true
        done = true
        os_unfair_lock_unlock(lock)
        if closeFileOnExit {
            fclose(file)
        }
        doneSem.signal()
        if writeFailed {
            DispatchQueue.main.async { shutdown(code: 1, dropAudio: true) }
        }
    }
}

let writer = OutputWriter(file: outFile, closeOnExit: outPath != "-")

func emit(_ obj: [String: Any]) {
    guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]) else { return }
    writer.enqueueJSON(data)
}

func emitAudio(source: UInt32, hostTime: Double, sampleTime: Double, nowTime: Double,
               flags: UInt32, samples: UnsafeBufferPointer<Float>) {
    writer.enqueueAudio(source: source, hostTime: hostTime, sampleTime: sampleTime,
                        nowTime: nowTime, flags: flags, samples: samples)
}

func fail(_ code: String, _ message: String, status: Int32 = 2) -> Never {
    cleanupDevices()
    emit(["type": "error", "code": code, "message": message])
    if writer.finish(timeout: 1.0, dropAudio: true) {
        exit(status)
    }
    _exit(status)
}

// MARK: - CoreAudio helpers

let system = AudioObjectID(kAudioObjectSystemObject)

func address(_ sel: AudioObjectPropertySelector,
             _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(mSelector: sel, mScope: scope, mElement: kAudioObjectPropertyElementMain)
}

func getU32(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector,
            _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> UInt32? {
    var a = address(sel, scope); var v: UInt32 = 0; var size = UInt32(4)
    return AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &v) == noErr ? v : nil
}

func getF64(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector) -> Double? {
    var a = address(sel); var v = 0.0; var size = UInt32(8)
    return AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &v) == noErr ? v : nil
}

func getString(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector) -> String? {
    var a = address(sel); var cf: Unmanaged<CFString>? = nil
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    guard AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &cf) == noErr, let s = cf else { return nil }
    return s.takeRetainedValue() as String
}

func getIDs(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector,
            _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> [AudioObjectID] {
    var a = address(sel, scope); var size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(obj, &a, 0, nil, &size) == noErr, size > 0 else { return [] }
    var ids = [AudioObjectID](repeating: 0, count: Int(size) / 4)
    return AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &ids) == noErr ? ids : []
}

func deviceForUID(_ uid: String) -> AudioObjectID? {
    var a = address(kAudioHardwarePropertyTranslateUIDToDevice)
    var cfUID = uid as CFString
    var dev = AudioObjectID(kAudioObjectUnknown)
    var size = UInt32(MemoryLayout<AudioObjectID>.size)
    let err = withUnsafeMutablePointer(to: &cfUID) {
        AudioObjectGetPropertyData(system, &a, UInt32(MemoryLayout<CFString>.size), $0, &size, &dev)
    }
    return err == noErr && dev != kAudioObjectUnknown ? dev : nil
}

func processObject(pid: pid_t) -> AudioObjectID? {
    var a = address(kAudioHardwarePropertyTranslatePIDToProcessObject)
    var p = pid
    var obj = AudioObjectID(kAudioObjectUnknown)
    var size = UInt32(MemoryLayout<AudioObjectID>.size)
    let err = AudioObjectGetPropertyData(system, &a, UInt32(MemoryLayout<pid_t>.size), &p, &size, &obj)
    return err == noErr && obj != kAudioObjectUnknown ? obj : nil
}

func latency(_ dev: AudioObjectID, _ scope: AudioObjectPropertyScope) -> [String: Any] {
    let streams = getIDs(dev, kAudioDevicePropertyStreams, scope)
    return [
        "device": getU32(dev, kAudioDevicePropertyLatency, scope) ?? 0,
        "safety": getU32(dev, kAudioDevicePropertySafetyOffset, scope) ?? 0,
        "stream": streams.first.flatMap { getU32($0, kAudioStreamPropertyLatency) } ?? 0,
        "buffer": getU32(dev, kAudioDevicePropertyBufferFrameSize) ?? 0,
        "rate": getF64(dev, kAudioDevicePropertyNominalSampleRate) ?? 0,
    ]
}

func describe(_ dev: AudioObjectID) -> [String: Any] {
    ["id": dev, "name": getString(dev, kAudioObjectPropertyName) ?? "?",
     "uid": getString(dev, kAudioDevicePropertyDeviceUID) ?? "?"]
}

/// The default output, and the device whose delay the listener hears:
/// itself, or for an aggregate (a Multi-Output Device) the sub-device
/// that clocks it.
func outputDevices() -> (AudioObjectID, AudioObjectID) {
    let dflt = getIDs(system, kAudioHardwarePropertyDefaultOutputDevice).first ?? 0
    if getU32(dflt, kAudioDevicePropertyTransportType) == kAudioDeviceTransportTypeAggregate,
       let uid = getString(dflt, kAudioAggregateDevicePropertyMainSubDevice),
       let sub = deviceForUID(uid) {
        return (dflt, sub)
    }
    return (dflt, dflt)
}

var timebase = mach_timebase_info_data_t()
mach_timebase_info(&timebase)
func hostSeconds(_ t: UInt64) -> Double {
    Double(t) * Double(timebase.numer) / Double(timebase.denom) / 1e9
}

// MARK: - a recording source

final class Source {
    let id: UInt32
    let device: AudioObjectID
    var proc: AudioDeviceIOProcID?
    var mono = [Float](repeating: 0, count: maxAudioFrames)

    init(id: UInt32, device: AudioObjectID) {
        self.id = id; self.device = device
    }

    func start(on queue: DispatchQueue) -> OSStatus {
        var err = AudioDeviceCreateIOProcIDWithBlock(&proc, device, queue) {
            [unowned self] now, input, inputTime, _, _ in
            self.deliver(input, inputTime.pointee, now.pointee)
        }
        if err == noErr { err = AudioDeviceStart(device, proc) }
        return err
    }

    func stop() {
        if let p = proc {
            AudioDeviceStop(device, p)
            AudioDeviceDestroyIOProcID(device, p)
            proc = nil
        }
    }

    func deliver(_ input: UnsafePointer<AudioBufferList>, _ ts: AudioTimeStamp, _ now: AudioTimeStamp) {
        let list = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: input))
        var frames = -1, channels = 0
        for buf in list {
            let ch = Int(buf.mNumberChannels)
            guard ch > 0, let raw = buf.mData else { continue }
            let n = Int(buf.mDataByteSize) / (4 * ch)
            if frames < 0 {
                frames = min(n, mono.count)
                for f in 0..<frames { mono[f] = 0 }
            }
            let p = raw.assumingMemoryBound(to: Float.self)
            for f in 0..<min(frames, n) {
                var s: Float = 0
                for c in 0..<ch { s += p[f * ch + c] }
                mono[f] += s
            }
            channels += ch
        }
        guard frames > 0, channels > 0 else { return }
        let scale = 1 / Float(channels)
        for f in 0..<frames { mono[f] *= scale }
        var flags: UInt32 = 0
        if ts.mFlags.contains(.hostTimeValid) { flags |= 1 }
        if ts.mFlags.contains(.sampleTimeValid) { flags |= 2 }
        mono.withUnsafeBufferPointer {
            emitAudio(source: id, hostTime: hostSeconds(ts.mHostTime), sampleTime: ts.mSampleTime,
                      nowTime: hostSeconds(now.mHostTime), flags: flags,
                      samples: UnsafeBufferPointer(rebasing: $0[0..<frames]))
        }
    }
}

// MARK: - main

let ioQueue = DispatchQueue(label: "sstap.io", qos: .userInteractive)
let signalQueue = DispatchQueue(label: "sstap.signal")
var sources: [Source] = []
var keepAlive: [AnyObject] = []     // timers and signal sources run() starts
var tapID = AudioObjectID(kAudioObjectUnknown)
var aggregateID = AudioObjectID(kAudioObjectUnknown)
var shuttingDown = false

let tapCreateLock: UnsafeMutablePointer<os_unfair_lock> = {
    let p = UnsafeMutablePointer<os_unfair_lock>.allocate(capacity: 1)
    p.initialize(to: os_unfair_lock())
    return p
}()
var inTapCreate = false

func setInTapCreate(_ value: Bool) {
    os_unfair_lock_lock(tapCreateLock)
    inTapCreate = value
    os_unfair_lock_unlock(tapCreateLock)
}

func isInTapCreate() -> Bool {
    os_unfair_lock_lock(tapCreateLock)
    defer { os_unfair_lock_unlock(tapCreateLock) }
    return inTapCreate
}

func cleanupDevices() {
    for s in sources { s.stop() }
    sources.removeAll()
    if aggregateID != kAudioObjectUnknown {
        AudioHardwareDestroyAggregateDevice(aggregateID)
        aggregateID = kAudioObjectUnknown
    }
    if #available(macOS 14.2, *), tapID != kAudioObjectUnknown {
        AudioHardwareDestroyProcessTap(tapID)
        tapID = kAudioObjectUnknown
    }
}

func shutdown(code: Int32, dropAudio: Bool) -> Never {
    if !shuttingDown {
        shuttingDown = true
        cleanupDevices()
        let timeout = (outPath == "-") ? 0.25 : 5.0
        if !writer.finish(timeout: timeout, dropAudio: dropAudio) {
            // Writer is blocked in stdio on a full pipe: skip atexit fflush(stdout).
            _exit(code)
        }
    }
    exit(code)
}

func installExitWatchers() {
    for sig in [SIGTERM, SIGINT] {
        signal(sig, SIG_IGN)
        let src = DispatchSource.makeSignalSource(signal: sig, queue: signalQueue)
        src.setEventHandler {
            if isInTapCreate() { _exit(0) }
            DispatchQueue.main.async { shutdown(code: 0, dropAudio: true) }
        }
        src.resume()
        keepAlive.append(src)
    }

    if outPath == "-" {
        // The app closes our stdin to stop us (and it closes when the app dies).
        // Installed before tap creation so cancelling during a TCC prompt still exits.
        Thread.detachNewThread {
            var buf = [UInt8](repeating: 0, count: 64)
            while true {
                let n = read(STDIN_FILENO, &buf, buf.count)
                if n > 0 { continue }
                if n < 0 && errno == EINTR { continue }
                break
            }
            if isInTapCreate() { _exit(0) }
            DispatchQueue.main.async { shutdown(code: 0, dropAudio: true) }
        }
    }
}

@available(macOS 14.2, *)
func run() {
    installExitWatchers()

    // The processes to leave out. A process only has an audio object once it
    // has used audio, so ones that are missing now are added when they appear.
    func findExcluded() -> [AudioObjectID] {
        excludePIDs.compactMap { processObject(pid: $0) }
    }
    var excludedObjects = findExcluded()

    let description = CATapDescription(stereoGlobalTapButExcludeProcesses: excludedObjects)
    description.uuid = UUID()
    description.name = "StreamSync"
    description.isPrivate = true
    description.muteBehavior = .unmuted
    setInTapCreate(true)
    var err = AudioHardwareCreateProcessTap(description, &tapID)
    setInTapCreate(false)
    if err != noErr {
        fail("tap-failed", "macOS would not let StreamSync tap this Mac's sound (error \(err)). "
             + "Allow it in System Settings > Privacy & Security > Screen & System Audio "
             + "Recording > System Audio Recording Only.")
    }

    // The tap alone, no output device beside it: an aggregate that held the
    // output would run that device's input too, switching AirPods to their
    // call profile or lighting a headset's microphone. Tested on its own,
    // the tap kept time with BlackHole to the microsecond over a minute.
    let (defaultOutput, heard) = outputDevices()
    let aggregate: [String: Any] = [
        kAudioAggregateDeviceNameKey: "StreamSync tap",
        kAudioAggregateDeviceUIDKey: "streamsync.tap." + UUID().uuidString,
        kAudioAggregateDeviceIsPrivateKey: true,
        kAudioAggregateDeviceIsStackedKey: false,
        kAudioAggregateDeviceTapAutoStartKey: true,
        kAudioAggregateDeviceTapListKey: [[
            kAudioSubTapUIDKey: description.uuid.uuidString,
            kAudioSubTapDriftCompensationKey: true,
        ]],
    ]
    err = AudioHardwareCreateAggregateDevice(aggregate as CFDictionary, &aggregateID)
    if err != noErr {
        fail("aggregate-failed", "Could not create the tap's device (error \(err)).")
    }

    var tapFormat = AudioStreamBasicDescription()
    var fmtSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
    var fmtAddr = address(kAudioTapPropertyFormat)
    AudioObjectGetPropertyData(tapID, &fmtAddr, 0, nil, &fmtSize, &tapFormat)

    sources.append(Source(id: 0, device: aggregateID))
    var compared: [[String: Any]] = []
    for (i, name) in compareNames.enumerated() {
        let match = getIDs(system, kAudioHardwarePropertyDevices).first {
            !getIDs($0, kAudioDevicePropertyStreams, kAudioObjectPropertyScopeInput).isEmpty &&
            (getString($0, kAudioObjectPropertyName) ?? "").localizedCaseInsensitiveContains(name)
        }
        guard let dev = match else { fail("no-device", "No input device named like \(name).") }
        sources.append(Source(id: UInt32(i + 1), device: dev))
        var d = describe(dev)
        d["source"] = i + 1
        d["latency"] = latency(dev, kAudioObjectPropertyScopeInput)
        compared.append(d)
    }

    let initialDeviceLatency = getU32(heard, kAudioDevicePropertyLatency, kAudioObjectPropertyScopeOutput) ?? 0
    let initialSafetyOffset = getU32(heard, kAudioDevicePropertySafetyOffset, kAudioObjectPropertyScopeOutput) ?? 0
    let initialOutputRate = getF64(heard, kAudioDevicePropertyNominalSampleRate) ?? 0
    let initialAggregateRate = getF64(aggregateID, kAudioDevicePropertyNominalSampleRate) ?? 0

    var outputInfo = describe(defaultOutput)
    outputInfo["latency"] = latency(heard, kAudioObjectPropertyScopeOutput)
    outputInfo["heard"] = describe(heard)
    emit([
        "type": "hello", "version": 1, "pid": getpid(),
        "tap": ["rate": tapFormat.mSampleRate, "channels": tapFormat.mChannelsPerFrame,
                "aggregate_rate": initialAggregateRate,
                "excluded_pids": excludePIDs.map { Int($0) }, "excluded_now": excludedObjects.count],
        "output": outputInfo,
        "compare": compared,
    ])

    for s in sources {
        let e = s.start(on: ioQueue)
        if e != noErr { fail("start-failed", "Could not start recording (error \(e)).") }
    }

    // Once a second: is anything other than the excluded processes playing,
    // and has a process to exclude appeared? "playing" lets the app tell
    // "nothing is playing" from "macOS is not letting StreamSync hear it".
    var lastPlaying: Bool? = nil
    let ticker = DispatchSource.makeTimerSource(queue: .main)
    ticker.schedule(deadline: .now() + 1, repeating: 1)
    ticker.setEventHandler {
        let found = findExcluded()
        if Set(found) != Set(excludedObjects) {
            let prev = excludedObjects
            description.processes = found
            // The property's data is the description object itself, so
            // what goes in is a pointer to that object reference.
            var a = address(kAudioTapPropertyDescription)
            var ref: UnsafeMutableRawPointer? = Unmanaged.passUnretained(description).toOpaque()
            let status = AudioObjectSetPropertyData(tapID, &a, 0, nil,
                                                    UInt32(MemoryLayout<UnsafeMutableRawPointer?>.size), &ref)
            if status == noErr {
                excludedObjects = found
                emit(["type": "status", "excluded_now": excludedObjects.count])
            } else {
                // Keep the previous set so the next 1 s tick retries.
                description.processes = prev
            }
        }
        let mine = Set(excludedObjects)
        let me = processObject(pid: getpid())
        let playing = getIDs(system, kAudioHardwarePropertyProcessObjectList).contains {
            !mine.contains($0) && $0 != me && getU32($0, kAudioProcessPropertyIsRunningOutput) == 1
        }
        if playing != lastPlaying {
            lastPlaying = playing
            emit(["type": "status", "playing": playing])
        }
    }
    ticker.resume()
    keepAlive.append(ticker)

    // A new default output or an in-place latency/rate change (e.g. AirPods
    // switching between A2DP and HFP) changes the delay or sample rate the
    // app uses: say so and stop, and the app starts a fresh recorder.
    func onOutputChanged() {
        guard !shuttingDown else { return }
        emit(["type": "event", "event": "output-changed"])
        shutdown(code: 3, dropAudio: true)
    }

    func checkOutputChanged() {
        let curLatency = getU32(heard, kAudioDevicePropertyLatency, kAudioObjectPropertyScopeOutput) ?? 0
        let curSafety = getU32(heard, kAudioDevicePropertySafetyOffset, kAudioObjectPropertyScopeOutput) ?? 0
        let curRate = getF64(heard, kAudioDevicePropertyNominalSampleRate) ?? 0
        let curAggRate = getF64(aggregateID, kAudioDevicePropertyNominalSampleRate) ?? 0
        if curLatency != initialDeviceLatency || curSafety != initialSafetyOffset
            || curRate != initialOutputRate || curAggRate != initialAggregateRate {
            onOutputChanged()
        }
    }

    var outAddr = address(kAudioHardwarePropertyDefaultOutputDevice)
    AudioObjectAddPropertyListenerBlock(system, &outAddr, .main) { _, _ in
        onOutputChanged()
    }
    if heard != 0 && heard != kAudioObjectUnknown {
        for prop in [
            address(kAudioDevicePropertyLatency, kAudioObjectPropertyScopeOutput),
            address(kAudioDevicePropertySafetyOffset, kAudioObjectPropertyScopeOutput),
            address(kAudioDevicePropertyNominalSampleRate),
        ] {
            var a = prop
            AudioObjectAddPropertyListenerBlock(heard, &a, .main) { _, _ in
                checkOutputChanged()
            }
        }
    }
    if aggregateID != 0 && aggregateID != kAudioObjectUnknown {
        var aggAddr = address(kAudioDevicePropertyNominalSampleRate)
        AudioObjectAddPropertyListenerBlock(aggregateID, &aggAddr, .main) { _, _ in
            checkOutputChanged()
        }
    }

    if let s = seconds {
        DispatchQueue.main.asyncAfter(deadline: .now() + s) {
            shutdown(code: 0, dropAudio: false)
        }
    }
}

if #available(macOS 14.2, *) {
    run()
} else {
    fail("needs-14.2", "Recording this Mac's sound needs macOS 14.2 or later.")
}
dispatchMain()
