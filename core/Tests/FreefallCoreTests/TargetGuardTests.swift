import Foundation
import Testing
import os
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

    // MARK: Native identity (Codex review of #9)

    private func ref(_ name: String) -> NativeRef { NativeRef(name as NSString) }

    private func identity(
        window: String? = "win-A", document: String? = nil, focused: String? = "editor",
        digest: Int? = 1, selection: [String]? = nil, element: String? = "delete", drop: String? = nil
    ) -> NativeIdentity {
        NativeIdentity(
            window: window.map(ref), document: document, focused: focused.map(ref), focusedValueDigest: digest,
            selection: selection?.map(ref), element: element.map(ref), drop: drop.map(ref)
        )
    }

    private let click = TargetQuery(x: 350, y: 215)
    private let typing = TargetQuery(keyboard: true)

    @Test("Identical-looking windows differ by native identity")
    func identicalWindows() {
        #expect(TargetGuard.nativeMismatch(bound: identity(), now: identity(), query: click) == nil)
        #expect(TargetGuard.nativeMismatch(bound: identity(), now: identity(window: "win-B"), query: click) == "A different window is in front.")
    }

    @Test("A document swapped into a reused editor or list selection is refused")
    func reusedEditor() {
        #expect(TargetGuard.nativeMismatch(bound: identity(), now: identity(digest: 2), query: typing) == "The document or selection changed.")
        #expect(TargetGuard.nativeMismatch(bound: identity(selection: ["row-1"]), now: identity(selection: ["row-2"]), query: click)
            == "The document or selection changed.")
        #expect(TargetGuard.nativeMismatch(bound: identity(document: "file:///a"), now: identity(document: "file:///b"), query: click)
            == "The document changed.")
    }

    @Test("Keyboard input needs a focused control at binding and at dispatch")
    func keyboardNeedsFocus() {
        #expect(TargetGuard.bindingRefusal(query: typing, identity: identity(focused: nil)) != nil)
        #expect(TargetGuard.nativeMismatch(bound: identity(), now: identity(focused: nil), query: typing) != nil)
        // Two missing values must never compare equal for keyboard input.
        #expect(TargetGuard.nativeMismatch(bound: identity(focused: nil), now: identity(focused: nil), query: typing) != nil)
    }

    @Test("Binding requires a focused window and every requested element")
    func bindingNeedsEvidence() {
        #expect(TargetGuard.bindingRefusal(query: click, identity: identity(window: nil)) != nil)
        #expect(TargetGuard.bindingRefusal(query: click, identity: identity(element: nil)) != nil)
        #expect(TargetGuard.bindingRefusal(query: TargetQuery(x: 1, y: 2, toX: 3, toY: 4), identity: identity()) != nil)
        #expect(TargetGuard.bindingRefusal(query: TargetQuery(x: 1, y: 2, toX: 3, toY: 4), identity: identity(drop: "folder")) == nil)
    }

    @Test("The element under each injection point must be the bound element")
    func injectionPoints() {
        let bound = identity(drop: "folder")
        #expect(TargetGuard.injectionMismatch(bound: bound, start: .some(ref("delete"))) == nil)
        // AXPress fallback: the cached element is intact but another element now sits at its center.
        #expect(TargetGuard.injectionMismatch(bound: bound, start: .some(ref("element-4"))) != nil)
        #expect(TargetGuard.injectionMismatch(bound: bound, start: .some(nil)) != nil)
        #expect(TargetGuard.injectionMismatch(bound: bound, start: .some(ref("delete")), end: .some(ref("trash")))
            == "The element at the drop point is not the approved drop target.")
        #expect(TargetGuard.injectionMismatch(bound: bound, start: .some(ref("delete")), end: .some(ref("folder"))) == nil)
    }

    @Test("Bindings expire and only match the query they were bound for")
    func bindingsLifetime() {
        let clock = OSAllocatedUnfairLock(initialState: ContinuousClock.now)
        let bindings = TargetBindings(now: { clock.withLock { $0 } })
        let token = bindings.bind(query: click, identity: identity())
        #expect(bindings.identity(token: token, query: click) == identity())
        #expect(bindings.identity(token: token, query: TargetQuery(x: 1, y: 1)) == nil)
        #expect(bindings.identity(token: "forged", query: click) == nil)
        clock.withLock { $0 += .seconds(61) }
        #expect(bindings.identity(token: token, query: click) == nil)
        let fresh = bindings.bind(query: click, identity: identity())
        bindings.removeAll()
        #expect(bindings.identity(token: fresh, query: click) == nil)
    }

    @Test("A reviewed AX press uses the bound element even after the id cache is replaced")
    func reviewedPressUsesBoundElement() throws {
        let approved = ref("delete-button")
        let bound = NativeIdentity(window: ref("w"), element: approved)
        // Simulates another ax.snapshot renumbering the cache between verification and press:
        // the cache now maps id 4 to a different element, but the press never consults it.
        var cache: [Int: NativeRef] = [4: ref("approved-elsewhere")]
        cache[4] = ref("impostor")
        let pressed = try TargetGuard.pressReference(query: TargetQuery(id: 4), id: 4, bound: bound)
        #expect(pressed == approved && pressed != cache[4])

        #expect(throws: RPCError.self) {  // dispatched id differs from the approved query
            _ = try TargetGuard.pressReference(query: TargetQuery(id: 4), id: 5, bound: bound)
        }
        #expect(throws: RPCError.self) {  // no native element was bound
            _ = try TargetGuard.pressReference(query: TargetQuery(id: 4), id: 4, bound: NativeIdentity(window: ref("w")))
        }
    }

    @Test("Initial approval is cancelled when a reused editor shows another document")
    func initialReviewChecksDocument() {
        let start = NativeIdentity(window: ref("w"), document: "file:///a", focused: ref("editor"),
                                   focusedValueDigest: 1, selection: [ref("row1")])
        #expect(TargetGuard.reviewMismatch(start: start, now: start) == nil)
        var swapped = start
        swapped.focusedValueDigest = 2
        #expect(TargetGuard.reviewMismatch(start: start, now: swapped) != nil)
        swapped = start
        swapped.document = "file:///b"
        #expect(TargetGuard.reviewMismatch(start: start, now: swapped) != nil)
        swapped = start
        swapped.selection = [ref("row2")]
        #expect(TargetGuard.reviewMismatch(start: start, now: swapped) != nil)
        #expect(TargetGuard.reviewMismatch(start: start, now: nil) != nil)  // lost the target
    }

    @Test("A second approval of one action binds only the target the first approval covered")
    func continuityAcrossApprovals() {
        let query = TargetQuery(keyboard: true)
        let original = NativeIdentity(window: ref("A"), focused: ref("list"), selection: [ref("row1")])
        #expect(TargetGuard.continuityMismatch(original: original, now: original, query: query) == nil)
        var other = original
        other.window = ref("B")  // window switch between prompts
        #expect(TargetGuard.continuityMismatch(original: original, now: other, query: query) != nil)
        other = original
        other.selection = [ref("row2")]  // same window, different selected file
        #expect(TargetGuard.continuityMismatch(original: original, now: other, query: query) != nil)
    }
}
