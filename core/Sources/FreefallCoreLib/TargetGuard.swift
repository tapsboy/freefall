import Foundation
import os

// MARK: - Stale-target protection (Phase III-B)
//
// A confirmed action is reviewed against what was on screen when the HUD appeared.
// Python calls `ax.target` (with `bind: true`) before asking for approval. Swift answers with a
// description of the target for Python *and* keeps a native identity (live AX references, the
// window's document, a digest of the focused value and the selection) under a short-lived token.
// Native identity never crosses IPC.
//
// The action is sent back with `expect`. Immediately before injecting, Swift re-observes the
// target, compares both the description and the native identity, and hit-tests the actual
// injection point(s) against the bound element. Any mismatch, missing evidence or expired token
// refuses the action.
//
// Everything here except `NativeRef` equality is pure and unit-testable without Accessibility
// permission. Live observation lives in `AccessibilityInspector.observeTarget`.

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

/// The frontmost app, its focused window and control, and the action's target(s).
/// `token` is set when the observation was bound with `bind: true`.
public struct TargetObservation: Sendable, Codable, Equatable {
    public let pid: Int32
    public let bundleId: String?
    public let windowTitle: String?
    public let windowFrame: AXRect?
    public let focused: TargetElement?
    public let element: TargetElement?
    public let drop: TargetElement?
    public let token: String?

    public init(
        pid: Int32,
        bundleId: String?,
        windowTitle: String?,
        windowFrame: AXRect?,
        focused: TargetElement?,
        element: TargetElement?,
        drop: TargetElement? = nil,
        token: String? = nil
    ) {
        self.pid = pid
        self.bundleId = bundleId
        self.windowTitle = windowTitle
        self.windowFrame = windowFrame
        self.focused = focused
        self.element = element
        self.drop = drop
        self.token = token
    }

    func withToken(_ token: String) -> TargetObservation {
        TargetObservation(pid: pid, bundleId: bundleId, windowTitle: windowTitle, windowFrame: windowFrame,
                          focused: focused, element: element, drop: drop, token: token)
    }
}

/// What `ax.target` resolves.
/// * `x`/`y`: the element under a point (click, drag start, scroll at a point).
/// * `id`: a cached `ax.snapshot` element (`ax.press` and its click fallback).
/// * `toX`/`toY`: the drop target of a drag.
/// * `pointer`: the element under the current pointer (scroll without coordinates).
/// * `keyboard`: keyboard input; requires a focused control as positive evidence.
public struct TargetQuery: Sendable, Codable, Equatable {
    public let x: Double?
    public let y: Double?
    public let id: Int?
    public let toX: Double?
    public let toY: Double?
    public let pointer: Bool?
    public let keyboard: Bool?

    public init(
        x: Double? = nil, y: Double? = nil, id: Int? = nil, toX: Double? = nil, toY: Double? = nil,
        pointer: Bool? = nil, keyboard: Bool? = nil
    ) {
        self.x = x
        self.y = y
        self.id = id
        self.toX = toX
        self.toY = toY
        self.pointer = pointer
        self.keyboard = keyboard
    }

    var isKeyboard: Bool { keyboard == true }
    var hasElement: Bool { id != nil || (x != nil && y != nil) || pointer == true }
    var hasDrop: Bool { toX != nil && toY != nil }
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

// MARK: - Native identity (Swift-only)

/// A live AX reference (or any CF object in tests) compared with `CFEqual`.
public struct NativeRef: @unchecked Sendable, Equatable {
    let object: CFTypeRef

    public init(_ object: CFTypeRef) {
        self.object = object
    }

    public static func == (a: NativeRef, b: NativeRef) -> Bool {
        CFEqual(a.object, b.object)
    }
}

/// Identity of the reviewed target. Holds live references and a value digest, so it stays in
/// Swift memory and is never encoded.
public struct NativeIdentity: Sendable, Equatable {
    public var window: NativeRef?
    public var document: String?
    public var focused: NativeRef?
    /// Digest of the focused control's value: distinguishes documents shown in a reused editor.
    public var focusedValueDigest: Int?
    /// Selected rows or children of the focused control: distinguishes the selected document in a list.
    public var selection: [NativeRef]?
    public var element: NativeRef?
    public var drop: NativeRef?

    public init(
        window: NativeRef? = nil, document: String? = nil, focused: NativeRef? = nil,
        focusedValueDigest: Int? = nil, selection: [NativeRef]? = nil,
        element: NativeRef? = nil, drop: NativeRef? = nil
    ) {
        self.window = window
        self.document = document
        self.focused = focused
        self.focusedValueDigest = focusedValueDigest
        self.selection = selection
        self.element = element
        self.drop = drop
    }
}

public enum TargetGuard {
    /// Frames may shift by sub-point rounding between AX reads; anything larger counts as a change.
    public static let frameTolerance = 4.0
    /// Long enough for a 12 s physical approval plus a terminal confirmation; short enough to stay fresh.
    public static let bindingLifetime: Duration = .seconds(60)

    /// Positive evidence required before a target may be bound at all.
    public static func bindingRefusal(query: TargetQuery, identity: NativeIdentity) -> String? {
        if identity.window == nil {
            return "No focused window, so the target is ambiguous."
        }
        if query.isKeyboard && identity.focused == nil {
            return "No focused control is known to receive keyboard input."
        }
        if query.hasElement && identity.element == nil {
            return "The target element could not be identified."
        }
        if query.hasDrop && identity.drop == nil {
            return "The drop target could not be identified."
        }
        return nil
    }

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
        if !sameElement(expected.drop, observed.drop) {
            return "The drop target changed."
        }
        return nil
    }

    /// Compares native identities. Identical-looking windows, a document swapped into a reused
    /// editor, or a different selection all differ here even when descriptions match.
    public static func nativeMismatch(bound: NativeIdentity, now: NativeIdentity, query: TargetQuery) -> String? {
        if let refusal = bindingRefusal(query: query, identity: now) {
            return refusal
        }
        if bound.window != now.window {
            return "A different window is in front."
        }
        if bound.document != now.document {
            return "The document changed."
        }
        if bound.focused != now.focused {
            return "The focused control changed."
        }
        if bound.focusedValueDigest != now.focusedValueDigest || bound.selection != now.selection {
            return "The document or selection changed."
        }
        if bound.element != now.element {
            return "The target element changed."
        }
        if bound.drop != now.drop {
            return "The drop target changed."
        }
        return nil
    }

    /// Continuity across two approvals of one action: the new binding must be the same native
    /// target (window, document, focus, value, selection, element) as the earlier one.
    public static func continuityMismatch(original: NativeIdentity, now: NativeIdentity, query: TargetQuery) -> String? {
        nativeMismatch(bound: original, now: now, query: query).map { "Changed since the task was approved: \($0)" }
    }

    /// An approved `ax.press` acts on the bound native element, never on a second lookup in the
    /// shared id cache, which another `ax.snapshot` may have replaced after verification.
    public static func pressReference(query: TargetQuery, id: Int, bound: NativeIdentity) throws -> NativeRef {
        guard query.id == id else {
            throw RPCError(code: RPCErrorCode.targetChanged, message: "The pressed element is not the approved element.")
        }
        guard let element = bound.element else {
            throw RPCError(code: RPCErrorCode.targetUnverified, message: "The approved element could not be identified.")
        }
        return element
    }

    /// Initial task approval (`voice.confirm`): besides the pid, window and control references,
    /// the document, the focused value and the selection must stay the same during review, so a
    /// reused editor cannot carry an approval to another document.
    public static func reviewMismatch(start: NativeIdentity?, now: NativeIdentity?) -> String? {
        guard start?.document == now?.document,
              start?.focusedValueDigest == now?.focusedValueDigest,
              start?.selection == now?.selection else {
            return "The document or selection changed during review. Approval cancelled."
        }
        return nil
    }

    /// The element actually under each injection point must be the bound one. Catches an AXPress
    /// fallback click landing on whatever replaced the cached element, and both drag endpoints.
    public static func injectionMismatch(bound: NativeIdentity, start: NativeRef??, end: NativeRef?? = nil) -> String? {
        if let start {
            guard let hit = start, hit == bound.element else {
                return "The element at the input point is not the approved element."
            }
        }
        if let end {
            guard let hit = end, hit == bound.drop else {
                return "The element at the drop point is not the approved drop target."
            }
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

// MARK: - Bindings

/// Short-lived registry of native identities, keyed by an unguessable token.
public final class TargetBindings: @unchecked Sendable {
    private struct Entry {
        let query: TargetQuery
        let identity: NativeIdentity
        let expires: ContinuousClock.Instant
    }

    private let lock = OSAllocatedUnfairLock(initialState: [String: Entry]())
    private let now: @Sendable () -> ContinuousClock.Instant

    public init(now: @escaping @Sendable () -> ContinuousClock.Instant = { ContinuousClock.now }) {
        self.now = now
    }

    public func bind(query: TargetQuery, identity: NativeIdentity) -> String {
        let token = UUID().uuidString
        let instant = now()
        lock.withLock { entries in
            entries = entries.filter { $0.value.expires > instant }
            entries[token] = Entry(query: query, identity: identity, expires: instant + TargetGuard.bindingLifetime)
        }
        return token
    }

    /// The bound identity, only if the token is live and was bound for exactly this query.
    public func identity(token: String, query: TargetQuery) -> NativeIdentity? {
        let instant = now()
        return lock.withLock { entries in
            guard let entry = entries[token], entry.expires > instant, entry.query == query else { return nil }
            return entry.identity
        }
    }

    public func removeAll() {
        lock.withLock { $0.removeAll() }
    }
}
