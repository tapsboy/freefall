import Foundation
import Testing
@testable import FreefallCoreLib

/// Phase III-B: an approved action must be refused when its target changed inside the same app.
@Suite("Stale target protection")
struct TargetGuardTests {
    private let window = AXRect(x: 0, y: 0, width: 1200, height: 800)
    private let editor = TargetElement(pid: 42, role: "AXTextArea", label: "Note body", frame: AXRect(x: 300, y: 100, width: 800, height: 600))
    private let delete = TargetElement(pid: 42, role: "AXButton", label: "Delete Note", frame: AXRect(x: 300, y: 200, width: 100, height: 30))

    private func observation(
        pid: Int32 = 42,
        bundle: String? = "com.apple.Notes",
        title: String? = "Scratch note",
        frame: AXRect? = AXRect(x: 0, y: 0, width: 1200, height: 800),
        focused: TargetElement? = nil,
        element: TargetElement? = nil
    ) -> TargetObservation {
        TargetObservation(pid: pid, bundleId: bundle, windowTitle: title, windowFrame: frame, focused: focused, element: element)
    }

    @Test("Identical observation passes and sub-point jitter is tolerated")
    func unchanged() {
        let expected = observation(focused: editor, element: delete)
        #expect(TargetGuard.mismatch(expected: expected, observed: expected) == nil)
        let jitter = AXRect(x: 0.5, y: 1, width: 1200, height: 799)
        #expect(TargetGuard.mismatch(expected: expected, observed: observation(frame: jitter, focused: editor, element: delete)) == nil)
    }

    @Test("Switching documents in the same window is refused")
    func documentSwitch() {
        let expected = observation(element: delete)
        let other = observation(title: "Tax records", element: delete)
        #expect(TargetGuard.mismatch(expected: expected, observed: other) == "The window or document changed.")
    }

    @Test("Switching to another window of the same app is refused even with the same title")
    func windowSwitch() {
        let expected = observation(element: delete)
        let second = observation(frame: AXRect(x: 80, y: 60, width: 900, height: 700), element: delete)
        #expect(TargetGuard.mismatch(expected: expected, observed: second) == "The window or document changed.")
    }

    @Test("A different focused control is refused, including focus appearing or disappearing")
    func focusedControlSwitch() {
        let search = TargetElement(pid: 42, role: "AXSearchField", label: "Search", frame: AXRect(x: 20, y: 10, width: 200, height: 24))
        let expected = observation(focused: editor)
        #expect(TargetGuard.mismatch(expected: expected, observed: observation(focused: search)) == "The focused control changed.")
        #expect(TargetGuard.mismatch(expected: expected, observed: observation(focused: nil)) == "The focused control changed.")
        #expect(TargetGuard.mismatch(expected: observation(focused: nil), observed: observation(focused: editor)) == "The focused control changed.")
    }

    @Test("A different element under the point is refused")
    func elementChange() {
        let archive = TargetElement(pid: 42, role: "AXButton", label: "Archive", frame: delete.frame)
        let moved = TargetElement(pid: 42, role: "AXButton", label: "Delete Note", frame: AXRect(x: 300, y: 260, width: 100, height: 30))
        let expected = observation(element: delete)
        #expect(TargetGuard.mismatch(expected: expected, observed: observation(element: archive)) == "The target element changed.")
        #expect(TargetGuard.mismatch(expected: expected, observed: observation(element: moved)) == "The target element changed.")
        #expect(TargetGuard.mismatch(expected: expected, observed: observation(element: nil)) == "The target element changed.")
    }

    @Test("An element from another process under the point is refused")
    func foreignElement() {
        let overlay = TargetElement(pid: 7, role: delete.role, label: delete.label, frame: delete.frame)
        #expect(TargetGuard.mismatch(expected: observation(element: delete), observed: observation(element: overlay)) == "The target element changed.")
    }

    @Test("Another frontmost app is refused")
    func appSwitch() {
        let expected = observation()
        #expect(TargetGuard.mismatch(expected: expected, observed: observation(pid: 43)) == "The frontmost app changed.")
        #expect(TargetGuard.mismatch(expected: expected, observed: observation(bundle: "com.apple.TextEdit")) == "The frontmost app changed.")
    }

    @Test("Expectation round-trips through the RPC encoding and rejects malformed input")
    func decoding() throws {
        let expectation = TargetExpectation(query: TargetQuery(x: 350, y: 215), target: observation(focused: editor, element: delete))
        let decoded = try TargetGuard.decode(try JSONValue.fromEncodable(expectation))
        #expect(decoded == expectation)
        #expect(throws: RPCError.self) { try TargetGuard.decode(.object(["query": .object([:])])) }
    }
}
