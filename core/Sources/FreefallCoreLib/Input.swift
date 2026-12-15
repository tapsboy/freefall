import ApplicationServices
import CoreGraphics
import Foundation
import os

/// Mouse button selection for synthetic clicks.
public enum MouseButtonKind: String, Sendable, Codable {
    case left
    case right
    case center

    var cgButton: CGMouseButton {
        switch self {
        case .left: return .left
        case .right: return .right
        case .center: return .center
        }
    }

    var downType: CGEventType {
        switch self {
        case .left: return .leftMouseDown
        case .right: return .rightMouseDown
        case .center: return .otherMouseDown
        }
    }

    var upType: CGEventType {
        switch self {
        case .left: return .leftMouseUp
        case .right: return .rightMouseUp
        case .center: return .otherMouseUp
        }
    }

    var dragType: CGEventType {
        switch self {
        case .left: return .leftMouseDragged
        case .right: return .rightMouseDragged
        case .center: return .otherMouseDragged
        }
    }
}

/// Manages tagged synthetic `CGEvent` injection and the passive HID `CGEventTap`
/// enforcing the two-state human takeover safety model (`YIELDED` / `STOPPED`).
public final class InputController: @unchecked Sendable {
    private struct UncheckedBox<T>: @unchecked Sendable {
        let value: T
    }

    private struct TapState: @unchecked Sendable {
        var machine: TakeoverStateMachine
        var lastCursorLocation: CGPoint?
        var approval: VoiceApproval?
        var tap: CFMachPort?
        var runLoopSource: CFRunLoopSource?
        var onTransition: (@Sendable (TakeoverTransition) -> Void)?
    }

    private let lock: OSAllocatedUnfairLock<TapState>

    public init(config: TakeoverConfig = TakeoverConfig()) {
        self.lock = OSAllocatedUnfairLock(initialState: TapState(machine: TakeoverStateMachine(config: config)))
    }

    var pendingApproval: VoiceApproval? { lock.withLock { $0.approval } }

    func beginApproval() -> Bool {
        let held = CGEventSource.flagsState(.hidSystemState).contains(.maskShift)
        return lock.withLock { state in
            guard state.approval == nil, state.machine.state == .ready else { return false }
            state.approval = VoiceApproval(shiftHeld: held, start: DispatchTime.now().uptimeNanoseconds)
            return true
        }
    }

    func endApproval() { lock.withLock { $0.approval = nil } }

    public var safetyState: SafetyState {
        lock.withLock { $0.machine.state }
    }

    public var takeoverConfig: TakeoverConfig {
        lock.withLock { $0.machine.config }
    }

    public var isEventTapActive: Bool {
        lock.withLock { state in
            guard let tap = state.tap else { return false }
            return CGEvent.tapIsEnabled(tap: tap)
        }
    }

    public func setOnTransition(_ callback: @escaping @Sendable (TakeoverTransition) -> Void) {
        lock.withLock { $0.onTransition = callback }
    }

    public func updateConfig(_ transform: @Sendable (inout TakeoverConfig) -> Void) -> TakeoverConfig {
        lock.withLock { state in
            transform(&state.machine.config)
            return state.machine.config
        }
    }

    /// Installs the passive `.listenOnly` `CGEventTap` on the main RunLoop.
    /// Returns `true` if successfully armed, `false` if TCC permissions are not yet granted.
    @MainActor
    @discardableResult
    public func startEventTap() -> Bool {
        if isEventTapActive { return true }

        let eventsMask: CGEventMask =
            (1 << CGEventType.mouseMoved.rawValue)
            | (1 << CGEventType.leftMouseDragged.rawValue)
            | (1 << CGEventType.rightMouseDragged.rawValue)
            | (1 << CGEventType.otherMouseDragged.rawValue)
            | (1 << CGEventType.leftMouseDown.rawValue)
            | (1 << CGEventType.rightMouseDown.rawValue)
            | (1 << CGEventType.otherMouseDown.rawValue)
            | (1 << CGEventType.keyDown.rawValue)
            | (1 << CGEventType.flagsChanged.rawValue)

        let userInfo = Unmanaged.passUnretained(self).toOpaque()

        let callback: CGEventTapCallBack = { _, type, event, refcon in
            guard let refcon else { return Unmanaged.passUnretained(event) }
            let controller = Unmanaged<InputController>.fromOpaque(refcon).takeUnretainedValue()
            controller.handleTapEvent(type: type, event: event)
            return Unmanaged.passUnretained(event)
        }

        // Try `.listenOnly` first (uses Input Monitoring if granted). If unavailable while
        // Accessibility is granted, fall back to `.defaultTap` returning events untouched so
        // users only need Screen Recording + Accessibility permissions.
        let tap = CGEvent.tapCreate(
            tap: .cgSessionEventTap,
            place: .headInsertEventTap,
            options: .listenOnly,
            eventsOfInterest: eventsMask,
            callback: callback,
            userInfo: userInfo
        ) ?? CGEvent.tapCreate(
            tap: .cgSessionEventTap,
            place: .headInsertEventTap,
            options: .defaultTap,
            eventsOfInterest: eventsMask,
            callback: callback,
            userInfo: userInfo
        )
        guard let tap else {
            return false
        }

        let source = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, tap, 0)
        CFRunLoopAddSource(CFRunLoopGetMain(), source, .commonModes)
        CGEvent.tapEnable(tap: tap, enable: true)

        let tapBox = UncheckedBox(value: tap)
        let sourceBox = source.map { UncheckedBox(value: $0) }
        lock.withLock { state in
            state.tap = tapBox.value
            state.runLoopSource = sourceBox?.value
        }
        return true
    }

    @MainActor
    public func stopEventTap() {
        let (tapBox, sourceBox) = lock.withLock { state -> (UncheckedBox<CFMachPort>?, UncheckedBox<CFRunLoopSource>?) in
            let t = state.tap.map { UncheckedBox(value: $0) }
            let s = state.runLoopSource.map { UncheckedBox(value: $0) }
            state.approval?.cancel()
            state.tap = nil
            state.runLoopSource = nil
            return (t, s)
        }
        if let tap = tapBox?.value {
            CGEvent.tapEnable(tap: tap, enable: false)
        }
        if let source = sourceBox?.value {
            CFRunLoopRemoveSource(CFRunLoopGetMain(), source, .commonModes)
        }
    }

    @discardableResult
    public func resume() -> TakeoverTransition? {
        let (transition, callback) = lock.withLock { state -> (TakeoverTransition?, (@Sendable (TakeoverTransition) -> Void)?) in
            state.lastCursorLocation = nil
            let t = state.machine.resume()
            return (t, state.onTransition)
        }
        if let transition {
            callback?(transition)
        }
        return transition
    }

    @discardableResult
    public func hardStop(reason: String = "manual_stop") -> TakeoverTransition {
        let (transition, callback) = lock.withLock { state -> (TakeoverTransition, (@Sendable (TakeoverTransition) -> Void)?) in
            state.approval?.cancel()
            let t = state.machine.hardStop(reason: reason)
            return (t, state.onTransition)
        }
        callback?(transition)
        return transition
    }

    // MARK: - Synthetic Input Injection (Always Tagged with 0x46524545)

    private func ensureCanInject() throws {
        let current = safetyState
        switch current {
        case .ready:
            return
        case .yielded:
            throw RPCError(
                code: RPCErrorCode.yielded,
                message: "Human takeover active (YIELDED). Call safety.resume before injecting input."
            )
        case .stopped:
            throw RPCError(
                code: RPCErrorCode.stopped,
                message: "Agent hard-stopped (STOPPED). Call safety.resume before injecting input."
            )
        }
    }

    private func makeTaggedEventSource() -> CGEventSource? {
        let source = CGEventSource(stateID: .hidSystemState)
        source?.userData = kFreefallEventUserData
        return source
    }

    private func postTagged(_ event: CGEvent) {
        event.setIntegerValueField(.eventSourceUserData, value: kFreefallEventUserData)
        event.post(tap: .cghidEventTap)
    }

    public func move(x: Double, y: Double) throws {
        try ensureCanInject()
        let point = CGPoint(x: x, y: y)
        guard let source = makeTaggedEventSource(),
              let event = CGEvent(mouseEventSource: source, mouseType: .mouseMoved, mouseCursorPosition: point, mouseButton: .left)
        else {
            throw RPCError(code: RPCErrorCode.inputFailed, message: "Failed to construct CGEvent for mouse move.")
        }
        postTagged(event)
    }

    public func click(
        x: Double,
        y: Double,
        button: MouseButtonKind = .left,
        clicks: Int = 1,
        modifiers: [String] = []
    ) throws {
        try ensureCanInject()
        let point = CGPoint(x: x, y: y)
        let flags = Self.modifierFlags(from: modifiers)
        let clickCount = max(1, min(clicks, 3))
        guard let source = makeTaggedEventSource() else {
            throw RPCError(code: RPCErrorCode.inputFailed, message: "Failed to create CGEventSource.")
        }

        // Move first so hover states update cleanly.
        if let moveEvt = CGEvent(mouseEventSource: source, mouseType: .mouseMoved, mouseCursorPosition: point, mouseButton: button.cgButton) {
            if !flags.isEmpty { moveEvt.flags = flags }
            postTagged(moveEvt)
        }

        for i in 1...clickCount {
            try ensureCanInject()
            guard let down = CGEvent(mouseEventSource: source, mouseType: button.downType, mouseCursorPosition: point, mouseButton: button.cgButton),
                  let up = CGEvent(mouseEventSource: source, mouseType: button.upType, mouseCursorPosition: point, mouseButton: button.cgButton)
            else {
                throw RPCError(code: RPCErrorCode.inputFailed, message: "Failed to construct click CGEvent.")
            }
            down.setIntegerValueField(.mouseEventClickState, value: Int64(i))
            up.setIntegerValueField(.mouseEventClickState, value: Int64(i))
            if !flags.isEmpty {
                down.flags = flags
                up.flags = flags
            }
            postTagged(down)
            usleep(20_000)
            postTagged(up)
            if i < clickCount {
                usleep(45_000)
            }
        }
    }

    public func drag(
        fromX: Double,
        fromY: Double,
        toX: Double,
        toY: Double,
        durationMs: Int = 250,
        button: MouseButtonKind = .left
    ) throws {
        try ensureCanInject()
        guard let source = makeTaggedEventSource() else {
            throw RPCError(code: RPCErrorCode.inputFailed, message: "Failed to create CGEventSource.")
        }

        let start = CGPoint(x: fromX, y: fromY)
        let end = CGPoint(x: toX, y: toY)

        if let moveEvt = CGEvent(mouseEventSource: source, mouseType: .mouseMoved, mouseCursorPosition: start, mouseButton: button.cgButton) {
            postTagged(moveEvt)
        }
        guard let down = CGEvent(mouseEventSource: source, mouseType: button.downType, mouseCursorPosition: start, mouseButton: button.cgButton) else {
            throw RPCError(code: RPCErrorCode.inputFailed, message: "Failed to construct drag mouseDown.")
        }
        postTagged(down)

        let steps = max(4, min(durationMs / 16, 40))
        let sleepUs = useconds_t(max(5_000, (durationMs * 1000) / steps))

        for step in 1...steps {
            if safetyState != .ready {
                // Release cleanly so we never leave the mouse button stuck down on takeover!
                let t = Double(step) / Double(steps)
                let cur = CGPoint(x: fromX + (toX - fromX) * t, y: fromY + (toY - fromY) * t)
                if let up = CGEvent(mouseEventSource: source, mouseType: button.upType, mouseCursorPosition: cur, mouseButton: button.cgButton) {
                    postTagged(up)
                }
                try ensureCanInject()
            }
            let t = Double(step) / Double(steps)
            let cur = CGPoint(x: fromX + (toX - fromX) * t, y: fromY + (toY - fromY) * t)
            if let dragEvt = CGEvent(mouseEventSource: source, mouseType: button.dragType, mouseCursorPosition: cur, mouseButton: button.cgButton) {
                postTagged(dragEvt)
            }
            usleep(sleepUs)
        }

        if let up = CGEvent(mouseEventSource: source, mouseType: button.upType, mouseCursorPosition: end, mouseButton: button.cgButton) {
            postTagged(up)
        }
    }

    public func scroll(x: Double?, y: Double?, deltaX: Int, deltaY: Int) throws {
        try ensureCanInject()
        if let x, let y {
            try move(x: x, y: y)
            usleep(10_000)
        }
        guard let source = makeTaggedEventSource(),
              let event = CGEvent(
                  scrollWheelEvent2Source: source,
                  units: .pixel,
                  wheelCount: 2,
                  wheel1: Int32(deltaY),
                  wheel2: Int32(deltaX),
                  wheel3: 0
              )
        else {
            throw RPCError(code: RPCErrorCode.inputFailed, message: "Failed to construct scroll CGEvent.")
        }
        postTagged(event)
    }

    public func typeText(_ text: String, delayMs: Int = 8) throws {
        try ensureCanInject()
        guard let source = makeTaggedEventSource() else {
            throw RPCError(code: RPCErrorCode.inputFailed, message: "Failed to create CGEventSource.")
        }

        let sleepUs = useconds_t(max(0, min(delayMs, 200)) * 1000)
        for char in text {
            try ensureCanInject()

            // Handle newline/tab as real key events so terminals & text fields behave naturally.
            if char == "\n" {
                try pressKey(key: "return", modifiers: [])
            } else if char == "\t" {
                try pressKey(key: "tab", modifiers: [])
            } else {
                var utf16 = Array(String(char).utf16)
                guard let down = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: true),
                      let up = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: false)
                else {
                    throw RPCError(code: RPCErrorCode.inputFailed, message: "Failed to construct keyboard CGEvent.")
                }
                down.flags = []
                up.flags = []
                down.keyboardSetUnicodeString(stringLength: utf16.count, unicodeString: &utf16)
                up.keyboardSetUnicodeString(stringLength: utf16.count, unicodeString: &utf16)
                postTagged(down)
                usleep(3_000)
                postTagged(up)
            }

            if sleepUs > 0 {
                usleep(sleepUs)
            }
        }
    }

    public func pressKey(key: String, modifiers: [String] = []) throws {
        try ensureCanInject()
        guard let keyCode = Self.virtualKeyCode(for: key) else {
            throw RPCError(code: RPCErrorCode.invalidParams, message: "Unknown key name: '\(key)'")
        }
        guard let source = makeTaggedEventSource(),
              let down = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: true),
              let up = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: false)
        else {
            throw RPCError(code: RPCErrorCode.inputFailed, message: "Failed to construct key press CGEvent.")
        }

        let flags = Self.modifierFlags(from: modifiers)
        if !flags.isEmpty {
            down.flags = flags
            up.flags = flags
        }
        postTagged(down)
        usleep(15_000)
        postTagged(up)
    }

    // MARK: - EventTap Handler

    private func handleTapEvent(type: CGEventType, event: CGEvent) {
        if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
            lock.withLock { $0.approval?.cancel() }
            let tapBox = lock.withLock { $0.tap.map { UncheckedBox(value: $0) } }
            if let tap = tapBox?.value {
                CGEvent.tapEnable(tap: tap, enable: true)
            }
            return
        }

        let userData = event.getIntegerValueField(.eventSourceUserData)
        // Always ignore our own synthetic events.
        guard userData != kFreefallEventUserData else { return }

        if type == .flagsChanged {
            let key = event.getIntegerValueField(.keyboardEventKeycode)
            let flags = event.flags
            let timestamp = event.timestamp
            lock.withLock { state in
                state.approval?.receive(key: key, flags: flags, timestamp: timestamp, userData: userData)
            }
            return
        }

        // Extract primitive Sendable fields from CGEvent before entering the lock.
        let now = Date().timeIntervalSince1970
        let rawDX = event.getDoubleValueField(.mouseEventDeltaX)
        let rawDY = event.getDoubleValueField(.mouseEventDeltaY)
        let loc = event.location
        let keyCode = event.getIntegerValueField(.keyboardEventKeycode)
        let isRepeat = event.getIntegerValueField(.keyboardEventAutorepeat) != 0

        let (transition, callback) = lock.withLock { state -> (TakeoverTransition?, (@Sendable (TakeoverTransition) -> Void)?) in
            let mappedEvent: TakeoverEvent?

            switch type {
            case .mouseMoved, .leftMouseDragged, .rightMouseDragged, .otherMouseDragged:
                var dx = rawDX
                var dy = rawDY
                if dx == 0 && dy == 0, let prev = state.lastCursorLocation {
                    dx = Double(loc.x - prev.x)
                    dy = Double(loc.y - prev.y)
                }
                state.lastCursorLocation = loc
                mappedEvent = .mouseMoved(dx: dx, dy: dy, timestamp: now, userData: userData)

            case .leftMouseDown, .rightMouseDown, .otherMouseDown:
                mappedEvent = .mouseButtonDown(timestamp: now, userData: userData)

            case .keyDown:
                if keyCode == 53 { // Escape
                    mappedEvent = .escapeKeyDown(isRepeat: isRepeat, timestamp: now, userData: userData)
                } else {
                    mappedEvent = nil
                }

            default:
                mappedEvent = nil
            }

            guard let mappedEvent else { return (nil, nil) }
            let t = state.machine.process(mappedEvent)
            if t != nil { state.approval?.cancel() }
            return (t, state.onTransition)
        }

        if let transition {
            callback?(transition)
        }
    }

    // MARK: - Keycode & Modifier Tables

    public static func modifierFlags(from modifiers: [String]) -> CGEventFlags {
        var flags: CGEventFlags = []
        for raw in modifiers {
            switch raw.lowercased() {
            case "cmd", "command", "meta", "super":
                flags.insert(.maskCommand)
            case "shift":
                flags.insert(.maskShift)
            case "alt", "opt", "option":
                flags.insert(.maskAlternate)
            case "ctrl", "control":
                flags.insert(.maskControl)
            case "fn":
                flags.insert(.maskSecondaryFn)
            default:
                break
            }
        }
        return flags
    }

    public static func virtualKeyCode(for name: String) -> CGKeyCode? {
        switch name.lowercased() {
        case "a": return 0
        case "s": return 1
        case "d": return 2
        case "f": return 3
        case "h": return 4
        case "g": return 5
        case "z": return 6
        case "x": return 7
        case "c": return 8
        case "v": return 9
        case "b": return 11
        case "q": return 12
        case "w": return 13
        case "e": return 14
        case "r": return 15
        case "y": return 16
        case "t": return 17
        case "1": return 18
        case "2": return 19
        case "3": return 20
        case "4": return 21
        case "6": return 22
        case "5": return 23
        case "=", "equal": return 24
        case "9": return 25
        case "7": return 26
        case "-", "minus": return 27
        case "8": return 28
        case "0": return 29
        case "]": return 30
        case "o": return 31
        case "u": return 32
        case "[": return 33
        case "i": return 34
        case "p": return 35
        case "return", "enter": return 36
        case "l": return 37
        case "j": return 38
        case "'": return 39
        case "k": return 40
        case ";": return 41
        case "\\": return 42
        case ",": return 43
        case "/": return 44
        case "n": return 45
        case "m": return 46
        case ".": return 47
        case "tab": return 48
        case "space", " ": return 49
        case "`": return 50
        case "delete", "backspace": return 51
        case "escape", "esc": return 53
        case "f5": return 96
        case "f6": return 97
        case "f7": return 98
        case "f3": return 99
        case "f8": return 100
        case "f9": return 101
        case "f11": return 103
        case "f10": return 109
        case "f12": return 111
        case "home": return 115
        case "pageup": return 116
        case "forwarddelete": return 117
        case "f4": return 118
        case "end": return 119
        case "f2": return 120
        case "pagedown": return 121
        case "f1": return 122
        case "left": return 123
        case "right": return 124
        case "down": return 125
        case "up": return 126
        default: return nil
        }
    }
}
