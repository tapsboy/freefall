import CoreGraphics
import Foundation

/// Canonical display metadata exposed over IPC so Python never has to guess
/// Retina scale factors or coordinate origins.
///
/// Canonical coordinate space for all IPC payloads:
/// - **Logical display points** with **top-left origin** (matching `CGEvent` and `AXUIElement`).
/// - Primary display top-left is `(0, 0)`, with `y` increasing downward.
public struct DisplayGeometry: Sendable, Codable, Equatable {
    public let displayID: UInt32
    /// Top-left origin of this display in global logical desktop points.
    public let originX: Double
    public let originY: Double
    /// Logical dimensions of this display in points.
    public let width: Double
    public let height: Double
    /// Backing pixel scale factor (e.g., 2.0 on Retina displays).
    public let scaleFactor: Double
    /// Downscaled capture image dimensions in pixels.
    public let captureWidth: Int
    public let captureHeight: Int
    /// Logical height of the primary display (needed for AppKit bottom-left Y-flip).
    public let primaryDisplayHeight: Double

    public init(
        displayID: UInt32,
        originX: Double,
        originY: Double,
        width: Double,
        height: Double,
        scaleFactor: Double,
        captureWidth: Int,
        captureHeight: Int,
        primaryDisplayHeight: Double
    ) {
        self.displayID = displayID
        self.originX = originX
        self.originY = originY
        self.width = width
        self.height = height
        self.scaleFactor = scaleFactor
        self.captureWidth = captureWidth
        self.captureHeight = captureHeight
        self.primaryDisplayHeight = primaryDisplayHeight
    }
}

/// Pure, unit-testable coordinate conversions between macOS's three coordinate systems:
/// 1. `SCStream` / captured image pixels (top-left origin, scaled)
/// 2. `AXUIElement` & `CGEvent` (canonical: global logical points, top-left origin)
/// 3. AppKit `NSWindow` / `NSScreen` (global logical points, bottom-left origin)
public struct CoordinateMapper: Sendable, Equatable {
    public let geometry: DisplayGeometry

    public init(geometry: DisplayGeometry) {
        self.geometry = geometry
    }

    /// Converts a pixel coordinate `(px, py)` inside the downscaled capture image
    /// into canonical global logical points (top-left origin).
    public func capturePixelToLogical(px: Double, py: Double) -> CGPoint {
        guard geometry.captureWidth > 0, geometry.captureHeight > 0 else {
            return CGPoint(x: geometry.originX, y: geometry.originY)
        }
        let scaleX = geometry.width / Double(geometry.captureWidth)
        let scaleY = geometry.height / Double(geometry.captureHeight)
        return CGPoint(
            x: geometry.originX + px * scaleX,
            y: geometry.originY + py * scaleY
        )
    }

    /// Converts canonical global logical points into pixel coordinates inside the capture image.
    public func logicalToCapturePixel(x: Double, y: Double) -> CGPoint {
        guard geometry.width > 0, geometry.height > 0 else {
            return .zero
        }
        let scaleX = Double(geometry.captureWidth) / geometry.width
        let scaleY = Double(geometry.captureHeight) / geometry.height
        return CGPoint(
            x: (x - geometry.originX) * scaleX,
            y: (y - geometry.originY) * scaleY
        )
    }

    /// Converts normalized `[0.0, 1.0]` display-relative coordinates into canonical global logical points.
    public func normalizedToLogical(nx: Double, ny: Double) -> CGPoint {
        let clampedX = min(max(nx, 0.0), 1.0)
        let clampedY = min(max(ny, 0.0), 1.0)
        return CGPoint(
            x: geometry.originX + clampedX * geometry.width,
            y: geometry.originY + clampedY * geometry.height
        )
    }

    /// Converts native backing pixels (e.g., 2x Retina) into canonical global logical points.
    public func backingPixelToLogical(px: Double, py: Double) -> CGPoint {
        let s = geometry.scaleFactor > 0 ? geometry.scaleFactor : 1.0
        return CGPoint(
            x: geometry.originX + px / s,
            y: geometry.originY + py / s
        )
    }

    /// Converts canonical global logical points into display-local top-left coordinates.
    /// Used directly by our flipped (`isFlipped == true`) `OverlayView`.
    public func logicalToDisplayLocal(x: Double, y: Double) -> CGPoint {
        CGPoint(
            x: x - geometry.originX,
            y: y - geometry.originY
        )
    }

    /// Converts a canonical global logical rectangle (top-left origin) into
    /// AppKit global coordinates (bottom-left origin of primary display).
    public static func logicalRectToAppKit(
        x: Double,
        y: Double,
        width: Double,
        height: Double,
        primaryDisplayHeight: Double
    ) -> CGRect {
        let appKitY = primaryDisplayHeight - (y + height)
        return CGRect(x: x, y: appKitY, width: width, height: height)
    }

    /// Converts an AppKit global point (bottom-left origin) into canonical global logical points (top-left origin).
    public static func appKitPointToLogical(
        x: Double,
        y: Double,
        primaryDisplayHeight: Double
    ) -> CGPoint {
        CGPoint(x: x, y: primaryDisplayHeight - y)
    }

    /// Computes scaled target capture dimensions that fit within `maxDimension` while preserving aspect ratio
    /// and staying even-aligned for video/image encoders.
    public static func scaledCaptureDimensions(
        logicalWidth: Double,
        logicalHeight: Double,
        maxDimension: Int
    ) -> (width: Int, height: Int) {
        guard logicalWidth > 0, logicalHeight > 0, maxDimension > 0 else {
            return (1280, 800)
        }
        let maxSide = max(logicalWidth, logicalHeight)
        let scale = min(1.0, Double(maxDimension) / maxSide)
        let rawW = max(2, Int((logicalWidth * scale).rounded()))
        let rawH = max(2, Int((logicalHeight * scale).rounded()))
        // Keep even pixel dimensions for clean GPU scaling & JPEG macroblocks.
        let evenW = rawW - (rawW % 2)
        let evenH = rawH - (rawH % 2)
        return (max(2, evenW), max(2, evenH))
    }
}
