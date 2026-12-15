import AppKit
import ApplicationServices
import CoreGraphics
import Foundation
import os

/// Canonical bounding box in logical display points (top-left origin).
public struct AXRect: Sendable, Codable, Equatable {
    public let x: Double
    public let y: Double
    public let width: Double
    public let height: Double

    public init(x: Double, y: Double, width: Double, height: Double) {
        self.x = x
        self.y = y
        self.width = width
        self.height = height
    }

    public var centerX: Double { x + width / 2.0 }
    public var centerY: Double { y + height / 2.0 }
}

/// Pruned, interactive/meaningful accessibility node returned over IPC.
public struct AXElementInfo: Sendable, Codable, Equatable {
    public let id: Int
    public let role: String
    public let subrole: String?
    public let title: String?
    public let description: String?
    public let value: String?
    public let frame: AXRect
    public let enabled: Bool
    public let focused: Bool
    public let actions: [String]
}

/// Pruned accessibility snapshot of the frontmost application.
public struct AXSnapshot: Sendable, Codable, Equatable {
    public let appName: String
    public let bundleId: String?
    public let pid: Int32
    public let windowTitle: String?
    public let windowFrame: AXRect?
    public let elements: [AXElementInfo]
    public let truncated: Bool
}

/// Inspects macOS applications via `AXUIElement` with strict IPC timeouts and
/// Chromium/Electron accessibility support.
public final class AccessibilityInspector: @unchecked Sendable {
    /// Short messaging timeout so a hung target app can never stall `freefall-core`.
    public static let messagingTimeoutSeconds: Float = 0.5

    /// Known Chromium/Electron bundle IDs where `AXManualAccessibility` exposes web/DOM trees.
    private static let chromiumElectronBundleIDs: Set<String> = [
        "com.google.Chrome",
        "com.google.Chrome.canary",
        "com.brave.Browser",
        "company.thebrowser.Browser",
        "com.microsoft.edgemac",
        "com.microsoft.VSCode",
        "com.microsoft.VSCodeInsiders",
        "com.todesktop.230313mzl4w4u92", // Cursor
        "com.tinyspeck.slackmacgap",
        "com.hnc.Discord",
        "md.obsidian",
        "com.figma.Desktop",
        "com.linear",
        "notion.id",
        "com.spotify.client",
    ]

    /// Roles worth including in the pruned UI tree.
    private static let meaningfulRoles: Set<String> = [
        "AXButton",
        "AXTextField",
        "AXTextArea",
        "AXSearchField",
        "AXPopUpButton",
        "AXMenuButton",
        "AXMenuItem",
        "AXMenuBarItem",
        "AXCheckBox",
        "AXRadioButton",
        "AXSlider",
        "AXTab",
        "AXLink",
        "AXComboBox",
        "AXSegmentedControl",
        "AXDisclosureTriangle",
        "AXIncrementor",
        "AXColorWell",
        "AXStaticText",
        "AXCell",
        "AXRow",
        "AXHeading",
        "AXImage",
    ]

    /// Interactive roles that should always be kept even without text labels.
    private static let interactiveRoles: Set<String> = [
        "AXButton",
        "AXTextField",
        "AXTextArea",
        "AXSearchField",
        "AXPopUpButton",
        "AXMenuButton",
        "AXMenuItem",
        "AXMenuBarItem",
        "AXCheckBox",
        "AXRadioButton",
        "AXSlider",
        "AXTab",
        "AXLink",
        "AXComboBox",
        "AXSegmentedControl",
        "AXDisclosureTriangle",
        "AXIncrementor",
        "AXColorWell",
    ]

    private struct UncheckedAXRef: @unchecked Sendable {
        let element: AXUIElement
    }

    private let cacheLock = OSAllocatedUnfairLock(initialState: [Int: UncheckedAXRef]())

    public init() {}

    public static func hasAccessibilityPermission() -> Bool {
        AXIsProcessTrusted()
    }

    /// Captures a pruned accessibility snapshot of the currently frontmost application.
    public func snapshotFrontmost(
        maxDepth: Int = 14,
        maxElements: Int = 250,
        enableElectronA11y: Bool = true
    ) throws -> AXSnapshot {
        guard Self.hasAccessibilityPermission() else {
            throw RPCError(
                code: RPCErrorCode.permissionDenied,
                message: "Accessibility permission is required. Enable freefall-core in System Settings > Privacy & Security > Accessibility."
            )
        }

        guard let frontApp = NSWorkspace.shared.frontmostApplication else {
            throw RPCError(code: RPCErrorCode.axFailed, message: "No frontmost application available.")
        }

        let pid = frontApp.processIdentifier
        let appName = frontApp.localizedName ?? "Unknown"
        let bundleId = frontApp.bundleIdentifier

        let appElement = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(appElement, Self.messagingTimeoutSeconds)

        // Enable manual/enhanced accessibility on Chromium/Electron apps so DOM controls appear.
        if enableElectronA11y, let bundleId, Self.chromiumElectronBundleIDs.contains(bundleId) {
            AXUIElementSetAttributeValue(appElement, "AXManualAccessibility" as CFString, kCFBooleanTrue)
            AXUIElementSetAttributeValue(appElement, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
        }

        // Prefer focused window; fall back to first available window or app root.
        let rootElement: AXUIElement
        var windowTitle: String?
        var windowFrame: AXRect?

        if let focusedWindow = Self.copyElementAttribute(appElement, attribute: kAXFocusedWindowAttribute) {
            AXUIElementSetMessagingTimeout(focusedWindow, Self.messagingTimeoutSeconds)
            rootElement = focusedWindow
            windowTitle = Self.copyStringAttribute(focusedWindow, attribute: kAXTitleAttribute)
            windowFrame = Self.copyFrame(focusedWindow)
        } else if let windows = Self.copyElementArrayAttribute(appElement, attribute: kAXWindowsAttribute),
                  let firstWindow = windows.first {
            AXUIElementSetMessagingTimeout(firstWindow, Self.messagingTimeoutSeconds)
            rootElement = firstWindow
            windowTitle = Self.copyStringAttribute(firstWindow, attribute: kAXTitleAttribute)
            windowFrame = Self.copyFrame(firstWindow)
        } else {
            rootElement = appElement
        }

        var results: [AXElementInfo] = []
        var elementCache: [Int: UncheckedAXRef] = [:]
        var truncated = false
        var visitedNodes = 0
        let maxVisitedNodes = max(maxElements * 12, 2000)
        let deadline = CFAbsoluteTimeGetCurrent() + 1.5

        func walk(_ element: AXUIElement, depth: Int) {
            if results.count >= maxElements || visitedNodes >= maxVisitedNodes || CFAbsoluteTimeGetCurrent() >= deadline {
                truncated = true
                return
            }
            if depth > maxDepth {
                return
            }
            visitedNodes += 1

            let role = Self.copyStringAttribute(element, attribute: kAXRoleAttribute) ?? ""
            let subrole = Self.copyStringAttribute(element, attribute: kAXSubroleAttribute)
            let title = Self.nonEmpty(Self.copyStringAttribute(element, attribute: kAXTitleAttribute))
            let desc = Self.nonEmpty(Self.copyStringAttribute(element, attribute: kAXDescriptionAttribute))
            let value = Self.nonEmpty(Self.copyValueSummary(element))
            let actions = Self.copyActionNames(element)
            let frame = Self.copyFrame(element)

            let isInteractive = Self.interactiveRoles.contains(role) || actions.contains(kAXPressAction)
            let hasLabel = (title != nil || desc != nil || value != nil)
            let isMeaningful = Self.meaningfulRoles.contains(role) && (isInteractive || hasLabel)

            if isMeaningful, let frame, frame.width > 1, frame.height > 1 {
                let enabled = Self.copyBoolAttribute(element, attribute: kAXEnabledAttribute) ?? true
                let focused = Self.copyBoolAttribute(element, attribute: kAXFocusedAttribute) ?? false
                let nextId = results.count + 1
                results.append(
                    AXElementInfo(
                        id: nextId,
                        role: role,
                        subrole: subrole,
                        title: title,
                        description: desc,
                        value: value,
                        frame: frame,
                        enabled: enabled,
                        focused: focused,
                        actions: actions
                    )
                )
                elementCache[nextId] = UncheckedAXRef(element: element)
            }

            if results.count >= maxElements || visitedNodes >= maxVisitedNodes {
                truncated = true
                return
            }

            if let children = Self.copyElementArrayAttribute(element, attribute: kAXChildrenAttribute) {
                for child in children {
                    if results.count >= maxElements || visitedNodes >= maxVisitedNodes {
                        truncated = true
                        return
                    }
                    walk(child, depth: depth + 1)
                }
            }
        }

        walk(rootElement, depth: 0)

        // Include menu bar items for the frontmost app if we still have budget.
        if !truncated,
           let menuBar = Self.copyElementAttribute(appElement, attribute: kAXMenuBarAttribute) {
            walk(menuBar, depth: 0)
        }

        let finalCache = elementCache
        cacheLock.withLock { $0 = finalCache }

        return AXSnapshot(
            appName: appName,
            bundleId: bundleId,
            pid: pid,
            windowTitle: windowTitle,
            windowFrame: windowFrame,
            elements: results,
            truncated: truncated
        )
    }

    /// Inspects the UI element directly under canonical logical coordinates `(x, y)`.
    /// Walks up to an enclosing interactive parent (e.g., `AXButton`) if the hit node is an
    /// unlabeled leaf (`AXImage` or `AXStaticText`) inside a button.
    public func elementAt(x: Double, y: Double) throws -> AXElementInfo? {
        guard Self.hasAccessibilityPermission() else {
            throw RPCError(
                code: RPCErrorCode.permissionDenied,
                message: "Accessibility permission is required."
            )
        }

        guard let target = Self.hitElement(x: x, y: y) else {
            return nil
        }

        let role = Self.copyStringAttribute(target, attribute: kAXRoleAttribute) ?? "AXUnknown"
        let subrole = Self.copyStringAttribute(target, attribute: kAXSubroleAttribute)
        let title = Self.nonEmpty(Self.copyStringAttribute(target, attribute: kAXTitleAttribute))
        let desc = Self.nonEmpty(Self.copyStringAttribute(target, attribute: kAXDescriptionAttribute))
        let value = Self.nonEmpty(Self.copyValueSummary(target))
        let actions = Self.copyActionNames(target)
        let frame = Self.copyFrame(target) ?? AXRect(x: x, y: y, width: 0, height: 0)
        let enabled = Self.copyBoolAttribute(target, attribute: kAXEnabledAttribute) ?? true
        let focused = Self.copyBoolAttribute(target, attribute: kAXFocusedAttribute) ?? false

        return AXElementInfo(
            id: 0,
            role: role,
            subrole: subrole,
            title: title,
            description: desc,
            value: value,
            frame: frame,
            enabled: enabled,
            focused: focused,
            actions: actions
        )
    }

    /// Performs native `AXPress` on a cached element ID from the most recent `ax.snapshot`.
    public func pressElement(id: Int) throws {
        guard Self.hasAccessibilityPermission() else {
            throw RPCError(code: RPCErrorCode.permissionDenied, message: "Accessibility permission is required.")
        }
        guard let ref = cacheLock.withLock({ $0[id] }) else {
            throw RPCError(
                code: RPCErrorCode.invalidParams,
                message: "Element id \(id) not found in latest ax.snapshot cache."
            )
        }
        try perform(press: ref.element, id: id)
    }

    /// Performs `AXPress` on a verified native reference (Phase III-B reviewed presses).
    public func press(_ ref: NativeRef, id: Int) throws {
        guard Self.hasAccessibilityPermission(), CFGetTypeID(ref.object) == AXUIElementGetTypeID() else {
            throw RPCError(code: RPCErrorCode.targetUnverified, message: "The approved element could not be pressed.")
        }
        try perform(press: ref.object as! AXUIElement, id: id)
    }

    private func perform(press element: AXUIElement, id: Int) throws {
        AXUIElementSetMessagingTimeout(element, Self.messagingTimeoutSeconds)
        let err = AXUIElementPerformAction(element, kAXPressAction as CFString)
        guard err == .success else {
            throw RPCError(
                code: RPCErrorCode.axFailed,
                message: "AXPress failed for element id \(id) (AXError \(err.rawValue))."
            )
        }
    }

    // MARK: - Target Verification (Phase III-B)

    /// Observes the frontmost app, focused window and control, and the element(s) an action
    /// targets. Returns a description for Python and a native identity that stays in Swift.
    /// Reads but never replaces the `ax.snapshot` cache, so element ids stay valid.
    public func observeTarget(_ query: TargetQuery) throws -> (TargetObservation, NativeIdentity) {
        guard Self.hasAccessibilityPermission() else {
            throw RPCError(code: RPCErrorCode.targetUnverified, message: "Accessibility permission is required to verify the target.")
        }
        guard let frontApp = NSWorkspace.shared.frontmostApplication else {
            throw RPCError(code: RPCErrorCode.targetUnverified, message: "No frontmost application.")
        }
        let pid = frontApp.processIdentifier
        let appElement = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(appElement, Self.messagingTimeoutSeconds)

        var identity = NativeIdentity()
        var windowTitle: String?
        var windowFrame: AXRect?
        if let window = Self.copyElementAttribute(appElement, attribute: kAXFocusedWindowAttribute) {
            AXUIElementSetMessagingTimeout(window, Self.messagingTimeoutSeconds)
            windowTitle = Self.copyStringAttribute(window, attribute: kAXTitleAttribute)
            windowFrame = Self.copyFrame(window)
            identity.window = NativeRef(window)
            identity.document = Self.copyStringAttribute(window, attribute: kAXDocumentAttribute)
        }

        var focused: TargetElement?
        if let control = Self.copyElementAttribute(appElement, attribute: kAXFocusedUIElementAttribute) {
            focused = Self.targetElement(control)
            identity.focused = NativeRef(control)
            identity.focusedValueDigest = Self.valueDigest(control)
            identity.selection = (Self.copyElementArrayAttribute(control, attribute: kAXSelectedRowsAttribute)
                ?? Self.copyElementArrayAttribute(control, attribute: kAXSelectedChildrenAttribute))?.map { NativeRef($0) }
        }

        var element: TargetElement?
        if let id = query.id {
            guard let ref = cacheLock.withLock({ $0[id] }), let resolved = Self.targetElement(ref.element) else {
                throw RPCError(code: RPCErrorCode.targetUnverified, message: "Element \(id) can no longer be read.")
            }
            element = resolved
            identity.element = NativeRef(ref.element)
        } else if let point = Self.queryPoint(query) {
            guard let hit = Self.hitElement(x: point.x, y: point.y), let resolved = Self.targetElement(hit) else {
                throw RPCError(code: RPCErrorCode.targetUnverified, message: "No readable element at the target point.")
            }
            element = resolved
            identity.element = NativeRef(hit)
        }

        var drop: TargetElement?
        if let toX = query.toX, let toY = query.toY {
            guard let hit = Self.hitElement(x: toX, y: toY), let resolved = Self.targetElement(hit) else {
                throw RPCError(code: RPCErrorCode.targetUnverified, message: "No readable element at the drop point.")
            }
            drop = resolved
            identity.drop = NativeRef(hit)
        }

        let observation = TargetObservation(
            pid: pid,
            bundleId: frontApp.bundleIdentifier,
            windowTitle: windowTitle,
            windowFrame: windowFrame,
            focused: focused,
            element: element,
            drop: drop
        )
        return (observation, identity)
    }

    /// The element that pointer input at this point would reach right now (nil if none).
    public func nativeHit(x: Double, y: Double) -> NativeRef? {
        guard Self.hasAccessibilityPermission() else { return nil }
        return Self.hitElement(x: x, y: y).map { NativeRef($0) }
    }

    /// Current pointer location in canonical top-left logical points.
    public static func pointerLocation() -> CGPoint? {
        CGEvent(source: nil)?.location
    }

    private static func queryPoint(_ query: TargetQuery) -> CGPoint? {
        if let x = query.x, let y = query.y { return CGPoint(x: x, y: y) }
        if query.pointer == true { return pointerLocation() }
        return nil
    }

    /// Digest of the control's value, kept in Swift only. Distinguishes documents in a reused editor.
    private static func valueDigest(_ element: AXUIElement) -> Int? {
        guard let value = copyAttribute(element, attribute: kAXValueAttribute) else { return nil }
        var hasher = Hasher()
        if let string = value as? String {
            hasher.combine(string)
        } else {
            hasher.combine(Int(CFHash(value)))
            hasher.combine(Int(CFGetTypeID(value)))
        }
        return hasher.finalize()
    }

    /// Opaque identity of the frontmost app's focused window and control, compared with `CFEqual`.
    /// Used while an approval prompt is visible to notice document, window or focus switches.
    public struct FocusIdentity: @unchecked Sendable, Equatable {
        let pid: Int32?
        let window: AXUIElement?
        let control: AXUIElement?

        public static func == (a: FocusIdentity, b: FocusIdentity) -> Bool {
            a.pid == b.pid && same(a.window, b.window) && same(a.control, b.control)
        }

        private static func same(_ a: AXUIElement?, _ b: AXUIElement?) -> Bool {
            switch (a, b) {
            case (nil, nil): return true
            case let (a?, b?): return CFEqual(a, b)
            default: return false
            }
        }
    }

    public func focusIdentity() -> FocusIdentity {
        guard Self.hasAccessibilityPermission(), let pid = NSWorkspace.shared.frontmostApplication?.processIdentifier else {
            return FocusIdentity(pid: nil, window: nil, control: nil)
        }
        let appElement = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(appElement, Self.messagingTimeoutSeconds)
        return FocusIdentity(
            pid: pid,
            window: Self.copyElementAttribute(appElement, attribute: kAXFocusedWindowAttribute),
            control: Self.copyElementAttribute(appElement, attribute: kAXFocusedUIElementAttribute)
        )
    }

    /// The element under a point, promoted to its clickable parent when the hit is a label or image.
    private static func hitElement(x: Double, y: Double) -> AXUIElement? {
        let systemWide = AXUIElementCreateSystemWide()
        AXUIElementSetMessagingTimeout(systemWide, messagingTimeoutSeconds)

        var hitElement: AXUIElement?
        let status = AXUIElementCopyElementAtPosition(systemWide, Float(x), Float(y), &hitElement)
        guard status == .success, let rawElement = hitElement else {
            return nil
        }

        AXUIElementSetMessagingTimeout(rawElement, messagingTimeoutSeconds)

        // If the exact hit is a static label/image inside a clickable button/link, surface the parent button.
        var target = rawElement
        let initialRole = copyStringAttribute(rawElement, attribute: kAXRoleAttribute) ?? ""
        if !interactiveRoles.contains(initialRole) {
            var current = rawElement
            for _ in 0..<3 {
                guard let parent = copyElementAttribute(current, attribute: kAXParentAttribute) else {
                    break
                }
                let parentRole = copyStringAttribute(parent, attribute: kAXRoleAttribute) ?? ""
                if interactiveRoles.contains(parentRole) {
                    target = parent
                    break
                }
                current = parent
            }
        }

        return target
    }

    private static func targetElement(_ element: AXUIElement) -> TargetElement? {
        AXUIElementSetMessagingTimeout(element, messagingTimeoutSeconds)
        guard let role = copyStringAttribute(element, attribute: kAXRoleAttribute), let frame = copyFrame(element) else {
            return nil
        }
        var pid: pid_t = 0
        let label = nonEmpty(copyStringAttribute(element, attribute: kAXTitleAttribute))
            ?? nonEmpty(copyStringAttribute(element, attribute: kAXDescriptionAttribute))
        return TargetElement(
            pid: AXUIElementGetPid(element, &pid) == .success ? pid : nil,
            role: role,
            label: label,
            frame: frame
        )
    }

    // MARK: - Low-Level AX Helpers

    private static func copyAttribute(_ element: AXUIElement, attribute: String) -> CFTypeRef? {
        var value: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(element, attribute as CFString, &value)
        guard err == .success else { return nil }
        return value
    }

    private static func copyStringAttribute(_ element: AXUIElement, attribute: String) -> String? {
        guard let ref = copyAttribute(element, attribute: attribute) else { return nil }
        if let str = ref as? String { return str }
        return nil
    }

    private static func copyBoolAttribute(_ element: AXUIElement, attribute: String) -> Bool? {
        guard let ref = copyAttribute(element, attribute: attribute) else { return nil }
        if let num = ref as? NSNumber { return num.boolValue }
        return nil
    }

    private static func copyElementAttribute(_ element: AXUIElement, attribute: String) -> AXUIElement? {
        guard let ref = copyAttribute(element, attribute: attribute) else { return nil }
        guard CFGetTypeID(ref) == AXUIElementGetTypeID() else { return nil }
        return unsafeDowncast(ref, to: AXUIElement.self)
    }

    private static func copyElementArrayAttribute(_ element: AXUIElement, attribute: String) -> [AXUIElement]? {
        guard let ref = copyAttribute(element, attribute: attribute) else { return nil }
        return ref as? [AXUIElement]
    }

    private static func copyActionNames(_ element: AXUIElement) -> [String] {
        var names: CFArray?
        let err = AXUIElementCopyActionNames(element, &names)
        guard err == .success, let arr = names as? [String] else { return [] }
        return arr
    }

    private static func copyValueSummary(_ element: AXUIElement) -> String? {
        guard let ref = copyAttribute(element, attribute: kAXValueAttribute) else { return nil }
        if let str = ref as? String {
            if str.count > 200 {
                return String(str.prefix(200)) + "…"
            }
            return str
        }
        if let num = ref as? NSNumber {
            return num.stringValue
        }
        return nil
    }

    private static func copyFrame(_ element: AXUIElement) -> AXRect? {
        guard let posRef = copyAttribute(element, attribute: kAXPositionAttribute),
              let sizeRef = copyAttribute(element, attribute: kAXSizeAttribute),
              CFGetTypeID(posRef) == AXValueGetTypeID(),
              CFGetTypeID(sizeRef) == AXValueGetTypeID()
        else {
            return nil
        }
        let posAX = unsafeDowncast(posRef, to: AXValue.self)
        let sizeAX = unsafeDowncast(sizeRef, to: AXValue.self)
        var point = CGPoint.zero
        var size = CGSize.zero
        guard AXValueGetValue(posAX, .cgPoint, &point),
              AXValueGetValue(sizeAX, .cgSize, &size)
        else {
            return nil
        }
        return AXRect(
            x: Double(point.x),
            y: Double(point.y),
            width: Double(size.width),
            height: Double(size.height)
        )
    }

    private static func nonEmpty(_ s: String?) -> String? {
        guard let trimmed = s?.trimmingCharacters(in: .whitespacesAndNewlines),
              !trimmed.isEmpty
        else {
            return nil
        }
        return trimmed
    }
}
