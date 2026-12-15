import CoreGraphics
import Darwin
import Foundation
import Testing
@testable import FreefallCoreLib

@Suite("CoordinateMapper Tests")
struct CoordinateMapperTests {
    @Test("Capture pixel to logical and back on secondary Retina display")
    func capturePixelRoundTrip() {
        let geom = DisplayGeometry(
            displayID: 2,
            originX: 1512,
            originY: 0,
            width: 1920,
            height: 1080,
            scaleFactor: 2.0,
            captureWidth: 1280,
            captureHeight: 720,
            primaryDisplayHeight: 982
        )
        let mapper = CoordinateMapper(geometry: geom)

        // Center of capture image (640, 360) -> center of secondary display (1512 + 960, 540)
        let logical = mapper.capturePixelToLogical(px: 640, py: 360)
        #expect(abs(logical.x - 2472.0) < 0.001)
        #expect(abs(logical.y - 540.0) < 0.001)

        let back = mapper.logicalToCapturePixel(x: logical.x, y: logical.y)
        #expect(abs(back.x - 640.0) < 0.001)
        #expect(abs(back.y - 360.0) < 0.001)

        // Display-local top-left coordinate for OverlayCanvasView
        let local = mapper.logicalToDisplayLocal(x: logical.x, y: logical.y)
        #expect(abs(local.x - 960.0) < 0.001)
        #expect(abs(local.y - 540.0) < 0.001)
    }

    @Test("Backing Retina pixels convert to canonical logical points")
    func backingPixelConversion() {
        let geom = DisplayGeometry(
            displayID: 1,
            originX: 0,
            originY: 0,
            width: 1512,
            height: 982,
            scaleFactor: 2.0,
            captureWidth: 1280,
            captureHeight: 832,
            primaryDisplayHeight: 982
        )
        let mapper = CoordinateMapper(geometry: geom)
        let pt = mapper.backingPixelToLogical(px: 3024, py: 1964)
        #expect(abs(pt.x - 1512.0) < 0.001)
        #expect(abs(pt.y - 982.0) < 0.001)
    }

    @Test("Top-left logical rect converts cleanly to AppKit bottom-left coordinates")
    func appKitRectConversion() {
        // Primary display height 1000. A 100x200 box at top-left (50, 100) has AppKit bottom y = 1000 - (100 + 200) = 700.
        let appKitRect = CoordinateMapper.logicalRectToAppKit(
            x: 50,
            y: 100,
            width: 100,
            height: 200,
            primaryDisplayHeight: 1000
        )
        #expect(appKitRect.origin.x == 50)
        #expect(appKitRect.origin.y == 700)
        #expect(appKitRect.size.width == 100)
        #expect(appKitRect.size.height == 200)

        let backTop = CoordinateMapper.appKitPointToLogical(x: 50, y: 900, primaryDisplayHeight: 1000)
        #expect(backTop.x == 50)
        #expect(backTop.y == 100)
    }

    @Test("Scaled capture dimensions preserve aspect ratio and remain even")
    func scaledDimensions() {
        let dims = CoordinateMapper.scaledCaptureDimensions(
            logicalWidth: 1512,
            logicalHeight: 982,
            maxDimension: 1280
        )
        #expect(dims.width == 1280)
        #expect(dims.height % 2 == 0)
        // 982 * (1280 / 1512) = 831.32 -> rounded 831 -> even-aligned 830
        #expect(dims.height == 830)

        // Smaller than maxDimension should not upscale.
        let small = CoordinateMapper.scaledCaptureDimensions(
            logicalWidth: 800,
            logicalHeight: 600,
            maxDimension: 1280
        )
        #expect(small.width == 800)
        #expect(small.height == 600)
    }
}

@Suite("DHash Tests")
struct DHashTests {
    @Test("Decreasing horizontal gradient sets all 64 bits")
    func decreasingGradient() {
        var pixels = [UInt8](repeating: 0, count: 72)
        for row in 0..<8 {
            for col in 0..<9 {
                pixels[row * 9 + col] = UInt8(255 - col * 20)
            }
        }
        let hash = DHash.compute(fromGrayscale9x8: pixels)
        #expect(hash == UInt64.max)
        #expect(DHash.hexString(hash!) == "ffffffffffffffff")
    }

    @Test("Flat image produces zero hash")
    func flatImage() {
        let pixels = [UInt8](repeating: 128, count: 72)
        let hash = DHash.compute(fromGrayscale9x8: pixels)
        #expect(hash == 0)
        #expect(DHash.hexString(hash!) == "0000000000000000")
    }

    @Test("CGImage dHash detects identical vs inverted images")
    func cgImageHashComparison() throws {
        func makeGradientImage(leftToRightDark: Bool) -> CGImage {
            let width = 64
            let height = 64
            var bytes = [UInt8](repeating: 0, count: width * height)
            for y in 0..<height {
                for x in 0..<width {
                    let v = UInt8((x * 255) / (width - 1))
                    bytes[y * width + x] = leftToRightDark ? (255 - v) : v
                }
            }
            let cs = CGColorSpaceCreateDeviceGray()
            let ctx = CGContext(
                data: &bytes,
                width: width,
                height: height,
                bitsPerComponent: 8,
                bytesPerRow: width,
                space: cs,
                bitmapInfo: CGImageAlphaInfo.none.rawValue
            )!
            return ctx.makeImage()!
        }

        let imgA = makeGradientImage(leftToRightDark: true)
        let imgA2 = makeGradientImage(leftToRightDark: true)
        let imgB = makeGradientImage(leftToRightDark: false)

        let hA = try #require(DHash.compute(from: imgA))
        let hA2 = try #require(DHash.compute(from: imgA2))
        let hB = try #require(DHash.compute(from: imgB))

        #expect(DHash.hammingDistance(hA, hA2) == 0)
        #expect(DHash.hammingDistance(hA, hB) >= 56)
    }
}

@Suite("TakeoverStateMachine Tests")
struct TakeoverStateMachineTests {
    @Test("Ignores all synthetic events carrying kFreefallEventUserData")
    func ignoresSyntheticEvents() {
        var sm = TakeoverStateMachine()
        #expect(sm.process(.mouseMoved(dx: 500, dy: 500, timestamp: 1.0, userData: kFreefallEventUserData)) == nil)
        #expect(sm.process(.mouseButtonDown(timestamp: 1.1, userData: kFreefallEventUserData)) == nil)
        #expect(sm.process(.escapeKeyDown(isRepeat: false, timestamp: 1.2, userData: kFreefallEventUserData)) == nil)
        #expect(sm.process(.escapeKeyDown(isRepeat: false, timestamp: 1.3, userData: kFreefallEventUserData)) == nil)
        #expect(sm.state == .ready)
        #expect(sm.canInjectInput)
    }

    @Test("Small mouse grazes do not trigger yield, cumulative nudge does")
    func mouseThresholdAndWindow() {
        var sm = TakeoverStateMachine(config: TakeoverConfig(mouseYieldThresholdPx: 20.0, mouseWindowSeconds: 0.25))

        // Small bump: 8px -> stays ready
        #expect(sm.process(.mouseMoved(dx: 8, dy: 0, timestamp: 1.00, userData: 0)) == nil)
        #expect(sm.state == .ready)

        // Window expires at 1.40s -> resets accumulator, another 10px still stays ready
        #expect(sm.process(.mouseMoved(dx: 10, dy: 0, timestamp: 1.40, userData: 0)) == nil)
        #expect(sm.state == .ready)

        // Within 0.25s window, another 12px crosses 20px threshold -> YIELDED
        let t = sm.process(.mouseMoved(dx: 12, dy: 0, timestamp: 1.50, userData: 0))
        #expect(t?.state == .yielded)
        #expect(t?.reason == "mouse_move")
        #expect(t?.shouldClearAnnotations == false)
        #expect(sm.state == .yielded)
        #expect(!sm.canInjectInput)
    }

    @Test("Physical click yields immediately; double-Esc escalates from yielded to stopped")
    func clickYieldAndDoubleEscStop() {
        var sm = TakeoverStateMachine(config: TakeoverConfig(doubleEscapeWindowSeconds: 0.40))

        let yieldT = sm.process(.mouseButtonDown(timestamp: 2.0, userData: 0))
        #expect(yieldT?.state == .yielded)
        #expect(yieldT?.reason == "mouse_click")

        // Single Esc does not stop
        #expect(sm.process(.escapeKeyDown(isRepeat: false, timestamp: 3.0, userData: 0)) == nil)
        // Auto-repeat Esc does not count as second press
        #expect(sm.process(.escapeKeyDown(isRepeat: true, timestamp: 3.1, userData: 0)) == nil)
        // Too late (>0.40s) starts a fresh window instead of stopping
        #expect(sm.process(.escapeKeyDown(isRepeat: false, timestamp: 3.5, userData: 0)) == nil)
        // Quick second press within 0.40s -> STOPPED and clears annotations!
        let stopT = sm.process(.escapeKeyDown(isRepeat: false, timestamp: 3.75, userData: 0))
        #expect(stopT?.state == .stopped)
        #expect(stopT?.reason == "double_escape")
        #expect(stopT?.shouldClearAnnotations == true)
        #expect(sm.state == .stopped)

        // Manual resume returns to ready
        let resumeT = sm.resume(timestamp: 5.0)
        #expect(resumeT?.state == .ready)
        #expect(sm.canInjectInput)
    }
}

@Suite("UDS IPC Integration Tests")
struct UDSIntegrationTests {
    @Test("CoreController handles health, safety stop/resume, and enforces STOPPED gate over real UDS")
    func liveSocketRoundTrip() async throws {
        let sockPath = "/tmp/ff-test-\(UInt32.random(in: 10000...99999)).sock"
        let controller = await MainActor.run {
            CoreController(socketPath: sockPath)
        }
        try await MainActor.run {
            try controller.start(enableEventTap: false)
        }
        defer {
            Task { @MainActor in
                await controller.stop()
            }
        }

        // Connect a real Unix Domain Socket client
        let fd = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        #expect(fd >= 0)
        defer { Darwin.close(fd) }

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(sockPath.utf8)
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: UInt8.self, capacity: 104) { buf in
                for (i, b) in pathBytes.enumerated() { buf[i] = b }
                buf[pathBytes.count] = 0
            }
        }
        let connectRes = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                Darwin.connect(fd, sockPtr, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        #expect(connectRes == 0)

        func sendRequest(_ req: RPCRequest) throws {
            var data = try JSONEncoder().encode(req)
            data.append(0x0A)
            data.withUnsafeBytes { raw in
                _ = Darwin.write(fd, raw.baseAddress!, data.count)
            }
        }

        var readBuffer = Data()
        func readNextLine() throws -> Data {
            var buf = [UInt8](repeating: 0, count: 4096)
            while true {
                if let nl = readBuffer.firstIndex(of: 0x0A) {
                    let line = Data(readBuffer[readBuffer.startIndex..<nl])
                    readBuffer.removeSubrange(readBuffer.startIndex...nl)
                    return line
                }
                let n = Darwin.read(fd, &buf, buf.count)
                #expect(n > 0)
                readBuffer.append(contentsOf: buf[0..<n])
            }
        }

        func readResponse(matching id: String) throws -> (RPCResponse, [RPCEvent]) {
            var events: [RPCEvent] = []
            for _ in 0..<10 {
                let line = try readNextLine()
                if let resp = try? JSONDecoder().decode(RPCResponse.self, from: line), resp.id == id {
                    return (resp, events)
                }
                if let evt = try? JSONDecoder().decode(RPCEvent.self, from: line) {
                    events.append(evt)
                }
            }
            throw RPCError(code: "TIMEOUT", message: "Did not receive matching response for \(id)")
        }

        // 1. Health check
        try sendRequest(RPCRequest(id: "1", method: "health"))
        let (healthResp, _) = try readResponse(matching: "1")
        #expect(healthResp.ok == true)
        #expect(healthResp.result?.objectValue?.string("version") == CoreController.version)
        #expect(healthResp.result?.objectValue?.string("safetyState") == "ready")

        try sendRequest(RPCRequest(id: "6", method: "voice.check_approval"))
        let (check, _) = try readResponse(matching: "6")
        #expect(check.result == .string("Takeover monitor inactive. Check freefall doctor."))
        try sendRequest(RPCRequest(id: "7", method: "voice.confirm"))
        let (confirm, _) = try readResponse(matching: "7")
        #expect(confirm.result == .bool(false))

        // 2. Hard stop -> emits safety.state_changed event and blocks input
        try sendRequest(RPCRequest(id: "2", method: "safety.stop", params: ["reason": .string("test_stop")]))
        let (stopResp, stopEvents) = try readResponse(matching: "2")
        #expect(stopResp.ok == true)
        #expect(stopResp.result?.objectValue?.string("state") == "stopped")

        // 3. Input injection MUST be rejected with STOPPED
        try sendRequest(RPCRequest(id: "3", method: "input.move", params: ["x": .double(100), "y": .double(100)]))
        let (blockedResp, blockedEvents) = try readResponse(matching: "3")
        #expect(blockedResp.ok == false)
        #expect(blockedResp.error?.code == RPCErrorCode.stopped)

        // Phase III-B: Stop keeps precedence over target verification.
        let expect: JSONValue = .object(["query": .object([:]), "target": .object([:])])
        try sendRequest(RPCRequest(id: "3b", method: "input.type", params: ["text": .string("x"), "expect": expect]))
        let (stoppedTyping, _) = try readResponse(matching: "3b")
        #expect(stoppedTyping.error?.code == RPCErrorCode.stopped)

        let allEvents = stopEvents + blockedEvents
        #expect(allEvents.contains(where: { $0.event == "safety.state_changed" }))

        // Voice must never reopen a stopped session or accept stale audio.
        for method in ["voice.open", "voice.play", "voice.read"] {
            try sendRequest(RPCRequest(id: method, method: method))
            let (response, _) = try readResponse(matching: method)
            #expect(response.error?.code == RPCErrorCode.stopped)
        }

        // 4. Unknown method returns structured UNKNOWN_METHOD error
        try sendRequest(RPCRequest(id: "4", method: "does.not.exist"))
        let (unknownResp, _) = try readResponse(matching: "4")
        #expect(unknownResp.ok == false)
        #expect(unknownResp.error?.code == RPCErrorCode.unknownMethod)

        // 5. Resume restores ready state
        try sendRequest(RPCRequest(id: "5", method: "safety.resume"))
        let (resumeResp, _) = try readResponse(matching: "5")
        #expect(resumeResp.ok == true)
        #expect(resumeResp.result?.objectValue?.string("state") == "ready")

        // Phase III-B: a malformed expectation is refused before any input is injected.
        try sendRequest(RPCRequest(id: "5b", method: "input.type", params: ["text": .string("x"), "expect": expect]))
        let (malformed, _) = try readResponse(matching: "5b")
        #expect(malformed.error?.code == RPCErrorCode.invalidParams)
        try sendRequest(RPCRequest(id: "5c", method: "app.activate", params: ["pid": .int(-1)]))
        let (badPid, _) = try readResponse(matching: "5c")
        #expect(badPid.error?.code == RPCErrorCode.invalidParams)

        // Clean stop & verify socket file removed
        await MainActor.run {
            controller.stopImmediate()
        }
        #expect(!FileManager.default.fileExists(atPath: sockPath))
    }

    @Test("AppLauncher resolves system app bundles and ignores unknown apps")
    func appLauncherResolvesBundles() {
        let notesURL = AppLauncher.resolveApplicationURL(named: "Notes")
        #expect(notesURL?.lastPathComponent == "Notes.app")

        let finderURL = AppLauncher.resolveApplicationURL(named: "Finder")
        #expect(finderURL?.lastPathComponent == "Finder.app")

        let unknownURL = AppLauncher.resolveApplicationURL(named: "DefinitelyNonexistentFreefallTestApp")
        #expect(unknownURL == nil)
    }
}

@Suite("Voice approvals")
struct VoiceApprovalTests {
    private func shift(_ sides: UInt64) -> CGEventFlags {
        CGEventFlags(rawValue: CGEventFlags.maskShift.rawValue | sides)
    }

    @Test("Rapid overlap in either order is latched only after release")
    func freshChord() {
        for (first, second, side) in [(56, 60, 2), (60, 56, 4), (56, 60, 0)] {
            var a = VoiceApproval(shiftHeld: false, start: 10)
            a.receive(key: Int64(first), flags: shift(UInt64(side)), timestamp: 11, userData: 0)
            a.receive(key: Int64(second), flags: shift(side == 0 ? 0 : 6), timestamp: 12, userData: 0)
            a.receive(key: Int64(second), flags: shift(UInt64(side)), timestamp: 13, userData: 0)
            #expect(a.phase == .both)
            a.receive(key: Int64(first), flags: [], timestamp: 14, userData: 0)
            #expect(a.phase == .approved)
            a.cancel()
            #expect(a.phase == .cancelled)
        }
    }

    @Test("Pre-held, stale, tagged and separate Shift presses cannot approve")
    func invalidChords() {
        var a = VoiceApproval(shiftHeld: true, start: 10)
        a.receive(key: 60, flags: shift(6), timestamp: 11, userData: 0)
        #expect(a.phase == .releaseFirst)
        a.receive(key: 60, flags: [], timestamp: 12, userData: 0)
        a.receive(key: 56, flags: shift(2), timestamp: 9, userData: 0)
        a.receive(key: 56, flags: shift(2), timestamp: 13, userData: kFreefallEventUserData)
        #expect(a.timeoutMessage == "Only right Shift detected.")
        for key: Int64 in [56, 60] {
            a.receive(key: key, flags: .maskShift, timestamp: 14, userData: 0)
            a.receive(key: key, flags: [], timestamp: 15, userData: 0)
        }
        #expect(a.phase == .ready)
        #expect(a.timeoutMessage.contains("without a fresh overlapping press"))
    }
}
