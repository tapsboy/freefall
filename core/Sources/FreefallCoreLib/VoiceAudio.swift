import AVFoundation
import os

/// Copy the first hardware channel into a bounded mailbox. Never send socket
/// traffic, run inference or hop to MainActor from the audio callback.
private final class MicrophoneBuffer: Sendable {
    private let bytes = OSAllocatedUnfairLock(initialState: Data())

    func install(on input: AVAudioInputNode, format: AVAudioFormat) {
        input.installTap(onBus: 0, bufferSize: 1024, format: format) { [self] buffer, _ in
            guard let channel = buffer.floatChannelData?[0] else { return }
            let chunk = Data(bytes: channel, count: Int(buffer.frameLength) * 4)
            bytes.withLock { data in
                data.append(chunk)
                if data.count > 768_000 { data.removeFirst(data.count - 768_000) }
            }
        }
    }

    func drain() -> Data {
        bytes.withLock { data in
            defer { data = Data() }
            return data
        }
    }
}

@MainActor
final class VoiceAudio {
    fileprivate let engine = AVAudioEngine()
    fileprivate let player = AVAudioPlayerNode()
    fileprivate let output = AVAudioFormat(standardFormatWithSampleRate: 24000, channels: 1)!
    fileprivate let microphone = MicrophoneBuffer()
    fileprivate let owner: Int
    fileprivate var generation = 0
    fileprivate let sampleRate: Double
    private var lastRestart: ContinuousClock.Instant?
    private var restartCount = 0

    init(owner: Int) throws {
        self.owner = owner
        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        sampleRate = format.sampleRate
        guard format.sampleRate > 0, format.channelCount > 0,
              format.commonFormat == .pcmFormatFloat32, !format.isInterleaved else {
            throw RPCError(code: "AUDIO", message: "No compatible microphone.")
        }
        engine.attach(player)
        engine.connect(player, to: engine.mainMixerNode, format: output)
        microphone.install(on: input, format: format)
        try engine.start()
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
        engine.inputNode.removeTap(onBus: 0)
    }
}

@MainActor
final class VoiceSession {
    private var active: VoiceAudio?

    func close(owner: Int? = nil) {
        guard let audio = active, owner == nil || owner == audio.owner else { return }
        audio.shutdown()
        active = nil
    }

    func handle(_ request: RPCRequest, owner: Int, core: CoreController) throws -> JSONValue {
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
            let audio = try VoiceAudio(owner: owner)
            active = audio
            return .double(audio.sampleRate)
        }
        guard let audio = active, audio.owner == owner else {
            throw RPCError(code: "AUDIO", message: "No active voice session for this connection.")
        }
        switch request.method {
        case "voice.read":
            try audio.ensureRunning()
            return .string(audio.microphone.drain().base64EncodedString())
        case "voice.interrupt":
            audio.generation += 1
            audio.player.stop()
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
            audio.player.scheduleBuffer(buffer)
            audio.player.play()
            return .bool(true)
        default:
            throw RPCError(code: RPCErrorCode.unknownMethod, message: "Unknown voice method.")
        }
    }
}
