import Foundation

/// Magic value stamped into `kCGEventSourceUserData` (`"FREE"` in ASCII) on every
/// synthetic `CGEvent` emitted by `freefall-core`. Any event carrying this tag is
/// ignored by the physical HID takeover monitor.
public let kFreefallEventUserData: Int64 = 0x46524545

/// Two-state human takeover safety model enforced natively in `freefall-core`.
public enum SafetyState: String, Sendable, Codable, Equatable {
    /// Agent is allowed to inject synthetic mouse/keyboard events.
    case ready
    /// Soft pause: physical mouse move/click detected. Synthetic input is blocked,
    /// while screen capture stays active so the agent stays aware.
    case yielded
    /// Hard stop: double-Esc or explicit stop triggered. Synthetic input is blocked
    /// and annotations are cleared.
    case stopped
}

/// Configurable thresholds for the human takeover detector.
public struct TakeoverConfig: Sendable, Codable, Equatable {
    /// Cumulative logical pixel delta within `mouseWindowSeconds` required to trigger `yielded`.
    public var mouseYieldThresholdPx: Double
    /// Sliding accumulation window (seconds) for physical mouse movement.
    public var mouseWindowSeconds: Double
    /// Maximum interval (seconds) between two physical Escape keydowns to trigger `stopped`.
    public var doubleEscapeWindowSeconds: Double

    public init(
        mouseYieldThresholdPx: Double = 20.0,
        mouseWindowSeconds: Double = 0.25,
        doubleEscapeWindowSeconds: Double = 0.40
    ) {
        self.mouseYieldThresholdPx = mouseYieldThresholdPx
        self.mouseWindowSeconds = mouseWindowSeconds
        self.doubleEscapeWindowSeconds = doubleEscapeWindowSeconds
    }
}

/// Normalized HID event fed from `CGEventTap` (or unit tests) into `TakeoverStateMachine`.
public enum TakeoverEvent: Sendable, Equatable {
    case mouseMoved(dx: Double, dy: Double, timestamp: Double, userData: Int64)
    case mouseButtonDown(timestamp: Double, userData: Int64)
    case escapeKeyDown(isRepeat: Bool, timestamp: Double, userData: Int64)
}

/// Transition emitted whenever `SafetyState` changes (or a hard stop requests clearing annotations).
public struct TakeoverTransition: Sendable, Equatable {
    public let state: SafetyState
    public let reason: String
    public let shouldClearAnnotations: Bool
    public let timestamp: Double

    public init(
        state: SafetyState,
        reason: String,
        shouldClearAnnotations: Bool,
        timestamp: Double
    ) {
        self.state = state
        self.reason = reason
        self.shouldClearAnnotations = shouldClearAnnotations
        self.timestamp = timestamp
    }
}

/// Pure, deterministic state machine governing `ready` / `yielded` / `stopped`.
/// Isolated from `CGEventTap` so every edge case can be exhaustively unit-tested.
public struct TakeoverStateMachine: Sendable {
    public private(set) var state: SafetyState = .ready
    public var config: TakeoverConfig

    private var mouseWindowStart: Double?
    private var accumulatedMouseDistance: Double = 0.0
    private var lastEscapeTimestamp: Double?

    public init(config: TakeoverConfig = TakeoverConfig()) {
        self.config = config
    }

    public var canInjectInput: Bool {
        state == .ready
    }

    /// Processes a raw HID event. Returns a `TakeoverTransition` if a state change or
    /// hard-stop signal occurred; returns `nil` if the event was synthetic or below threshold.
    public mutating func process(_ event: TakeoverEvent) -> TakeoverTransition? {
        switch event {
        case .mouseMoved(let dx, let dy, let timestamp, let userData):
            guard userData != kFreefallEventUserData else { return nil }
            guard state == .ready else { return nil }

            let step = hypot(dx, dy)
            guard step > 0 else { return nil }

            if let windowStart = mouseWindowStart,
               (timestamp - windowStart) <= config.mouseWindowSeconds {
                accumulatedMouseDistance += step
            } else {
                mouseWindowStart = timestamp
                accumulatedMouseDistance = step
            }

            if accumulatedMouseDistance >= config.mouseYieldThresholdPx {
                state = .yielded
                resetMouseAccumulator()
                return TakeoverTransition(
                    state: .yielded,
                    reason: "mouse_move",
                    shouldClearAnnotations: false,
                    timestamp: timestamp
                )
            }
            return nil

        case .mouseButtonDown(let timestamp, let userData):
            guard userData != kFreefallEventUserData else { return nil }
            guard state == .ready else { return nil }

            state = .yielded
            resetMouseAccumulator()
            return TakeoverTransition(
                state: .yielded,
                reason: "mouse_click",
                shouldClearAnnotations: false,
                timestamp: timestamp
            )

        case .escapeKeyDown(let isRepeat, let timestamp, let userData):
            guard userData != kFreefallEventUserData else { return nil }
            guard !isRepeat else { return nil }

            if let lastEsc = lastEscapeTimestamp,
               (timestamp - lastEsc) <= config.doubleEscapeWindowSeconds {
                lastEscapeTimestamp = nil
                resetMouseAccumulator()
                state = .stopped
                return TakeoverTransition(
                    state: .stopped,
                    reason: "double_escape",
                    shouldClearAnnotations: true,
                    timestamp: timestamp
                )
            } else {
                lastEscapeTimestamp = timestamp
                return nil
            }
        }
    }

    /// Explicitly resumes agent input control (e.g., after user approves or starts a new task).
    public mutating func resume(timestamp: Double = Date().timeIntervalSince1970) -> TakeoverTransition? {
        resetMouseAccumulator()
        lastEscapeTimestamp = nil
        guard state != .ready else { return nil }
        state = .ready
        return TakeoverTransition(
            state: .ready,
            reason: "manual_resume",
            shouldClearAnnotations: false,
            timestamp: timestamp
        )
    }

    /// Explicitly transitions to `stopped` (e.g., via IPC or HUD stop control).
    public mutating func hardStop(
        reason: String = "manual_stop",
        timestamp: Double = Date().timeIntervalSince1970
    ) -> TakeoverTransition {
        resetMouseAccumulator()
        lastEscapeTimestamp = nil
        state = .stopped
        return TakeoverTransition(
            state: .stopped,
            reason: reason,
            shouldClearAnnotations: true,
            timestamp: timestamp
        )
    }

    private mutating func resetMouseAccumulator() {
        mouseWindowStart = nil
        accumulatedMouseDistance = 0.0
    }
}
