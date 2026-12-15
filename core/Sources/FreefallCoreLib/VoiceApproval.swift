import AppKit

/// Collect Shift transitions only while a single approval prompt is visible.
/// Latch the result so even a full chord between HUD refreshes is observed.
struct VoiceApproval: Sendable {
    enum Phase: String {
        case releaseFirst = "Release both Shift keys before starting"
        case ready = "Hold left Shift, add right Shift, then release both"
        case left = "Left Shift held · Add right Shift"
        case right = "Right Shift held · Add left Shift"
        case both = "Both Shift keys detected · Release both"
        case cancelled
        case approved = "Both Shift keys released"
    }

    private(set) var phase: Phase
    private(set) var sawLeft = false
    private(set) var sawRight = false
    private let start: UInt64

    init(shiftHeld: Bool, start: UInt64) {
        self.phase = shiftHeld ? .releaseFirst : .ready
        self.start = start
    }

    mutating func cancel() { phase = .cancelled }

    mutating func receive(key: Int64, flags: CGEventFlags, timestamp: UInt64, userData: Int64) {
        guard timestamp >= start, userData != kFreefallEventUserData,
              key == 56 || key == 60, phase != .approved, phase != .cancelled else { return }
        if key == 56 { sawLeft = true } else { sawRight = true }
        if !flags.contains(.maskShift) {
            phase = phase == .both ? .approved : .ready
            return
        }
        guard phase != .releaseFirst, phase != .both else { return }

        // The aggregate Shift flag remains set when either side is held.
        // Use the side-specific NX_DEVICELSHIFTKEYMASK / NX_DEVICERSHIFTKEYMASK
        // when supplied, otherwise require distinct key transitions without a release.
        let sides = flags.rawValue & 0x06
        let otherHeld = (phase == .left && key == 60) || (phase == .right && key == 56)
        if otherHeld && (sides == 0 || sides == 0x06) {
            phase = .both
        } else if sides == 0 || sides == (key == 56 ? 0x02 : 0x04) {
            phase = key == 56 ? .left : .right
        } else {
            phase = .releaseFirst
        }
    }

    var timeoutMessage: String {
        if phase == .both { return "Timed out waiting for both Shift keys to be released." }
        if sawLeft && sawRight { return "Both keys seen without a fresh overlapping press and release." }
        if sawLeft { return "Only left Shift detected." }
        if sawRight { return "Only right Shift detected." }
        return "No Shift events detected. Check Input Monitoring and Accessibility."
    }
}

extension VoiceSession {
    func confirm(_ request: RPCRequest, owner: Int, core: CoreController) async -> String {
        let checking = request.method == "voice.check_approval"
        let audio = active
        let generation = request.params?.int("generation")
        let text: String
        if checking {
            guard audio == nil else { return "Stop voice before running the approval check." }
            text = "Approval test only · No task will run"
        } else {
            guard let audio, audio.owner == owner, audio.generation == generation,
                  let task = request.params?.string("text"), !task.isEmpty, task.count <= 320
            else { return "Invalid or stale approval request." }
            text = task
        }
        guard core.input.safetyState == .ready else { return "Control paused. Run uv run freefall safety resume when ready." }
        guard core.input.isEventTapActive else { return "Takeover monitor inactive. Check freefall doctor." }
        guard let pid = NSWorkspace.shared.frontmostApplication?.processIdentifier,
              core.input.beginApproval() else { return "Approval unavailable or already pending." }

        // Phase III-B: the user reviews the target that is focused now. A document, window or
        // focused-control switch inside the same app cancels the approval instead of carrying
        // it over to whatever is in front afterwards.
        let focusAtStart = core.accessibility.focusIdentity()
        let reviewed = try? core.accessibility.observeTarget(TargetQuery()).1
        var tick = 0

        var prompt = ""
        defer {
            core.input.endApproval()
            if core.input.safetyState == .ready && core.overlay.isShowingApproval(prompt) {
                core.overlay.setMode(.idle)
            }
        }
        let deadline = ContinuousClock.now + .seconds(12)
        while ContinuousClock.now < deadline {
            guard active === audio, checking || audio?.generation == generation,
                  core.isConnected(owner), core.input.safetyState == .ready, core.input.isEventTapActive,
                  prompt.isEmpty || core.overlay.isShowingApproval(prompt),
                  NSWorkspace.shared.frontmostApplication?.processIdentifier == pid,
                  let approval = core.input.pendingApproval, approval.phase != .cancelled else { return "Approval cancelled." }
            tick += 1
            if tick % 6 == 0 || approval.phase == .approved,
               core.accessibility.focusIdentity() != focusAtStart {
                return "The window, document or focused control changed during review. Approval cancelled."
            }
            if tick % 6 == 0 || approval.phase == .approved,
               let reason = TargetGuard.reviewMismatch(
                   start: reviewed, now: try? core.accessibility.observeTarget(TargetQuery()).1) {
                return reason
            }
            if approval.phase == .approved { return "approved" }
            let updated = "\(approval.phase.rawValue) · Move mouse to cancel\n\(text)"
            if prompt != updated {
                prompt = updated
                core.overlay.setMode(.active, message: prompt)
            }
            do { try await Task.sleep(for: .milliseconds(35)) } catch { return "Approval cancelled." }
        }
        return core.input.pendingApproval?.timeoutMessage ?? "Approval expired."
    }
}
