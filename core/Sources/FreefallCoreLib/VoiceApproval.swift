import AppKit

/// Require a fresh two-key chord and release before injecting any input.
/// A held chord must never approve a second request.
struct VoiceApproval {
    private enum Phase { case waitingForRelease, armed, pressed }
    private var phase = Phase.waitingForRelease

    mutating func update(left: Bool, right: Bool) -> Bool {
        if !left && !right {
            let approved = phase == .pressed
            phase = .armed
            return approved
        }
        if phase == .armed && left && right { phase = .pressed }
        return false
    }
}

extension VoiceSession {
    /// Poll physical modifiers without stealing focus from the target application.
    func confirm(_ request: RPCRequest, owner: Int, core: CoreController) async -> Bool {
        guard let audio = active, audio.owner == owner, !audio.confirming,
              let generation = request.params?.int("generation"), audio.generation == generation,
              let text = request.params?.string("text"), !text.isEmpty, text.count <= 320,
              core.input.safetyState == .ready, core.input.isEventTapActive,
              let pid = NSWorkspace.shared.frontmostApplication?.processIdentifier else { return false }
        audio.confirming = true
        let prompt = "Approve with both Shift keys, then release · Move mouse to cancel\n" + text
        core.overlay.setMode(.active, message: prompt)
        defer {
            audio.confirming = false
            if core.input.safetyState == .ready && core.overlay.isShowingApproval(prompt) {
                core.overlay.setMode(.idle)
            }
        }
        let deadline = ContinuousClock.now + .seconds(12)
        var approval = VoiceApproval()
        while ContinuousClock.now < deadline {
            guard active === audio, audio.generation == generation, core.isConnected(owner),
                  core.input.safetyState == .ready, core.input.isEventTapActive,
                  core.overlay.isShowingApproval(prompt),
                  NSWorkspace.shared.frontmostApplication?.processIdentifier == pid else { return false }
            if approval.update(left: CGEventSource.keyState(.hidSystemState, key: 56),
                               right: CGEventSource.keyState(.hidSystemState, key: 60)) {
                return true
            }
            do { try await Task.sleep(for: .milliseconds(35)) } catch { return false }
        }
        return false
    }
}
