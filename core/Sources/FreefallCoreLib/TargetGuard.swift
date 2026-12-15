import Foundation

// MARK: - Stale-target protection (Phase III-B)
//
// A confirmed action is reviewed against what was on screen when the HUD appeared.
// Python observes the target with `ax.target` before asking for approval and sends
// the observation back as `expect` with the action. Swift re-observes immediately
// before injecting input and refuses the action if the app, window or document,
// focused control or target element changed in the meantime.
//
// Everything in this file is pure so the comparison rules are unit-testable without
// Accessibility permission. Live observation lives in `AccessibilityInspector.observeTarget`.

/// One UI element as seen for target verification (not part of the `ax.snapshot` cache).
public struct TargetElement: Sendable, Codable, Equatable {
    public let pid: Int32?
    public let role: String
    public let label: String?
    public let frame: AXRect

    public init(pid: Int32?, role: String, label: String?, frame: AXRect) {
        self.pid = pid
        self.role = role
        self.label = label
        self.frame = frame
    }
}

/// The frontmost app, its focused window, its focused control and the action's target.
public struct TargetObservation: Sendable, Codable, Equatable {
    public let pid: Int32
    public let bundleId: String?
    public let windowTitle: String?
    public let windowFrame: AXRect?
    public let focused: TargetElement?
    public let element: TargetElement?

    public init(
        pid: Int32,
        bundleId: String?,
        windowTitle: String?,
        windowFrame: AXRect?,
        focused: TargetElement?,
        element: TargetElement?
    ) {
        self.pid = pid
        self.bundleId = bundleId
        self.windowTitle = windowTitle
        self.windowFrame = windowFrame
        self.focused = focused
        self.element = element
    }
}

/// Which element `ax.target` should resolve: a point, a cached `ax.snapshot` id, or neither
/// (app, window and focus only — used for keyboard actions).
public struct TargetQuery: Sendable, Codable, Equatable {
    public let x: Double?
    public let y: Double?
    public let id: Int?

    public init(x: Double? = nil, y: Double? = nil, id: Int? = nil) {
        self.x = x
        self.y = y
        self.id = id
    }
}

/// What an approved action expects to find when it is dispatched.
public struct TargetExpectation: Sendable, Codable, Equatable {
    public let query: TargetQuery
    public let target: TargetObservation

    public init(query: TargetQuery, target: TargetObservation) {
        self.query = query
        self.target = target
    }
}

public enum TargetGuard {
    /// Frames may shift by sub-point rounding between AX reads; anything larger counts as a change.
    public static let frameTolerance = 4.0

    /// Returns a human-readable reason when `observed` is not the target the user approved, or nil.
    ///
    /// Comparison is deliberately strict: a missing value on one side and a present value on the
    /// other is a change, so an unreadable target can never be mistaken for the approved one.
    public static func mismatch(expected: TargetObservation, observed: TargetObservation) -> String? {
        if expected.pid != observed.pid || expected.bundleId != observed.bundleId {
            return "The frontmost app changed."
        }
        if expected.windowTitle != observed.windowTitle || !sameFrame(expected.windowFrame, observed.windowFrame) {
            return "The window or document changed."
        }
        if !sameElement(expected.focused, observed.focused) {
            return "The focused control changed."
        }
        if !sameElement(expected.element, observed.element) {
            return "The target element changed."
        }
        return nil
    }

    static func sameElement(_ a: TargetElement?, _ b: TargetElement?) -> Bool {
        switch (a, b) {
        case (nil, nil):
            return true
        case let (a?, b?):
            return a.pid == b.pid && a.role == b.role && a.label == b.label && sameFrame(a.frame, b.frame)
        default:
            return false
        }
    }

    static func sameFrame(_ a: AXRect?, _ b: AXRect?) -> Bool {
        switch (a, b) {
        case (nil, nil):
            return true
        case let (a?, b?):
            return abs(a.x - b.x) <= frameTolerance && abs(a.y - b.y) <= frameTolerance
                && abs(a.width - b.width) <= frameTolerance && abs(a.height - b.height) <= frameTolerance
        default:
            return false
        }
    }

    /// Decodes the `expect` parameter of an input RPC.
    public static func decode(_ value: JSONValue) throws -> TargetExpectation {
        do {
            let data = try JSONEncoder().encode(value)
            return try JSONDecoder().decode(TargetExpectation.self, from: data)
        } catch {
            throw RPCError(code: RPCErrorCode.invalidParams, message: "Invalid 'expect' target: \(error.localizedDescription)")
        }
    }
}
