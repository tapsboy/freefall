import AVFoundation
import os

/// Copy the first hardware channel into a bounded mailbox. Never send socket
/// traffic, run inference or hop to MainActor from the audio callback.
private final class MicrophoneBuffer: Sendable {
    struct Batch: Sendable {
        var bytes = Data()
        var endTime: Double?
    }
    private struct Storage {
        var bytes = [UInt8](repeating: 0, count: 768_000)
        var count = 0
        var endTime: Double?
    }
    private let bufferLock = OSAllocatedUnfairLock(initialState: Storage())

    func install(on input: AVAudioInputNode, format: AVAudioFormat, engine: AVAudioEngine) {
        // A tap can batch ~100 ms of input. Receive device-sized packets instead.
        // The render thread must never wait for a read or allocate a new Data.
        let rate = format.sampleRate
        let sink = AVAudioSinkNode { [self] timestamp, frames, buffers in
            let channel = buffers.pointee.mBuffers
            guard let source = channel.mData else { return noErr }
            let size = Int(channel.mDataByteSize)
            _ = bufferLock.withLockIfAvailableUnchecked { storage in
                guard size <= storage.bytes.count else { return }
                if storage.count + size > storage.bytes.count { storage.count = 0 }
                let offset = storage.count
                storage.bytes.withUnsafeMutableBytes { destination in
                    destination.baseAddress!.advanced(by: offset).copyMemory(from: source, byteCount: size)
                }
                storage.count += size
                storage.endTime = timestamp.pointee.mFlags.contains(.hostTimeValid)
                    ? AVAudioTime.seconds(forHostTime: timestamp.pointee.mHostTime) + Double(frames) / rate
                    : nil
            }
            return noErr
        }
        engine.attach(sink)
        engine.connect(input, to: sink, format: format)
    }

    func drain() -> Batch {
        bufferLock.withLock { storage in
            guard storage.count > 0 else { return Batch() }
            defer { storage.count = 0 }
            return Batch(bytes: Data(storage.bytes.prefix(storage.count)), endTime: storage.endTime)
        }
    }
}

@MainActor
final class VoiceAudio {
    fileprivate let engine = AVAudioEngine()
    fileprivate let player = AVAudioPlayerNode()
    fileprivate let output = AVAudioFormat(standardFormatWithSampleRate: 24000, channels: 1)!
    fileprivate let microphone = MicrophoneBuffer()
    let owner: Int
    var generation = 0
    var playing = false
    fileprivate let sampleRate: Double
    private var lastRestart: ContinuousClock.Instant?
    private var restartCount = 0

    init(owner: Int, echoCancel: Bool) throws {
        self.owner = owner
        let input = engine.inputNode
        if echoCancel {
            // Establish both sides of the duplex graph before negotiating formats.
            _ = engine.outputNode
            do {
                try input.setVoiceProcessingEnabled(true)
            } catch {
                let cause = error as NSError
                throw RPCError(code: "ECHO_UNAVAILABLE",
                               message: "Voice processing enable failed (\(cause.domain) \(cause.code)).")
            }
        }
        let format = input.outputFormat(forBus: 0)
        sampleRate = format.sampleRate
        guard format.sampleRate > 0, format.channelCount > 0,
              format.commonFormat == .pcmFormatFloat32, !format.isInterleaved else {
            throw RPCError(code: "AUDIO", message: "No compatible microphone.")
        }
        engine.attach(player)
        engine.connect(player, to: engine.mainMixerNode, format: output)
        if echoCancel {
            // VoiceProcessingIO requires matching client formats on both buses.
            // Let the mixer convert the 24 kHz Kokoro stream to the input format.
            engine.connect(engine.mainMixerNode, to: engine.outputNode, format: format)
        }
        microphone.install(on: input, format: format, engine: engine)
        do {
            try engine.start()
        } catch {
            shutdown()
            if echoCancel {
                let cause = error as NSError
                throw RPCError(code: "ECHO_UNAVAILABLE",
                               message: "Voice processing start failed (\(cause.domain) \(cause.code)).")
            }
            throw RPCError(code: "AUDIO", message: "Audio engine failed to start.")
        }
    }

    // Opening a Bluetooth mic can switch the output route, stopping the
    // engine. Closing the input immediately can undo that switch every time.
    fileprivate func ensureRunning() throws {
        guard !engine.isRunning else { return }
        let now = ContinuousClock.now
        if let lastRestart, now - lastRestart > .seconds(10) { restartCount = 0 }
        if restartCount < 3, engine.inputNode.outputFormat(forBus: 0).sampleRate == sampleRate {
            restartCount += 1
            lastRestart = now
            player.stop()
            playing = false
            generation += 1
            _ = microphone.drain()
            try? engine.start()
            if engine.isRunning { return }
        }
        throw RPCError(code: "AUDIO", message: "Audio device stopped.")
    }

    static func permission() -> String {
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized: return "authorized"
        case .notDetermined: return "undetermined"
        default: return "denied"
        }
    }

    fileprivate func shutdown() {
        player.stop()
        engine.stop()
    }
}

@MainActor
final class VoiceSession {
    private(set) var active: VoiceAudio?

    func close(owner: Int? = nil) {
        guard let audio = active, owner == nil || owner == audio.owner else { return }
        audio.shutdown()
        active = nil
    }

    func handle(_ request: RPCRequest, owner: Int, core: CoreController) throws -> JSONValue {
        if request.method == "voice.capabilities" { return .int(1) }
        if request.method == "voice.permission" { return .string(VoiceAudio.permission()) }
        if request.method == "voice.close" {
            close(owner: owner)
            return .bool(true)
        }
        guard core.input.safetyState != .stopped else {
            throw RPCError(code: RPCErrorCode.stopped, message: "Voice stopped.")
        }
        if request.method == "voice.open" {
            guard active == nil, VoiceAudio.permission() == "authorized",
                  core.isConnected(owner) else {
                throw RPCError(code: "AUDIO", message: "Microphone unavailable or busy.")
            }
            let audio = try VoiceAudio(owner: owner, echoCancel: request.params?.bool("echoCancel") == true)
            active = audio
            return .double(audio.sampleRate)
        }
        guard let audio = active, audio.owner == owner else {
            throw RPCError(code: "AUDIO", message: "No active voice session for this connection.")
        }
        switch request.method {
        case "voice.read":
            try audio.ensureRunning()
            let batch = audio.microphone.drain()
            let pcm = JSONValue.string(batch.bytes.base64EncodedString())
            if request.params?.bool("timed") == true {
                let now = AVAudioTime.seconds(forHostTime: mach_absolute_time())
                // Anchor playback to the render clock, independent of socket latency.
                var elapsed = JSONValue.null
                if audio.playing, let render = audio.player.lastRenderTime, render.isHostTimeValid,
                   let position = audio.player.playerTime(forNodeTime: render), position.sampleRate > 0 {
                    elapsed = .double(Double(position.sampleTime) / position.sampleRate
                                      + now - AVAudioTime.seconds(forHostTime: render.hostTime))
                }
                return .object(["pcm": pcm, "age": batch.endTime.map { .double(now - $0) } ?? .null,
                                "playing": .bool(audio.playing), "generation": .int(audio.generation),
                                "playbackSeconds": elapsed])
            }
            return pcm
        case "voice.interrupt":
            let playing = audio.playing
            audio.generation += 1
            audio.playing = false
            audio.player.stop()
            if request.params?.bool("timed") == true {
                return .object(["generation": .int(audio.generation), "playing": .bool(playing)])
            }
            return .int(audio.generation)
        case "voice.play":
            try audio.ensureRunning()
            // Concurrent RPC tasks can arrive out of order after cancellation.
            guard request.params?.int("generation") == audio.generation else { return .bool(false) }
            guard let encoded = request.params?.string("pcm"),
                  let data = Data(base64Encoded: encoded), !data.isEmpty, data.count % 4 == 0,
                  let buffer = AVAudioPCMBuffer(pcmFormat: audio.output, frameCapacity: UInt32(data.count / 4)),
                  let channel = buffer.floatChannelData?[0] else {
                throw RPCError(code: RPCErrorCode.invalidParams, message: "Expected mono Float32 PCM.")
            }
            buffer.frameLength = buffer.frameCapacity
            data.copyBytes(to: UnsafeMutableRawBufferPointer(start: channel, count: data.count))
            let generation = audio.generation
            audio.playing = true
            audio.player.scheduleBuffer(buffer, completionCallbackType: .dataPlayedBack) { [weak audio] _ in
                Task { @MainActor in
                    if audio?.generation == generation { audio?.playing = false }
                }
            }
            audio.player.play()
            return .bool(true)
        default:
            throw RPCError(code: RPCErrorCode.unknownMethod, message: "Unknown voice method.")
        }
    }
}
