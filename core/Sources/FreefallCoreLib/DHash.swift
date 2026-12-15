import CoreGraphics
import Foundation

/// Lightweight 64-bit perceptual difference hash (`dHash`) computed on a 9×8 grayscale thumbnail.
/// Takes <0.1 ms in plain Swift without custom Metal shaders.
public enum DHash {
    public static let gridWidth = 9
    public static let gridHeight = 8

    /// Computes a 64-bit `dHash` from a `CGImage`.
    public static func compute(from image: CGImage) -> UInt64? {
        var pixels = [UInt8](repeating: 0, count: gridWidth * gridHeight)
        let colorSpace = CGColorSpaceCreateDeviceGray()
        let bitmapInfo = CGImageAlphaInfo.none.rawValue

        let rendered: Bool = pixels.withUnsafeMutableBytes { ptr in
            guard let baseAddress = ptr.baseAddress,
                  let context = CGContext(
                      data: baseAddress,
                      width: gridWidth,
                      height: gridHeight,
                      bitsPerComponent: 8,
                      bytesPerRow: gridWidth,
                      space: colorSpace,
                      bitmapInfo: bitmapInfo
                  )
            else {
                return false
            }

            context.interpolationQuality = .low
            context.draw(image, in: CGRect(x: 0, y: 0, width: gridWidth, height: gridHeight))
            return true
        }

        guard rendered else { return nil }
        return compute(fromGrayscale9x8: pixels)
    }

    /// Computes a 64-bit `dHash` directly from a 72-byte (9×8) row-major grayscale buffer.
    public static func compute(fromGrayscale9x8 pixels: [UInt8]) -> UInt64? {
        guard pixels.count == gridWidth * gridHeight else { return nil }
        var hash: UInt64 = 0
        var bitIndex: UInt64 = 0
        for row in 0..<gridHeight {
            let rowOffset = row * gridWidth
            for col in 0..<(gridWidth - 1) {
                let left = pixels[rowOffset + col]
                let right = pixels[rowOffset + col + 1]
                if left > right {
                    hash |= (1 << bitIndex)
                }
                bitIndex += 1
            }
        }
        return hash
    }

    /// Number of differing bits between two 64-bit hashes (0 = identical, 64 = maximally different).
    public static func hammingDistance(_ a: UInt64, _ b: UInt64) -> Int {
        (a ^ b).nonzeroBitCount
    }

    /// Zero-padded 16-character lowercase hexadecimal string representation.
    public static func hexString(_ hash: UInt64) -> String {
        let hex = String(hash, radix: 16, uppercase: false)
        if hex.count >= 16 { return hex }
        return String(repeating: "0", count: 16 - hex.count) + hex
    }
}
