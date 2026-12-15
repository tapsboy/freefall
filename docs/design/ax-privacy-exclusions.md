# Design: extend privacy exclusions to Accessibility context

Status: **Proposal for review. Not implemented.** Revised 2026-12-15 after design review.
Scope: `--exclude BUNDLE_ID` for `inspect`, `coach`, `run` and `voice`.

Throughout, **Today** describes `main` (pixel-only exclusion) and **Proposed** describes this design.

## 1. Where we are today

`--exclude` reaches `capture.configure` as `excludedBundleIDs`. `Capture.swift` builds an
`SCContentFilter` that removes those apps' windows, plus `freefall-core`'s own HUD, from captured
frames. Nothing else consults the list.

Accessibility data still flows out of `freefall-core` for excluded apps:

| Path | What leaves the daemon for an excluded app today |
| --- | --- |
| `ax.snapshot` (agent, coach, voice prefetch, `inspect`) | App name, bundle ID, window title, and up to 250 elements with titles, descriptions and **values** when the app is frontmost. Electron/Chromium apps also get `AXManualAccessibility` turned on. |
| `ax.element_at` (guardrail layer 2, `inspect --at`) | Role, title, description and value of whatever is under the point, including an excluded window over a non-excluded app. |
| `ax.press` | Presses cached elements, which can belong to an excluded app if it was frontmost at snapshot time. |
| `brain/prompts.py` | Puts frontmost app name, bundle ID, window title and element labels into the model prompt. |
| `guardrails.py`, `cli.py` | Shows `target_label` in the terminal confirmation panel. |
| Traces (`ax_before`) | Bundle ID, roles and frames of focused or targeted nodes. No text values. |

Three behaviours matter for safety, not only privacy:

1. **The model can see through an excluded window.** `SCContentFilter(excludingApplications:)`
   composites the screen *without* those windows, so the frame shows what is behind them. A plan
   grounded on that frame can point at coordinates that actually land on the excluded window.
2. **Redacting AX alone would blind a guardrail.** Layer 2 reads the label under a click. If an
   excluded app's label is withheld, a *Delete* button in that app no longer triggers review.
3. **Exclusions are sticky and global.** `capture.configure` only replaces the list when the key
   is present. `FreefallAgent.configure_capture` sends `list(ids) or None`, so a run *without*
   `--exclude` keeps the previous run's list, and nothing can clear it short of restarting the
   daemon. The list is also shared by every client of the daemon, and any client can replace it.

## 2. Proposed semantics

One rule: **an excluded app is opaque and untouchable.** Freefall neither reads it nor acts on it,
and it tells the model and the user that something is there instead of pretending it isn't.

### 2.1 Policy ownership: per connection, enforced as a union

| | Today | Proposed |
| --- | --- | --- |
| Where the list lives | `CaptureConfig`, one per daemon | `PrivacyPolicy` in `CoreController`, consulted by `Capture`, `AccessibilityInspector` and every input path |
| Who can change it | Any client, replacing it for everyone | Each connection owns **its own** set |
| What is enforced | The last list written | The **union** of the sets of all live connections, plus an optional daemon baseline from `--exclude` at daemon start |
| Clearing | Impossible without a restart | A connection clears only its own set (`privacy.configure` with `[]`) |
| Disconnect | No effect | The connection's set is removed and the union recomputed |

- A client with no exclusions can never weaken another client's. Overlapping sessions (for
  example `voice` and `run` against one daemon) get the strictest combined policy.
- `privacy.status` returns the caller's own set, the number of entries in the effective union, and
  the current **policy generation** (§2.5). It does not list other clients' bundle IDs.
- Every change to the effective union broadcasts `privacy.changed { generation }`.
- Membership is by **owning process**. Resolve the pid to `NSRunningApplication.bundleIdentifier`
  and match **exactly**. An optional, explicit `prefix.*` form (for example `com.1password.*`)
  covers helper processes. There is no implicit fuzzy matching.
- If any exclusion is configured, a pid whose bundle cannot be resolved (exited or anonymous)
  counts as **excluded**. This fails closed.
- `capture.configure { excludedBundleIDs }` stays as a compatibility alias for the caller's own
  set. Python sends its set on every session start, including an empty one.

### 2.2 Reading: redact by owner, mask what is hidden

| RPC | Today | Proposed |
| --- | --- | --- |
| `ax.snapshot`, frontmost excluded | Full tree | `{ "excluded": true, "pid", "windowFrame", "generation" }`. No name, bundle ID, title or elements. Leaves `AXManualAccessibility` untouched and clears the id cache. |
| `ax.snapshot`, other frontmost app | Full tree | Same, minus any element whose `AXUIElementGetPid` resolves to an excluded app (sheets, embedded helper views). |
| `ax.element_at`, `ax.target` | Full element | `{ "excluded": true, "frame" }` when the hit element's owner **or** the topmost on-screen window at that point is excluded. `ax.target` with `bind` refuses (`EXCLUDED_TARGET`). |
| `capture.snapshot` / stream | Excluded windows removed; content behind them shown | Excluded windows **masked opaque by default**, and `occluded: [rect]` returned in canonical points |

**Masking (default).** After capture, fill the *visible* region of each excluded window with a
solid colour. The model then sees that something is there and cannot plan against controls hidden
behind it.

- Visible region: walk `CGWindowListCopyWindowInfo` front to back on the captured display. Each
  excluded window contributes its bounds minus the union of non-excluded windows above it. Only
  bounds, layer and owner pid are read, never titles.
- Display scaling: convert canonical points to capture pixels with `CoordinateMapper` (the same
  path as frames). Round outward and pad by one capture pixel so no edge leaks at 2× or under
  `SCStreamConfiguration` downscaling.
- Keep excluding the windows in `SCContentFilter` as today **and** mask their region. A misaligned
  mask then exposes composited background, never the excluded app's own pixels. Excluding the HUD
  is unchanged.

**Fallback when bounds or ownership are unavailable.** If the window list fails, a window on the
captured display has an unresolvable owner while exclusions are configured, or the visible region
cannot be computed:

1. Mask the full bounds of every window whose owner is excluded or unknown. Over-masking is safe.
2. If even bounds are unavailable, return the frame **without an image** and with
   `"privacy": "unverified"`. Python treats that as "cannot see the screen": coach says so, and run
   mode stops planning.
3. Until a later frame verifies cleanly, pointer input is refused with `EXCLUDED_TARGET` (§2.3).

Composited exclusion (today's behaviour) stays available as `privacy.configure { mask: false }`.
It is documented as unsafe for grounding.

### 2.3 Acting: refuse at the last moment, in Swift

New error `EXCLUDED_TARGET`. Checks run in `CoreController` immediately before injection, after
the Yield/Stop gate so those keep precedence, and alongside the Phase III-B target checks (#9).
They use the **actual** injection location, not the frontmost app.

| Input | Today | Proposed: refused when |
| --- | --- | --- |
| `input.click` (all buttons, including the #9 AXPress click fallback) | Never | The topmost window at the click point (window list, so it works when AX fails) or the AX hit element is excluded or unknown. Checked after the reticle await, at the same moment as the #9 hit-test. |
| `input.drag` | Never | The start point, the end point, **or any point along the path** lies in an excluded window's visible region. Sample the path at the injector's step size, because intermediate `mouseDragged` events deliver drag-over and spring-loading to whatever they cross. |
| `input.scroll` with a point | Never | The window under that point is excluded or unknown. |
| `input.scroll` without a point | Never | The window under the **current pointer location** (`CGEvent` location) is excluded or unknown. Scroll events go to the window under the pointer, so the frontmost app does not establish where they land. |
| `input.type`, `input.key` | Never | The frontmost app, or the owner of its focused control, is excluded. |
| `ax.press` | Never | The cached element's owner is excluded. |
| `app.activate` (#9, terminal confirmation restore) | n/a | The target pid is excluded. A restore never brings an excluded app forward. |
| `app.open` | Never | The resolved bundle is excluded. This stays blocked until the user removes the exclusion; a spoken or typed request cannot override it. |
| `input.move` | Never | Allowed. Hover can show tooltips but changes nothing and reveals nothing to Freefall. |

This is what guarantees that an exclusion **cannot cause the agent to act on an unintended
target**. Even when the model plans on stale or masked content, or a guardrail lacks a label, the
input never reaches the excluded app. An excluded target also fails `ax.target` binding, so a
Phase III-B approval can never be bound to it.

### 2.4 Python

- `AXSnapshot.excluded`. Prompts say *"The frontmost app is excluded from Freefall for privacy.
  Do not plan actions in it."* without naming it. Run mode ends with `status="declined"` and
  *"The frontmost app is excluded."* rather than planning blind. Coach and voice answer that they
  cannot see that app.
- `CapturedFrame.occluded` is listed in the prompt as regions to avoid. Coach drops annotations
  inside them (after AX snapping), so the HUD never points at an excluded window.
- `EXCLUDED_TARGET` is a refusal: record it, do not retry the same action, and re-plan once.
  Repeated refusals end the task.
- Traces record `"excluded": true` and nothing else for excluded snapshots or targets.

### 2.5 Policy changes invalidate everything derived from earlier observations

The effective policy carries a **generation** that increments on every change. Every
`ax.snapshot`, `ax.element_at`, `ax.target` binding and captured frame reports the generation it
was produced under.

| State | Proposed behaviour when the generation changes |
| --- | --- |
| AX id cache (`ax.press`) | Cleared in Swift. Old ids return `TARGET_UNVERIFIED`. |
| Phase III-B bindings and pending `expect` | Dropped in Swift. Dispatch with an older binding returns `TARGET_UNVERIFIED`, so nothing approved under the old policy runs. |
| Pending HUD approval (`voice.confirm`) | Cancelled ("Privacy settings changed"). |
| Prefetched frames and AX (voice onset prefetch, coach follow) | Discarded by Python when their generation is older than the latest `privacy.changed`. |
| In-flight model results | Plans and coach answers built from older observations are discarded before dispatch, annotation or speech. Swift also refuses input carrying an older generation. |
| Coaching history | Cleared when an exclusion is **added**, because earlier turns may contain content from the newly excluded app. Removing an exclusion keeps history. |
| Traces | A trace file records the generation of each step. No retroactive rewriting. |

The voice items (cancel the current turn, discard the prefetch, clear history) need small
`voice.py` changes. They will be agreed with the owner of the Phase III-A voice work before
implementation.

## 3. Limitations to state plainly

Exclusion is **by app process**, best effort, and a privacy aid rather than a security boundary:

- **Content shown by other processes is not covered.** Examples: notification banners
  (`NotificationCenter`), Spotlight results, Quick Look, share sheets, the Dock and app switcher,
  Mission Control, Open/Save panels hosted out of process, and browser-based password managers or
  extensions that run inside a non-excluded browser.
- **Data the user moves into a non-excluded app is visible.** Pasted text, typed text and the
  clipboard are not tracked.
- **Helper processes need explicit entries.** Many apps render UI from helpers with different
  bundle IDs. The `prefix.*` form helps, but each app needs checking.
- **Menu bar and status items.** Whether excluded apps' menus and status items are captured and
  masked, and whether AX hit-testing reports them, must be verified per macOS version.
- **Timing.** Checks happen immediately before injection, but the window server can change
  ownership between the check and event delivery (milliseconds). Exclusions narrow that window;
  they cannot close it.
- **Masking cost and accuracy.** Visible-region computation depends on the window list matching
  what was captured. Rapid window movement between capture and masking can leave a small edge of
  background (never the excluded app's pixels, which stay filtered). Padding reduces this, and
  input refusal does not depend on the mask.
- **Secure text fields** are already hidden by macOS (`AXSecureTextField` has no value). That is
  independent of this feature.
- **Coverage gaps fail closed.** With exclusions configured, an unresolvable owner blocks input
  and may withhold a frame. That can refuse legitimate actions on transient system UI.

## 4. Test plan (deterministic first)

**Swift, pure** (owner lookups, window lists and clocks injected as closures, so no permissions
are needed):

- `PrivacyPolicy` matching: exact, `prefix.*`, unresolvable pid.
- Union of connection sets, clearing one connection's set, disconnect removal, baseline retention.
- Visible-region masking with overlapping windows (excluded under, over and between non-excluded
  windows), at 1× and 2×, and after downscaling. Rounding outward, padding, and the full-bounds and
  no-image fallbacks.
- The §2.3 input decision table, including drag paths that cross an excluded window without
  starting or ending in it, coordinate-free scrolling with the pointer over an excluded window
  while a non-excluded app is frontmost, the AXPress click fallback, and `app.activate`.
- Generation bumps clear the id cache and bindings, and an older generation is refused.

**Swift, live UDS:**

- Two connections: A sets exclusions, B connects with none and sets `[]`, and A's exclusions stay
  enforced. B disconnects with no change. A disconnects and the policy is cleared.
- `EXCLUDED_TARGET` ranks below Yield/Stop.
- `privacy.changed` is broadcast to both connections.

**Python:**

- Prompts never contain the excluded app's name, title or labels.
- Run mode declines when the frontmost app is excluded.
- A planned click inside an `occluded` rect is refused without injection.
- Coach drops annotations in occluded regions.
- Traces contain only `excluded: true`.
- An exclusion added **between capture and dispatch** refuses the dispatch.
- An exclusion added **during a voice turn** discards the prefetch and the answer, and clears
  coaching history (with the voice owner).

**Live (maintainers):**

- An excluded app frontmost, partly overlapping, behind, and on a secondary scaled display.
- A helper-process app.
- Notification banners from an excluded app (documented as not covered).

## 5. Rollout

Each step lists what is true on `main` until it lands.

1. **Policy ownership.** Per-connection sets, union enforcement, `privacy.configure` and
   `privacy.status`, generation counter, and `privacy.changed`.
   *Today: one sticky daemon-wide list that any client can replace and nobody can clear.*
2. **Input refusal (`EXCLUDED_TARGET`).** The full §2.3 table, plus cache and binding
   invalidation on generation changes. This is the safety-critical part and lands before any
   redaction or masking.
   *Today: input is never refused for exclusions.*
3. **Opaque masking with fallbacks** (§2.2), on by default.
   *Today: excluded windows are removed and the content behind them is shown to the model.*
4. **AX redaction, prompts and traces** (§2.2, §2.4).
   *Today: excluded apps' AX data reaches Python, prompts and the confirmation panel.*
5. **Voice invalidation** (§2.5), coordinated with the voice owner.
   *Today: voice prefetch and history are unaffected by exclusions.*

Until step 4 ships, the README must continue to say that `--exclude` filters screenshot pixels
only.
