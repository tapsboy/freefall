import AVFoundation
import AppKit
import Foundation

/// Top-level coordinator wiring the UDS JSON-RPC server to Capture, Accessibility,
/// Input/Takeover, and Overlay subsystems.
public final class CoreController: @unchecked Sendable {
    public static let version = "0.1.0"

    public let socketPath: String
    public let capture: CaptureManager
    public let accessibility: AccessibilityInspector
    public let input: InputController
    /// Native identities of reviewed targets (Phase III-B). Never encoded.
    let targetBindings = TargetBindings()
    @MainActor public let overlay: OverlayController

    @MainActor private let voice = VoiceSession()

    @MainActor func isConnected(_ id: Int) -> Bool {
        server?.isConnected(id) == true
    }

    private var server: UDSServer?
    private let onShutdown: @Sendable () -> Void

    @MainActor
    public init(
        socketPath: String,
        takeoverConfig: TakeoverConfig = TakeoverConfig(),
        onShutdown: @escaping @Sendable () -> Void = {}
    ) {
        self.socketPath = socketPath
        self.capture = CaptureManager()
        self.accessibility = AccessibilityInspector()
        self.input = InputController(config: takeoverConfig)
        self.overlay = OverlayController()
        self.onShutdown = onShutdown
    }

    /// Starts the UDS server and optionally arms the passive HID `CGEventTap`.
    @MainActor
    public func start(enableEventTap: Bool = true) throws {
        let srv = UDSServer(socketPath: socketPath, onDisconnect: { [weak self] id in
            Task { @MainActor in self?.voice.close(owner: id) }
        }) { [weak self] request, ctx in
            guard let self else {
                return RPCResponse.failure(id: request.id, code: RPCErrorCode.internalError, message: "Server shutting down.")
            }
            return await self.handleRequest(request, context: ctx)
        }
        try srv.start()
        self.server = srv

        input.setOnTransition { [weak self] transition in
            guard let self else { return }
            self.handleSafetyTransition(transition)
        }

        if enableEventTap {
            let armed = input.startEventTap()
            if !armed {
                fputs("[freefall-core] Warning: CGEventTap could not be armed (grant Accessibility / Input Monitoring permission in System Settings).\n", stderr)
            }
        }
    }

    /// Cleanly stops streaming, HUD, event tap, and UDS server.
    @MainActor
    public func stop() async {
        await capture.stopStream()
        stopImmediate()
    }

    /// Synchronous teardown safe to call from `applicationWillTerminate` without blocking MainActor.
    @MainActor
    public func stopImmediate() {
        voice.close()
        input.stopEventTap()
        overlay.clearAnnotations()
        overlay.setMode(.idle)
        server?.stop()
        server = nil
    }

    // MARK: - Safety Transitions

    private func handleSafetyTransition(_ transition: TakeoverTransition) {
        if transition.state != .ready {
            // No reviewed target survives Yield or Stop; a resumed task must review again.
            targetBindings.removeAll()
        }
        Task { @MainActor [weak self] in
            guard let self else { return }
            if transition.shouldClearAnnotations {
                self.overlay.clearAnnotations()
            }
            switch transition.state {
            case .yielded:
                // Coach Mode never takes over the cursor, so keep coaching HUD intact when the user moves the mouse.
                if self.overlay.currentMode() != .coaching {
                    self.overlay.setMode(.yielded, message: "freefall · Yielded to You (\(transition.reason))")
                }
            case .stopped:
                self.voice.close()
                self.overlay.setMode(.stopped, message: "freefall · Stopped (\(transition.reason))")
                // Auto-dismiss red flash after a short beat so the screen returns clean.
                Task { @MainActor [weak self] in
                    try? await Task.sleep(for: .milliseconds(1200))
                    guard let self else { return }
                    if self.overlay.currentMode() == .stopped && self.overlay.activeAnnotationCount() == 0 {
                        self.overlay.setMode(.idle)
                    }
                }
            case .ready:
                let currentMode = self.overlay.currentMode()
                if currentMode == .yielded || currentMode == .stopped {
                    self.overlay.setMode(.idle)
                }
            }
        }

        let payload: JSONValue = .object([
            "state": .string(transition.state.rawValue),
            "reason": .string(transition.reason),
            "clearedAnnotations": .bool(transition.shouldClearAnnotations),
            "timestamp": .double(transition.timestamp),
        ])
        server?.broadcastEvent(RPCEvent(event: "safety.state_changed", data: payload))
    }

    // MARK: - Stale-Target Protection (Phase III-B)

    /// Refuses an approved action whose target changed after review. Runs immediately before
    /// input is injected. Requests without `expect` are unaffected. Safety state is checked
    /// first so Yield and Stop keep their own error codes.
    ///
    /// `start` / `end` are the actual pointer injection points; the element under each must be
    /// the bound element (and drop target).
    /// Returns the bound identity and query when `expect` was sent, `nil` for unreviewed input.
    @discardableResult
    private func verifyExpectedTarget(
        _ params: [String: JSONValue], start: CGPoint? = nil, end: CGPoint? = nil
    ) throws -> (identity: NativeIdentity, query: TargetQuery)? {
        guard let raw = params["expect"] else { return nil }
        guard input.safetyState == .ready else {
            let code = input.safetyState == .yielded ? RPCErrorCode.yielded : RPCErrorCode.stopped
            throw RPCError(code: code, message: "Cannot act while safety state is \(input.safetyState.rawValue).")
        }
        let expectation = try TargetGuard.decode(raw)
        guard let token = expectation.target.token,
              let bound = targetBindings.identity(token: token, query: expectation.query) else {
            throw RPCError(code: RPCErrorCode.targetUnverified, message: "The approval is not bound to a live target.")
        }
        let observed: TargetObservation
        let now: NativeIdentity
        do {
            (observed, now) = try accessibility.observeTarget(expectation.query)
        } catch let error as RPCError {
            throw RPCError(code: RPCErrorCode.targetUnverified, message: error.message)
        }
        if let reason = TargetGuard.mismatch(expected: expectation.target, observed: observed)
            ?? TargetGuard.nativeMismatch(bound: bound, now: now, query: expectation.query)
            ?? TargetGuard.injectionMismatch(
                bound: bound,
                start: start.map { accessibility.nativeHit(x: $0.x, y: $0.y) },
                end: end.map { accessibility.nativeHit(x: $0.x, y: $0.y) }
            ) {
            throw RPCError(code: RPCErrorCode.targetChanged, message: reason)
        }
        return (bound, expectation.query)
    }

    // MARK: - JSON-RPC Dispatch

    private func handleRequest(_ request: RPCRequest, context: RPCClientContext) async -> RPCResponse {
        let params = request.params ?? [:]

        do {
            switch request.method {
            case "voice.confirm", "voice.check_approval":
                let outcome = await voice.confirm(request, owner: context.clientID, core: self)
                if request.method == "voice.check_approval" || params.bool("details") == true {
                    return .success(id: request.id, result: .string(outcome))
                }
                return .success(id: request.id, result: .bool(outcome == "approved"))
            case "voice.request_permission":
                let granted = await AVCaptureDevice.requestAccess(for: .audio)
                return .success(id: request.id, result: .bool(granted))
            case let method where method.hasPrefix("voice."):
                let result = try await voice.handle(request, owner: context.clientID, core: self)
                return .success(id: request.id, result: result)
            case "health":
                let (mode, count) = await MainActor.run {
                    (overlay.currentMode().rawValue, overlay.activeAnnotationCount())
                }
                let result: JSONValue = .object([
                    "version": .string(Self.version),
                    "pid": .int(Int(ProcessInfo.processInfo.processIdentifier)),
                    "socketPath": .string(socketPath),
                    "safetyState": .string(input.safetyState.rawValue),
                    "eventTapActive": .bool(input.isEventTapActive),
                    "isStreaming": .bool(capture.isStreaming()),
                    "overlayMode": .string(mode),
                    "annotationCount": .int(count),
                    "permissions": .object([
                        "screenRecording": .bool(CaptureManager.hasScreenRecordingPermission()),
                        "accessibility": .bool(AccessibilityInspector.hasAccessibilityPermission()),
                    ]),
                ])
                return .success(id: request.id, result: result)

            case "permissions.status":
                let result: JSONValue = .object([
                    "screenRecording": .bool(CaptureManager.hasScreenRecordingPermission()),
                    "accessibility": .bool(AccessibilityInspector.hasAccessibilityPermission()),
                    "eventTapActive": .bool(input.isEventTapActive),
                ])
                return .success(id: request.id, result: result)

            case "permissions.request_screen_recording":
                let granted = CaptureManager.requestScreenRecordingPermission()
                return .success(id: request.id, result: .object([
                    "screenRecording": .bool(granted),
                ]))

            // MARK: Events
            case "events.subscribe":
                context.setStreamSubscribed(true)
                return .success(id: request.id, result: .object(["subscribed": .bool(true)]))

            case "events.unsubscribe":
                context.setStreamSubscribed(false)
                return .success(id: request.id, result: .object(["subscribed": .bool(false)]))

            // MARK: Capture
            case "capture.displays":
                let displays = try await capture.listDisplays()
                return .success(id: request.id, result: try JSONValue.fromEncodable(displays))

            case "capture.configure":
                let updated = capture.updateConfig { cfg in
                    if let did = params.int("displayID") { cfg.displayID = UInt32(did) }
                    if params["displayID"] == .null { cfg.displayID = nil }
                    if let maxDim = params.int("maxDimension"), maxDim >= 160 { cfg.maxDimension = maxDim }
                    if let q = params.double("jpegQuality") { cfg.jpegQuality = min(max(q, 0.1), 1.0) }
                    if let fps = params.double("fps") { cfg.fps = min(max(fps, 0.2), 30.0) }
                    if let thresh = params.int("dhashThreshold"), thresh >= 0 { cfg.dhashThreshold = thresh }
                    if let excluded = params.stringArray("excludedBundleIDs") { cfg.excludedBundleIDs = excluded }
                    if let cursor = params.bool("showsCursor") { cfg.showsCursor = cursor }
                }
                return .success(id: request.id, result: try JSONValue.fromEncodable(updated))

            case "capture.snapshot":
                let includeImage = params.bool("includeImage") ?? true
                let frame = try await capture.captureSnapshot(includeImage: includeImage)
                return .success(id: request.id, result: try JSONValue.fromEncodable(frame))

            case "capture.start_stream":
                let autoSubscribe = params.bool("subscribe") ?? true
                if autoSubscribe {
                    context.setStreamSubscribed(true)
                }
                let geometry = try await capture.startStream(
                    onFrame: { [weak self] frame in
                        guard let self, let encoded = try? JSONValue.fromEncodable(frame) else { return }
                        self.server?.broadcastEvent(
                            RPCEvent(event: "capture.frame", data: encoded),
                            streamSubscribersOnly: true
                        )
                    },
                    onError: { [weak self] message in
                        self?.server?.broadcastEvent(
                            RPCEvent(event: "capture.error", data: .object(["message": .string(message)]))
                        )
                    }
                )
                return .success(id: request.id, result: .object([
                    "streaming": .bool(true),
                    "geometry": try JSONValue.fromEncodable(geometry),
                ]))

            case "capture.stop_stream":
                await capture.stopStream()
                return .success(id: request.id, result: .object(["streaming": .bool(false)]))

            // MARK: Accessibility
            case "ax.snapshot":
                let maxDepth = params.int("maxDepth") ?? 14
                let maxElements = params.int("maxElements") ?? 250
                let enableElectron = params.bool("enableElectronA11y") ?? true
                let snapshot = try accessibility.snapshotFrontmost(
                    maxDepth: maxDepth,
                    maxElements: maxElements,
                    enableElectronA11y: enableElectron
                )
                return .success(id: request.id, result: try JSONValue.fromEncodable(snapshot))

            case "ax.element_at":
                guard let x = params.double("x"), let y = params.double("y") else {
                    throw RPCError(code: RPCErrorCode.invalidParams, message: "ax.element_at requires numeric x and y.")
                }
                if let elem = try accessibility.elementAt(x: x, y: y) {
                    return .success(id: request.id, result: try JSONValue.fromEncodable(elem))
                } else {
                    return .success(id: request.id, result: .null)
                }

            case "ax.target":
                let query = TargetQuery(
                    x: params.double("x"), y: params.double("y"), id: params.int("id"),
                    toX: params.double("toX"), toY: params.double("toY"),
                    pointer: params.bool("pointer"), keyboard: params.bool("keyboard")
                )
                let (observed, identity) = try accessibility.observeTarget(query)
                guard params.bool("bind") == true else {
                    return .success(id: request.id, result: try JSONValue.fromEncodable(observed))
                }
                if let refusal = TargetGuard.bindingRefusal(query: query, identity: identity) {
                    throw RPCError(code: RPCErrorCode.targetUnverified, message: refusal)
                }
                if let earlier = params.string("sameAs") {
                    // A second approval for the same action (voice task, then risky step) must
                    // cover the target the first one reviewed, not whatever is in front now.
                    guard let original = targetBindings.identity(token: earlier, query: query) else {
                        throw RPCError(code: RPCErrorCode.targetUnverified, message: "The earlier approval is no longer bound.")
                    }
                    if let reason = TargetGuard.continuityMismatch(original: original, now: identity, query: query) {
                        throw RPCError(code: RPCErrorCode.targetChanged, message: reason)
                    }
                }
                let token = targetBindings.bind(query: query, identity: identity)
                return .success(id: request.id, result: try JSONValue.fromEncodable(observed.withToken(token)))

            case "ax.press":
                let verified = try verifyExpectedTarget(params)
                guard input.safetyState == .ready else {
                    let code = input.safetyState == .yielded ? RPCErrorCode.yielded : RPCErrorCode.stopped
                    throw RPCError(code: code, message: "Cannot press AX element while safety state is \(input.safetyState.rawValue).")
                }
                guard let elemId = params.int("id") else {
                    throw RPCError(code: RPCErrorCode.invalidParams, message: "ax.press requires integer id.")
                }
                if let verified {
                    // Reviewed: press the verified native element, not a fresh cache entry.
                    let ref = try TargetGuard.pressReference(query: verified.query, id: elemId, bound: verified.identity)
                    try accessibility.press(ref, id: elemId)
                } else {
                    try accessibility.pressElement(id: elemId)
                }
                return .success(id: request.id, result: .object(["pressed": .int(elemId)]))

            // MARK: App Launching
            case "app.open":
                guard input.safetyState == .ready else {
                    let code = input.safetyState == .yielded ? RPCErrorCode.yielded : RPCErrorCode.stopped
                    throw RPCError(code: code, message: "Cannot open application while safety state is \(input.safetyState.rawValue).")
                }
                guard let appName = (params.string("name") ?? params.string("app"))?.trimmingCharacters(in: .whitespacesAndNewlines),
                      !appName.isEmpty
                else {
                    throw RPCError(code: RPCErrorCode.invalidParams, message: "app.open requires non-empty string 'name'.")
                }
                let opened = try await AppLauncher.openAndActivate(name: appName)
                return .success(id: request.id, result: try JSONValue.fromEncodable(opened))

            case "app.activate":
                guard input.safetyState == .ready else {
                    let code = input.safetyState == .yielded ? RPCErrorCode.yielded : RPCErrorCode.stopped
                    throw RPCError(code: code, message: "Cannot activate application while safety state is \(input.safetyState.rawValue).")
                }
                guard let pid = params.int("pid"),
                      let app = NSRunningApplication(processIdentifier: pid_t(pid)) else {
                    throw RPCError(code: RPCErrorCode.invalidParams, message: "app.activate requires the pid of a running application.")
                }
                let activated = app.activate()
                return .success(id: request.id, result: .object(["activated": .bool(activated)]))

            // MARK: Input
            case "input.move":
                guard let x = params.double("x"), let y = params.double("y") else {
                    throw RPCError(code: RPCErrorCode.invalidParams, message: "input.move requires numeric x and y.")
                }
                try input.move(x: x, y: y)
                return .success(id: request.id, result: .object(["x": .double(x), "y": .double(y)]))

            case "input.click":
                guard let x = params.double("x"), let y = params.double("y") else {
                    throw RPCError(code: RPCErrorCode.invalidParams, message: "input.click requires numeric x and y.")
                }
                let buttonStr = params.string("button") ?? "left"
                guard let button = MouseButtonKind(rawValue: buttonStr.lowercased()) else {
                    throw RPCError(code: RPCErrorCode.invalidParams, message: "Invalid button '\(buttonStr)'. Expected left, right, or center.")
                }
                let clicks = params.int("clicks") ?? 1
                let modifiers = params.stringArray("modifiers") ?? []
                let showReticle = params.bool("showReticle") ?? true

                if showReticle {
                    await MainActor.run {
                        overlay.flashReticle(x: x, y: y)
                    }
                }
                // Last check after the reticle await, immediately before injection.
                try verifyExpectedTarget(params, start: CGPoint(x: x, y: y))
                try input.click(x: x, y: y, button: button, clicks: clicks, modifiers: modifiers)
                return .success(id: request.id, result: .object([
                    "x": .double(x),
                    "y": .double(y),
                    "button": .string(button.rawValue),
                    "clicks": .int(clicks),
                ]))

            case "input.drag":
                guard let fx = params.double("fromX"),
                      let fy = params.double("fromY"),
                      let tx = params.double("toX"),
                      let ty = params.double("toY")
                else {
                    throw RPCError(code: RPCErrorCode.invalidParams, message: "input.drag requires fromX, fromY, toX, toY.")
                }
                let durationMs = params.int("durationMs") ?? 250
                let buttonStr = params.string("button") ?? "left"
                let button = MouseButtonKind(rawValue: buttonStr.lowercased()) ?? .left
                try verifyExpectedTarget(params, start: CGPoint(x: fx, y: fy), end: CGPoint(x: tx, y: ty))
                try input.drag(fromX: fx, fromY: fy, toX: tx, toY: ty, durationMs: durationMs, button: button)
                return .success(id: request.id, result: .object(["ok": .bool(true)]))

            case "input.scroll":
                let x = params.double("x")
                let y = params.double("y")
                let dx = params.int("deltaX") ?? 0
                let dy = params.int("deltaY") ?? 0
                if params["expect"] != nil {
                    // Scrolling lands under the pointer when no point is given.
                    let point = x.flatMap { x in y.map { CGPoint(x: x, y: $0) } } ?? AccessibilityInspector.pointerLocation()
                    guard let point else {
                        throw RPCError(code: RPCErrorCode.targetUnverified, message: "The pointer location is unknown.")
                    }
                    try verifyExpectedTarget(params, start: point)
                }
                try input.scroll(x: x, y: y, deltaX: dx, deltaY: dy)
                return .success(id: request.id, result: .object(["deltaX": .int(dx), "deltaY": .int(dy)]))

            case "input.type":
                guard let text = params.string("text") else {
                    throw RPCError(code: RPCErrorCode.invalidParams, message: "input.type requires string 'text'.")
                }
                let delayMs = params.int("delayMs") ?? 8
                try verifyExpectedTarget(params)
                try input.typeText(text, delayMs: delayMs)
                return .success(id: request.id, result: .object(["length": .int(text.count)]))

            case "input.key":
                guard let key = params.string("key") else {
                    throw RPCError(code: RPCErrorCode.invalidParams, message: "input.key requires string 'key'.")
                }
                let modifiers = params.stringArray("modifiers") ?? []
                try verifyExpectedTarget(params)
                try input.pressKey(key: key, modifiers: modifiers)
                return .success(id: request.id, result: .object(["key": .string(key)]))

            // MARK: Overlay / Annotations
            case "overlay.mode":
                guard let modeStr = params.string("mode"),
                      let mode = OverlayMode(rawValue: modeStr.lowercased())
                else {
                    throw RPCError(
                        code: RPCErrorCode.invalidParams,
                        message: "overlay.mode requires mode: idle, active, coaching, yielded, or stopped."
                    )
                }
                let message = params.string("message")
                await MainActor.run {
                    overlay.setMode(mode, message: message)
                }
                return .success(id: request.id, result: .object(["mode": .string(mode.rawValue)]))

            case "overlay.annotate":
                guard let typeStr = params.string("type"),
                      let kind = AnnotationKind(rawValue: typeStr.lowercased())
                else {
                    throw RPCError(
                        code: RPCErrorCode.invalidParams,
                        message: "overlay.annotate requires type: circle, highlight, arrow, label, or reticle."
                    )
                }
                let item = AnnotationItem(
                    id: params.string("id") ?? UUID().uuidString,
                    type: kind,
                    x: params.double("x"),
                    y: params.double("y"),
                    width: params.double("width"),
                    height: params.double("height"),
                    radius: params.double("radius"),
                    fromX: params.double("fromX"),
                    fromY: params.double("fromY"),
                    toX: params.double("toX"),
                    toY: params.double("toY"),
                    text: params.string("text"),
                    color: params.string("color"),
                    ttlMs: params.int("ttlMs")
                )
                await MainActor.run {
                    overlay.addAnnotation(item)
                }
                return .success(id: request.id, result: .object(["id": .string(item.id)]))

            case "overlay.clear":
                let specificId = params.string("id")
                await MainActor.run {
                    if let specificId {
                        overlay.removeAnnotation(id: specificId)
                    } else {
                        overlay.clearAnnotations()
                    }
                }
                return .success(id: request.id, result: .object(["cleared": .bool(true)]))

            // MARK: Safety
            case "safety.status":
                let cfg = input.takeoverConfig
                return .success(id: request.id, result: .object([
                    "state": .string(input.safetyState.rawValue),
                    "eventTapActive": .bool(input.isEventTapActive),
                    "config": try JSONValue.fromEncodable(cfg),
                ]))

            case "safety.configure":
                let updated = input.updateConfig { cfg in
                    if let px = params.double("mouseYieldThresholdPx"), px > 0 {
                        cfg.mouseYieldThresholdPx = px
                    }
                    if let win = params.double("mouseWindowSeconds"), win > 0 {
                        cfg.mouseWindowSeconds = win
                    }
                    if let esc = params.double("doubleEscapeWindowSeconds"), esc > 0 {
                        cfg.doubleEscapeWindowSeconds = esc
                    }
                }
                return .success(id: request.id, result: try JSONValue.fromEncodable(updated))

            case "safety.resume":
                _ = input.resume()
                // Attempt to arm the event tap if permissions were granted after startup.
                let tapActive = await MainActor.run {
                    input.startEventTap()
                }
                return .success(id: request.id, result: .object([
                    "state": .string(input.safetyState.rawValue),
                    "eventTapActive": .bool(tapActive),
                ]))

            case "safety.stop":
                let reason = params.string("reason") ?? "rpc_stop"
                _ = input.hardStop(reason: reason)
                return .success(id: request.id, result: .object([
                    "state": .string(input.safetyState.rawValue),
                ]))

            case "shutdown":
                let trigger = onShutdown
                Task { @MainActor in
                    try? await Task.sleep(for: .milliseconds(50))
                    trigger()
                }
                return .success(id: request.id, result: .object(["shuttingDown": .bool(true)]))

            default:
                return .failure(
                    id: request.id,
                    code: RPCErrorCode.unknownMethod,
                    message: "Unknown RPC method: \(request.method)"
                )
            }
        } catch let rpcError as RPCError {
            return .failure(id: request.id, error: rpcError)
        } catch {
            return .failure(
                id: request.id,
                code: RPCErrorCode.internalError,
                message: error.localizedDescription
            )
        }
    }
}
