import CoreGraphics
import CoreImage
import CoreMedia
import CoreVideo
import Foundation
import ImageIO
@preconcurrency import ScreenCaptureKit
import UniformTypeIdentifiers
import os

/// Configuration for `ScreenCaptureKit` capture and privacy filtering.
public struct CaptureConfig: Sendable, Codable, Equatable {
    /// Target display ID (`nil` = primary display).
    public var displayID: UInt32?
    /// Maximum pixel dimension (width or height) for GPU downscaling.
    public var maxDimension: Int
    /// JPEG compression quality (0.1 ... 1.0).
    public var jpegQuality: Double
    /// Continuous stream frame rate (frames per second).
    public var fps: Double
    /// Minimum `dHash` Hamming distance to emit a continuous stream frame event.
    public var dhashThreshold: Int
    /// Optional user-configured bundle IDs to hide from capture (e.g., password managers).
    public var excludedBundleIDs: [String]
    /// Whether to render the mouse cursor in captured frames.
    public var showsCursor: Bool

    public init(
        displayID: UInt32? = nil,
        maxDimension: Int = 1280,
        jpegQuality: Double = 0.80,
        fps: Double = 2.0,
        dhashThreshold: Int = 2,
        excludedBundleIDs: [String] = [],
        showsCursor: Bool = true
    ) {
        self.displayID = displayID
        self.maxDimension = maxDimension
        self.jpegQuality = jpegQuality
        self.fps = fps
        self.dhashThreshold = dhashThreshold
        self.excludedBundleIDs = excludedBundleIDs
        self.showsCursor = showsCursor
    }
}

/// Metadata for a captured display returned by `capture.displays`.
public struct DisplayDescriptor: Sendable, Codable, Equatable {
    public let displayID: UInt32
    public let isPrimary: Bool
    public let originX: Double
    public let originY: Double
    public let width: Double
    public let height: Double
    public let scaleFactor: Double
}

/// Payload for a captured frame returned over IPC.
public struct CapturedFrame: Sendable, Codable, Equatable {
    public let frameId: Int
    public let timestamp: Double
    public let dhash: String
    public let hammingDistance: Int
    public let byteCount: Int
    public let jpegBase64: String?
    public let geometry: DisplayGeometry
    public let excludedBundleIDs: [String]
}

/// Manages `ScreenCaptureKit` single-frame snapshots and continuous `SCStream` capture.
///
/// Invariants enforced here:
/// - Always excludes `freefall-core`'s own `SCRunningApplication` / windows so the HUD
///   never pollutes vision frames or triggers false `dHash` diffs.
/// - Uses `SCStreamConfiguration` built-in GPU downscaling (no custom Metal shaders).
/// - Computes 64-bit `dHash` on a 9×8 grayscale thumbnail (<0.1 ms).
public final class CaptureManager: NSObject, @unchecked Sendable, SCStreamOutput, SCStreamDelegate {
    private struct MutableState: @unchecked Sendable {
        var config: CaptureConfig = CaptureConfig()
        var frameCounter: Int = 0
        var lastHash: UInt64?
        var latestFrame: CapturedFrame?
        var currentGeometry: DisplayGeometry?
        var isStreaming: Bool = false
        var stream: SCStream?
        var onStreamFrame: (@Sendable (CapturedFrame) -> Void)?
        var onStreamError: (@Sendable (String) -> Void)?
    }

    private let lock = OSAllocatedUnfairLock(initialState: MutableState())
    private let streamQueue = DispatchQueue(label: "freefall.core.capture.stream", qos: .userInitiated)
    private let ciContext = CIContext(options: [.useSoftwareRenderer: false])

    public override init() {
        super.init()
    }

    public static func hasScreenRecordingPermission() -> Bool {
        CGPreflightScreenCaptureAccess()
    }

    public static func requestScreenRecordingPermission() -> Bool {
        CGRequestScreenCaptureAccess()
    }

    public func currentConfig() -> CaptureConfig {
        lock.withLock { $0.config }
    }

    public func isStreaming() -> Bool {
        lock.withLock { $0.isStreaming }
    }

    public func latestFrame() -> CapturedFrame? {
        lock.withLock { $0.latestFrame }
    }

    public func updateConfig(_ transform: @Sendable (inout CaptureConfig) -> Void) -> CaptureConfig {
        lock.withLock { state in
            transform(&state.config)
            return state.config
        }
    }

    /// Lists all active displays in canonical logical coordinates (top-left origin).
    public func listDisplays() async throws -> [DisplayDescriptor] {
        guard Self.hasScreenRecordingPermission() else {
            throw RPCError(
                code: RPCErrorCode.permissionDenied,
                message: "Screen Recording permission is required. Enable freefall-core in System Settings > Privacy & Security > Screen & System Audio Recording."
            )
        }
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        let primaryID = CGMainDisplayID()
        return content.displays.map { display in
            let bounds = CGDisplayBounds(display.displayID)
            let scale = Self.scaleFactor(for: display.displayID)
            return DisplayDescriptor(
                displayID: display.displayID,
                isPrimary: display.displayID == primaryID,
                originX: Double(bounds.origin.x),
                originY: Double(bounds.origin.y),
                width: Double(bounds.size.width),
                height: Double(bounds.size.height),
                scaleFactor: scale
            )
        }
    }

    /// Captures a single downscaled JPEG snapshot using `SCScreenshotManager`,
    /// always excluding `freefall-core`'s own HUD and any privacy-excluded bundle IDs.
    public func captureSnapshot(includeImage: Bool = true) async throws -> CapturedFrame {
        guard Self.hasScreenRecordingPermission() else {
            throw RPCError(
                code: RPCErrorCode.permissionDenied,
                message: "Screen Recording permission is required. Enable freefall-core in System Settings > Privacy & Security > Screen & System Audio Recording."
            )
        }

        let cfg = currentConfig()
        let (filter, streamConfig, geometry) = try await buildFilterAndConfig(config: cfg)

        let cgImage: CGImage
        do {
            cgImage = try await SCScreenshotManager.captureImage(
                contentFilter: filter,
                configuration: streamConfig
            )
        } catch {
            throw RPCError(
                code: RPCErrorCode.captureFailed,
                message: "SCScreenshotManager.captureImage failed: \(error.localizedDescription)"
            )
        }

        return try processCGImage(
            cgImage,
            geometry: geometry,
            config: cfg,
            includeImage: includeImage
        )
    }

    /// Starts continuous `SCStream` capture, firing `onFrame` whenever a frame's `dHash`
    /// differs from the previous emitted frame by at least `config.dhashThreshold`.
    public func startStream(
        onFrame: @escaping @Sendable (CapturedFrame) -> Void,
        onError: @escaping @Sendable (String) -> Void
    ) async throws -> DisplayGeometry {
        guard Self.hasScreenRecordingPermission() else {
            throw RPCError(
                code: RPCErrorCode.permissionDenied,
                message: "Screen Recording permission is required."
            )
        }

        // Stop any prior stream cleanly first.
        await stopStream()

        let cfg = currentConfig()
        let (filter, streamConfig, geometry) = try await buildFilterAndConfig(config: cfg)

        let stream = SCStream(filter: filter, configuration: streamConfig, delegate: self)
        try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: streamQueue)

        lock.withLock { state in
            state.stream = stream
            state.currentGeometry = geometry
            state.isStreaming = true
            state.onStreamFrame = onFrame
            state.onStreamError = onError
        }

        do {
            try await stream.startCapture()
        } catch {
            lock.withLock { state in
                state.stream = nil
                state.isStreaming = false
                state.onStreamFrame = nil
                state.onStreamError = nil
            }
            throw RPCError(
                code: RPCErrorCode.captureFailed,
                message: "SCStream.startCapture failed: \(error.localizedDescription)"
            )
        }

        return geometry
    }

    /// Stops continuous `SCStream` capture if running.
    public func stopStream() async {
        let existingStream: SCStream? = lock.withLock { state in
            let s = state.stream
            state.stream = nil
            state.isStreaming = false
            state.onStreamFrame = nil
            state.onStreamError = nil
            return s
        }
        if let existingStream {
            try? await existingStream.stopCapture()
        }
    }

    // MARK: - SCStreamOutput

    public func stream(
        _ stream: SCStream,
        didOutputSampleBuffer sampleBuffer: CMSampleBuffer,
        of type: SCStreamOutputType
    ) {
        guard type == .screen else { return }
        guard sampleBuffer.isValid,
              let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer)
        else {
            return
        }

        let snapshotState: (CaptureConfig, DisplayGeometry?, (@Sendable (CapturedFrame) -> Void)?) =
            lock.withLock { ($0.config, $0.currentGeometry, $0.onStreamFrame) }

        guard let geometry = snapshotState.1 else { return }
        let cfg = snapshotState.0

        let ciImage = CIImage(cvPixelBuffer: pixelBuffer)
        let extent = ciImage.extent
        guard !extent.isEmpty,
              let cgImage = ciContext.createCGImage(ciImage, from: extent)
        else {
            return
        }

        // Compute dHash first before paying JPEG encoding cost if unchanged.
        let hashValue = DHash.compute(from: cgImage) ?? 0
        let shouldEmit: (emit: Bool, distance: Int) = lock.withLock { state in
            guard let prev = state.lastHash else {
                return (true, 64)
            }
            let dist = DHash.hammingDistance(prev, hashValue)
            return (dist >= cfg.dhashThreshold, dist)
        }

        guard shouldEmit.emit else { return }

        guard let jpegData = Self.encodeJPEG(cgImage: cgImage, quality: cfg.jpegQuality) else {
            return
        }

        let timestamp = Date().timeIntervalSince1970
        let frame: CapturedFrame = lock.withLock { state in
            state.frameCounter += 1
            state.lastHash = hashValue
            let f = CapturedFrame(
                frameId: state.frameCounter,
                timestamp: timestamp,
                dhash: DHash.hexString(hashValue),
                hammingDistance: shouldEmit.distance,
                byteCount: jpegData.count,
                jpegBase64: jpegData.base64EncodedString(),
                geometry: geometry,
                excludedBundleIDs: cfg.excludedBundleIDs
            )
            state.latestFrame = f
            return f
        }

        snapshotState.2?(frame)
    }

    // MARK: - SCStreamDelegate

    public func stream(_ stream: SCStream, didStopWithError error: Error) {
        let onError = lock.withLock { state -> (@Sendable (String) -> Void)? in
            state.isStreaming = false
            state.stream = nil
            return state.onStreamError
        }
        onError?(error.localizedDescription)
    }

    // MARK: - Internal Helpers

    private func buildFilterAndConfig(
        config: CaptureConfig
    ) async throws -> (SCContentFilter, SCStreamConfiguration, DisplayGeometry) {
        let content: SCShareableContent
        do {
            content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        } catch {
            throw RPCError(
                code: RPCErrorCode.captureFailed,
                message: "SCShareableContent query failed: \(error.localizedDescription)"
            )
        }

        let primaryID = CGMainDisplayID()
        let targetDisplay: SCDisplay?
        if let requestedID = config.displayID {
            targetDisplay = content.displays.first { $0.displayID == requestedID }
        } else {
            targetDisplay = content.displays.first { $0.displayID == primaryID } ?? content.displays.first
        }

        guard let display = targetDisplay else {
            throw RPCError(code: RPCErrorCode.captureFailed, message: "No matching display found.")
        }

        // HARD INVARIANT: Always exclude freefall-core's own application & windows so our
        // HUD glow and annotations never pollute vision frames or trip dHash.
        let ownPID = ProcessInfo.processInfo.processIdentifier
        let excludedBundleSet = Set(config.excludedBundleIDs)

        var excludedApps: [SCRunningApplication] = content.applications.filter { app in
            if app.processID == ownPID { return true }
            if !app.bundleIdentifier.isEmpty && excludedBundleSet.contains(app.bundleIdentifier) {
                return true
            }
            return false
        }

        // Belt-and-suspenders: if an unbundled CLI process wasn't present in `content.applications`,
        // check owningApplication on `content.windows` as well.
        let ownAppFromWindows = content.windows
            .compactMap { $0.owningApplication }
            .first { $0.processID == ownPID }
        if let ownAppFromWindows, !excludedApps.contains(where: { $0.processID == ownPID }) {
            excludedApps.append(ownAppFromWindows)
        }

        let filter: SCContentFilter
        if !excludedApps.isEmpty {
            filter = SCContentFilter(
                display: display,
                excludingApplications: excludedApps,
                exceptingWindows: []
            )
        } else {
            let excludedWindows = content.windows.filter { win in
                if let app = win.owningApplication {
                    return app.processID == ownPID || excludedBundleSet.contains(app.bundleIdentifier)
                }
                return false
            }
            filter = SCContentFilter(display: display, excludingWindows: excludedWindows)
        }

        let bounds = CGDisplayBounds(display.displayID)
        let primaryBounds = CGDisplayBounds(primaryID)
        let scale = Self.scaleFactor(for: display.displayID)
        let (captureW, captureH) = CoordinateMapper.scaledCaptureDimensions(
            logicalWidth: Double(bounds.size.width),
            logicalHeight: Double(bounds.size.height),
            maxDimension: config.maxDimension
        )

        let streamConfig = SCStreamConfiguration()
        streamConfig.width = captureW
        streamConfig.height = captureH
        streamConfig.pixelFormat = kCVPixelFormatType_32BGRA
        streamConfig.showsCursor = config.showsCursor
        streamConfig.queueDepth = 3
        let clampedFPS = max(0.2, min(config.fps, 30.0))
        streamConfig.minimumFrameInterval = CMTime(seconds: 1.0 / clampedFPS, preferredTimescale: 600)

        let geometry = DisplayGeometry(
            displayID: display.displayID,
            originX: Double(bounds.origin.x),
            originY: Double(bounds.origin.y),
            width: Double(bounds.size.width),
            height: Double(bounds.size.height),
            scaleFactor: scale,
            captureWidth: captureW,
            captureHeight: captureH,
            primaryDisplayHeight: Double(primaryBounds.size.height)
        )

        return (filter, streamConfig, geometry)
    }

    private func processCGImage(
        _ cgImage: CGImage,
        geometry: DisplayGeometry,
        config: CaptureConfig,
        includeImage: Bool
    ) throws -> CapturedFrame {
        let hashValue = DHash.compute(from: cgImage) ?? 0
        let jpegData: Data?
        if includeImage {
            guard let encoded = Self.encodeJPEG(cgImage: cgImage, quality: config.jpegQuality) else {
                throw RPCError(code: RPCErrorCode.captureFailed, message: "Failed to encode frame as JPEG.")
            }
            jpegData = encoded
        } else {
            jpegData = nil
        }

        let timestamp = Date().timeIntervalSince1970
        return lock.withLock { state in
            let distance = state.lastHash.map { DHash.hammingDistance($0, hashValue) } ?? 64
            state.frameCounter += 1
            state.lastHash = hashValue
            let frame = CapturedFrame(
                frameId: state.frameCounter,
                timestamp: timestamp,
                dhash: DHash.hexString(hashValue),
                hammingDistance: distance,
                byteCount: jpegData?.count ?? 0,
                jpegBase64: jpegData?.base64EncodedString(),
                geometry: geometry,
                excludedBundleIDs: config.excludedBundleIDs
            )
            state.latestFrame = frame
            return frame
        }
    }

    private static func encodeJPEG(cgImage: CGImage, quality: Double) -> Data? {
        let data = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(
            data as CFMutableData,
            UTType.jpeg.identifier as CFString,
            1,
            nil
        ) else {
            return nil
        }
        let clampedQuality = min(max(quality, 0.1), 1.0)
        let options: [CFString: Any] = [
            kCGImageDestinationLossyCompressionQuality: clampedQuality
        ]
        CGImageDestinationAddImage(dest, cgImage, options as CFDictionary)
        guard CGImageDestinationFinalize(dest) else { return nil }
        return data as Data
    }

    private static func scaleFactor(for displayID: CGDirectDisplayID) -> Double {
        guard let mode = CGDisplayCopyDisplayMode(displayID), mode.width > 0 else {
            return 1.0
        }
        return Double(mode.pixelWidth) / Double(mode.width)
    }
}
