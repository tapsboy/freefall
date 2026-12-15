import AppKit
import CoreGraphics
import Foundation

/// Visual HUD state controlling the screen-edge glow and status pill.
public enum OverlayMode: String, Sendable, Codable, Equatable {
    case idle
    case active
    case coaching
    case yielded
    case stopped
}

/// Model-callable drawing primitives rendered on the transparent click-through HUD.
public enum AnnotationKind: String, Sendable, Codable, Equatable {
    case circle
    case highlight
    case arrow
    case label
    case reticle
}

/// An on-screen annotation expressed in canonical logical display points (top-left origin).
public struct AnnotationItem: Sendable, Codable, Equatable {
    public let id: String
    public let type: AnnotationKind
    public let x: Double?
    public let y: Double?
    public let width: Double?
    public let height: Double?
    public let radius: Double?
    public let fromX: Double?
    public let fromY: Double?
    public let toX: Double?
    public let toY: Double?
    public let text: String?
    public let color: String?
    public let ttlMs: Int?

    public init(
        id: String = UUID().uuidString,
        type: AnnotationKind,
        x: Double? = nil,
        y: Double? = nil,
        width: Double? = nil,
        height: Double? = nil,
        radius: Double? = nil,
        fromX: Double? = nil,
        fromY: Double? = nil,
        toX: Double? = nil,
        toY: Double? = nil,
        text: String? = nil,
        color: String? = nil,
        ttlMs: Int? = nil
    ) {
        self.id = id
        self.type = type
        self.x = x
        self.y = y
        self.width = width
        self.height = height
        self.radius = radius
        self.fromX = fromX
        self.fromY = fromY
        self.toX = toX
        self.toY = toY
        self.text = text
        self.color = color
        self.ttlMs = ttlMs
    }
}

/// Transparent, click-through `NSWindow` HUD and collaborative annotation canvas.
///
/// Always runs on `@MainActor`. Coordinates received in canonical global top-left logical
/// points are translated into display-local flipped coordinates inside `OverlayCanvasView`.
@MainActor
public final class OverlayController {
    private var window: NSWindow?
    private var canvasView: OverlayCanvasView?
    private var mode: OverlayMode = .idle
    private var statusMessage: String?
    private var annotations: [String: AnnotationItem] = [:]
    private var annotationOrder: [String] = []
    private var expirationTasks: [String: Task<Void, Never>] = [:]
    private var displayOrigin: CGPoint = .zero

    public init() {}

    func isShowingApproval(_ prompt: String) -> Bool {
        mode == .active && statusMessage == prompt && window?.isVisible == true
    }

    public func currentMode() -> OverlayMode {
        mode
    }

    public func activeAnnotationCount() -> Int {
        annotations.count
    }

    /// Updates the HUD edge glow and optional top status pill message.
    public func setMode(_ newMode: OverlayMode, message: String? = nil) {
        self.mode = newMode
        self.statusMessage = message
        refreshWindow()
    }

    /// Adds or replaces an annotation on the transparent canvas.
    public func addAnnotation(_ item: AnnotationItem) {
        expirationTasks[item.id]?.cancel()
        expirationTasks.removeValue(forKey: item.id)

        if annotations[item.id] == nil {
            annotationOrder.append(item.id)
        }
        annotations[item.id] = item
        refreshWindow()

        if let ttlMs = item.ttlMs, ttlMs > 0 {
            let id = item.id
            expirationTasks[id] = Task { @MainActor [weak self] in
                try? await Task.sleep(for: .milliseconds(ttlMs))
                guard !Task.isCancelled else { return }
                self?.removeAnnotation(id: id)
            }
        }
    }

    /// Flashes a short-lived target reticle at `(x, y)` (e.g., when executing a click).
    public func flashReticle(x: Double, y: Double, color: String = "#00E5FF", ttlMs: Int = 550) {
        let item = AnnotationItem(
            id: "reticle-\(UUID().uuidString)",
            type: .reticle,
            x: x,
            y: y,
            radius: 18,
            color: color,
            ttlMs: ttlMs
        )
        addAnnotation(item)
    }

    /// Removes a specific annotation by `id`.
    public func removeAnnotation(id: String) {
        expirationTasks[id]?.cancel()
        expirationTasks.removeValue(forKey: id)
        annotations.removeValue(forKey: id)
        annotationOrder.removeAll { $0 == id }
        refreshWindow()
    }

    /// Clears all annotations immediately.
    public func clearAnnotations() {
        for task in expirationTasks.values {
            task.cancel()
        }
        expirationTasks.removeAll()
        annotations.removeAll()
        annotationOrder.removeAll()
        refreshWindow()
    }

    private func ensureWindow() {
        guard window == nil else { return }
        guard let screen = NSScreen.screens.first(where: { screen in
            let id = (screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.uint32Value
            return id == CGMainDisplayID()
        }) ?? NSScreen.main ?? NSScreen.screens.first else {
            return
        }

        let displayID = (screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.uint32Value
            ?? CGMainDisplayID()
        let cgBounds = CGDisplayBounds(displayID)
        displayOrigin = cgBounds.origin

        let win = NSWindow(
            contentRect: screen.frame,
            styleMask: [.borderless],
            backing: .buffered,
            defer: false,
            screen: screen
        )
        win.isOpaque = false
        win.backgroundColor = .clear
        win.hasShadow = false
        win.ignoresMouseEvents = true
        win.isReleasedWhenClosed = false
        win.level = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.floatingWindow)) + 1)
        win.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]

        let view = OverlayCanvasView(frame: NSRect(origin: .zero, size: screen.frame.size))
        view.autoresizingMask = [.width, .height]
        win.contentView = view

        self.window = win
        self.canvasView = view
    }

    private func refreshWindow() {
        let shouldShow = (mode != .idle) || !annotations.isEmpty
        if !shouldShow {
            window?.orderOut(nil)
            return
        }

        ensureWindow()
        guard let window, let canvasView else { return }

        let orderedItems = annotationOrder.compactMap { annotations[$0] }
        canvasView.update(
            mode: mode,
            statusMessage: statusMessage,
            annotations: orderedItems,
            displayOrigin: displayOrigin
        )
        window.orderFrontRegardless()
    }
}

/// Flipped (`isFlipped == true`) view so top-left logical coordinates draw naturally
/// without manual Y-axis inversions in every drawing primitive.
@MainActor
private final class OverlayCanvasView: NSView {
    private var mode: OverlayMode = .idle
    private var statusMessage: String?
    private var annotations: [AnnotationItem] = []
    private var displayOrigin: CGPoint = .zero

    override var isFlipped: Bool { true }

    func update(
        mode: OverlayMode,
        statusMessage: String?,
        annotations: [AnnotationItem],
        displayOrigin: CGPoint
    ) {
        self.mode = mode
        self.statusMessage = statusMessage
        self.annotations = annotations
        self.displayOrigin = displayOrigin
        self.needsDisplay = true
    }

    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)
        guard let ctx = NSGraphicsContext.current?.cgContext else { return }
        ctx.clear(bounds)

        if mode != .idle {
            drawEdgeGlow(in: ctx)
            drawStatusPill(in: ctx)
        }

        for item in annotations {
            drawAnnotation(item, in: ctx)
        }
    }

    private func localPoint(x: Double, y: Double) -> CGPoint {
        CGPoint(x: x - Double(displayOrigin.x), y: y - Double(displayOrigin.y))
    }

    private func drawEdgeGlow(in ctx: CGContext) {
        let color = modeColor(mode)
        let borderWidth: CGFloat = mode == .stopped ? 6.0 : 4.0

        ctx.saveGState()
        // Soft outer halo
        let haloRect = bounds.insetBy(dx: 5, dy: 5)
        let haloPath = CGPath(roundedRect: haloRect, cornerWidth: 14, cornerHeight: 14, transform: nil)
        ctx.addPath(haloPath)
        ctx.setStrokeColor(color.withAlphaComponent(0.28).cgColor)
        ctx.setLineWidth(12.0)
        ctx.strokePath()

        // Crisp inner perimeter line
        let innerRect = bounds.insetBy(dx: borderWidth / 2.0 + 1.0, dy: borderWidth / 2.0 + 1.0)
        let innerPath = CGPath(roundedRect: innerRect, cornerWidth: 12, cornerHeight: 12, transform: nil)
        ctx.addPath(innerPath)
        ctx.setStrokeColor(color.withAlphaComponent(0.85).cgColor)
        ctx.setLineWidth(borderWidth)
        if mode == .yielded {
            ctx.setLineDash(phase: 0, lengths: [10, 8])
        }
        ctx.strokePath()
        ctx.restoreGState()
    }

    private func drawStatusPill(in ctx: CGContext) {
        let defaultText: String
        switch mode {
        case .idle: return
        case .active: defaultText = "freefall · Active · Esc×2 to stop"
        case .coaching: defaultText = "freefall · Coach Mode · Esc×2 to clear"
        case .yielded: defaultText = "freefall · Yielded to You"
        case .stopped: defaultText = "freefall · Stopped"
        }
        let text = statusMessage ?? defaultText
        let color = modeColor(mode)

        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 12, weight: .semibold),
            .foregroundColor: NSColor.white,
        ]
        let nsStr = NSString(string: text)
        let textSize = nsStr.boundingRect(
            with: CGSize(width: max(100, bounds.width - 80), height: .greatestFiniteMagnitude),
            options: [.usesLineFragmentOrigin, .usesFontLeading], attributes: attrs
        ).integral.size
        let padX: CGFloat = 14
        let padY: CGFloat = 6
        let dotSpace: CGFloat = 14
        let pillW = textSize.width + padX * 2 + dotSpace
        let pillH = textSize.height + padY * 2
        let pillRect = CGRect(
            x: (bounds.width - pillW) / 2.0,
            y: 38.0, // Below macOS menu bar
            width: pillW,
            height: pillH
        )

        ctx.saveGState()
        let path = CGPath(roundedRect: pillRect, cornerWidth: pillH / 2, cornerHeight: pillH / 2, transform: nil)
        ctx.addPath(path)
        ctx.setFillColor(NSColor(calibratedWhite: 0.08, alpha: 0.86).cgColor)
        ctx.fillPath()

        ctx.addPath(path)
        ctx.setStrokeColor(color.withAlphaComponent(0.8).cgColor)
        ctx.setLineWidth(1.5)
        ctx.strokePath()

        // Status indicator dot
        let dotRect = CGRect(
            x: pillRect.minX + padX,
            y: pillRect.midY - 4,
            width: 8,
            height: 8
        )
        ctx.setFillColor(color.cgColor)
        ctx.fillEllipse(in: dotRect)

        nsStr.draw(
            with: CGRect(origin: CGPoint(x: dotRect.maxX + 6, y: pillRect.minY + padY), size: textSize),
            options: [.usesLineFragmentOrigin, .usesFontLeading],
            attributes: attrs
        )
        ctx.restoreGState()
    }

    private func drawAnnotation(_ item: AnnotationItem, in ctx: CGContext) {
        let color = parseColor(item.color) ?? NSColor(calibratedRed: 0.0, green: 0.90, blue: 1.0, alpha: 1.0)

        switch item.type {
        case .circle:
            guard let x = item.x, let y = item.y else { return }
            let center = localPoint(x: x, y: y)
            let r = CGFloat(item.radius ?? 28.0)
            let rect = CGRect(x: center.x - r, y: center.y - r, width: r * 2, height: r * 2)

            ctx.saveGState()
            ctx.setFillColor(color.withAlphaComponent(0.14).cgColor)
            ctx.fillEllipse(in: rect)
            ctx.setStrokeColor(color.withAlphaComponent(0.95).cgColor)
            ctx.setLineWidth(3.0)
            ctx.strokeEllipse(in: rect)
            ctx.restoreGState()

            if let label = item.text, !label.isEmpty {
                drawCalloutBadge(text: label, at: CGPoint(x: center.x, y: center.y - r - 18), accent: color, in: ctx)
            }

        case .highlight:
            guard let x = item.x, let y = item.y,
                  let w = item.width, let h = item.height
            else { return }
            let origin = localPoint(x: x, y: y)
            let rect = CGRect(x: origin.x, y: origin.y, width: CGFloat(w), height: CGFloat(h))
            let path = CGPath(roundedRect: rect, cornerWidth: 8, cornerHeight: 8, transform: nil)

            ctx.saveGState()
            ctx.addPath(path)
            ctx.setFillColor(color.withAlphaComponent(0.16).cgColor)
            ctx.fillPath()
            ctx.addPath(path)
            ctx.setStrokeColor(color.withAlphaComponent(0.95).cgColor)
            ctx.setLineWidth(2.5)
            ctx.strokePath()
            ctx.restoreGState()

            if let label = item.text, !label.isEmpty {
                drawCalloutBadge(text: label, at: CGPoint(x: rect.midX, y: max(18, rect.minY - 16)), accent: color, in: ctx)
            }

        case .arrow:
            guard let fx = item.fromX, let fy = item.fromY,
                  let tx = item.toX, let ty = item.toY
            else { return }
            let start = localPoint(x: fx, y: fy)
            let end = localPoint(x: tx, y: ty)
            let angle = atan2(end.y - start.y, end.x - start.x)
            let headLen: CGFloat = 14.0
            let headAngle: CGFloat = .pi / 6.0

            ctx.saveGState()
            ctx.setStrokeColor(color.withAlphaComponent(0.95).cgColor)
            ctx.setLineWidth(3.5)
            ctx.setLineCap(.round)
            ctx.setLineJoin(.round)

            ctx.move(to: start)
            ctx.addLine(to: end)
            ctx.strokePath()

            let p1 = CGPoint(
                x: end.x - headLen * cos(angle - headAngle),
                y: end.y - headLen * sin(angle - headAngle)
            )
            let p2 = CGPoint(
                x: end.x - headLen * cos(angle + headAngle),
                y: end.y - headLen * sin(angle + headAngle)
            )
            ctx.move(to: p1)
            ctx.addLine(to: end)
            ctx.addLine(to: p2)
            ctx.strokePath()
            ctx.restoreGState()

            if let label = item.text, !label.isEmpty {
                drawCalloutBadge(text: label, at: CGPoint(x: start.x, y: start.y - 16), accent: color, in: ctx)
            }

        case .label:
            guard let x = item.x, let y = item.y, let text = item.text, !text.isEmpty else { return }
            let pt = localPoint(x: x, y: y)
            drawCalloutBadge(text: text, at: pt, accent: color, in: ctx)

        case .reticle:
            guard let x = item.x, let y = item.y else { return }
            let center = localPoint(x: x, y: y)
            let r = CGFloat(item.radius ?? 18.0)

            ctx.saveGState()
            // Outer ring
            ctx.setStrokeColor(color.withAlphaComponent(0.9).cgColor)
            ctx.setLineWidth(2.5)
            ctx.strokeEllipse(in: CGRect(x: center.x - r, y: center.y - r, width: r * 2, height: r * 2))

            // Inner dot
            ctx.setFillColor(color.cgColor)
            ctx.fillEllipse(in: CGRect(x: center.x - 3.5, y: center.y - 3.5, width: 7, height: 7))

            // Crosshair ticks
            let gap: CGFloat = 6.0
            let outer: CGFloat = r + 6.0
            ctx.setLineWidth(2.0)
            ctx.move(to: CGPoint(x: center.x - outer, y: center.y))
            ctx.addLine(to: CGPoint(x: center.x - gap, y: center.y))
            ctx.move(to: CGPoint(x: center.x + gap, y: center.y))
            ctx.addLine(to: CGPoint(x: center.x + outer, y: center.y))
            ctx.move(to: CGPoint(x: center.x, y: center.y - outer))
            ctx.addLine(to: CGPoint(x: center.x, y: center.y - gap))
            ctx.move(to: CGPoint(x: center.x, y: center.y + gap))
            ctx.addLine(to: CGPoint(x: center.x, y: center.y + outer))
            ctx.strokePath()
            ctx.restoreGState()
        }
    }

    private func drawCalloutBadge(text: String, at center: CGPoint, accent: NSColor, in ctx: CGContext) {
        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 13, weight: .semibold),
            .foregroundColor: NSColor.white,
        ]
        let nsStr = NSString(string: text)
        let size = nsStr.size(withAttributes: attrs)
        let padX: CGFloat = 10
        let padY: CGFloat = 5
        let rect = CGRect(
            x: max(8, min(bounds.width - size.width - padX * 2 - 8, center.x - (size.width + padX * 2) / 2.0)),
            y: max(8, min(bounds.height - size.height - padY * 2 - 8, center.y - (size.height + padY * 2) / 2.0)),
            width: size.width + padX * 2,
            height: size.height + padY * 2
        )

        ctx.saveGState()
        let path = CGPath(roundedRect: rect, cornerWidth: 8, cornerHeight: 8, transform: nil)
        ctx.addPath(path)
        ctx.setFillColor(NSColor(calibratedWhite: 0.08, alpha: 0.90).cgColor)
        ctx.fillPath()

        ctx.addPath(path)
        ctx.setStrokeColor(accent.withAlphaComponent(0.9).cgColor)
        ctx.setLineWidth(1.5)
        ctx.strokePath()

        nsStr.draw(at: CGPoint(x: rect.minX + padX, y: rect.minY + padY), withAttributes: attrs)
        ctx.restoreGState()
    }

    private func modeColor(_ mode: OverlayMode) -> NSColor {
        switch mode {
        case .idle:
            return .clear
        case .active:
            return NSColor(calibratedRed: 0.0, green: 0.86, blue: 1.0, alpha: 1.0) // Cyan
        case .coaching:
            return NSColor(calibratedRed: 1.0, green: 0.76, blue: 0.03, alpha: 1.0) // Amber
        case .yielded:
            return NSColor(calibratedRed: 1.0, green: 0.56, blue: 0.0, alpha: 1.0) // Orange
        case .stopped:
            return NSColor(calibratedRed: 1.0, green: 0.24, blue: 0.28, alpha: 1.0) // Red
        }
    }

    private func parseColor(_ raw: String?) -> NSColor? {
        guard let raw = raw?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
              !raw.isEmpty
        else {
            return nil
        }
        switch raw {
        case "cyan": return NSColor(calibratedRed: 0.0, green: 0.88, blue: 1.0, alpha: 1.0)
        case "amber", "yellow", "gold": return NSColor(calibratedRed: 1.0, green: 0.76, blue: 0.03, alpha: 1.0)
        case "orange": return NSColor(calibratedRed: 1.0, green: 0.56, blue: 0.0, alpha: 1.0)
        case "red": return NSColor(calibratedRed: 1.0, green: 0.24, blue: 0.28, alpha: 1.0)
        case "green": return NSColor(calibratedRed: 0.18, green: 0.86, blue: 0.45, alpha: 1.0)
        case "blue": return NSColor(calibratedRed: 0.22, green: 0.56, blue: 1.0, alpha: 1.0)
        case "purple", "magenta": return NSColor(calibratedRed: 0.78, green: 0.36, blue: 1.0, alpha: 1.0)
        case "white": return .white
        default: break
        }
        let hex = raw.hasPrefix("#") ? String(raw.dropFirst()) : raw
        guard hex.count == 6, let rgb = UInt32(hex, radix: 16) else { return nil }
        let r = CGFloat((rgb >> 16) & 0xFF) / 255.0
        let g = CGFloat((rgb >> 8) & 0xFF) / 255.0
        let b = CGFloat(rgb & 0xFF) / 255.0
        return NSColor(calibratedRed: r, green: g, blue: b, alpha: 1.0)
    }
}
