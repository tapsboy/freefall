# Design: extend privacy exclusions to Accessibility context

Status: **Proposal for review. Not implemented.** (2026-12-15)
Scope: `--exclude BUNDLE_ID` for `inspect`, `coach`, `run` and `voice`.

## 1. Where we are today

`--exclude` reaches `capture.configure` as `excludedBundleIDs`. `Capture.swift` builds an
`SCContentFilter` that removes those apps' windows, plus `freefall-core`'s own HUD, from captured
frames. Nothing else consults the list.

Accessibility data still flows out of `freefall-core` for excluded apps:

| Path | What leaves the daemon for an excluded app |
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
   daemon. The list is also shared by every client of the daemon.

## 2. Proposed semantics

One rule: **an excluded app is opaque and untouchable.** Freefall neither reads it nor acts on it,
and it tells the model and the user that something is there instead of pretending it isn't.

### 2.1 Single source of truth in Swift

- Move the list out of `CaptureConfig` into a `PrivacyPolicy` value owned by `CoreController`,
  consulted by `Capture`, `AccessibilityInspector` and the input path.
- Membership is by **owning process**: resolve a pid to `NSRunningApplication.bundleIdentifier`
  and match **exactly**. An optional, explicit `prefix.*` form (for example `com.1password.*`)
  covers helper processes. No implicit fuzzy matching.
- A pid whose bundle cannot be resolved (exited or anonymous) counts as **excluded** whenever
  any exclusion is configured. Fail closed.
- Keep `capture.configure { excludedBundleIDs }` for compatibility and add
  `privacy.configure { excludedBundleIDs }` and `privacy.status`. An empty list explicitly
  clears the policy. Python sends the list on every session start, including an empty list, so
  exclusions no longer leak from one run into the next.

### 2.2 Reading: redact by owner, never silently

| RPC | Excluded behaviour |
| --- | --- |
| `ax.snapshot`, frontmost excluded | Returns `{ "excluded": true, "pid", "windowFrame" }` with **no** app name, bundle ID, title or elements, and does not touch `AXManualAccessibility`. Clears the id cache so no stale ids remain pressable. |
| `ax.snapshot`, other frontmost app | Unchanged, but drops any element whose `AXUIElementGetPid` resolves to an excluded app (sheets, embedded views from helpers). |
| `ax.element_at` | Returns `{ "excluded": true, "frame" }` when the hit element's owner, **or** the topmost on-screen window at that point, is excluded. |
| `capture.snapshot` / stream | Unchanged pixel exclusion, plus a new `occluded: [rect]` list of excluded on-screen windows in canonical points (from `CGWindowListCopyWindowInfo`: bounds and owner pid only, no titles). |

Option to review: instead of compositing what is behind, **paint `occluded` rects as solid
blocks** in the JPEG (a cheap CoreGraphics fill after capture). The model then cannot be misled by
hidden content. It also stops seeing anything behind an excluded window, which is the intent.

### 2.3 Acting: refuse at the last moment, in Swift

New error `EXCLUDED_TARGET`. Checks run in `CoreController` right before injection, after the
Yield/Stop gate so those keep precedence:

| Input | Refused when |
| --- | --- |
| `input.click`, `input.drag` (start **and** end), `input.scroll` with a point | The topmost window at the point (window list, not AX, so it works when AX fails) or the AX hit element belongs to an excluded app. |
| `input.type`, `input.key`, `input.scroll` without a point | The frontmost app is excluded (keyboard input goes to it). |
| `ax.press` | The cached element's owner is excluded. |
| `app.open` | The resolved bundle is excluded. Opening it would put private content in front of an agent that cannot see or act on it. *Open question: allow when the user explicitly asks?* |
| `input.move` | Allowed. Hover can show tooltips but changes nothing and reveals nothing to Freefall. |

This is what guarantees that an exclusion **cannot cause the agent to act on an unintended
target**. Even when the model plans on content seen "through" an excluded window, or a guardrail
lacks a label, the input never reaches the excluded app. It composes with the Phase III-B
`expect` check (PR #9): an excluded target also fails `ax.target` verification.

### 2.4 Python

- `AXSnapshot.excluded`. Prompts say *"The frontmost app is excluded from Freefall for privacy.
  Do not plan actions in it."* without naming it. Run mode ends with
  `status="declined"` and *"The frontmost app is excluded."* rather than planning blind. Coach
  and voice answer that they cannot see that app.
- `CapturedFrame.occluded`: listed in the prompt as regions to avoid. Coach drops annotations
  inside them (after AX snapping), so the HUD never points through an excluded window.
- `EXCLUDED_TARGET` is handled like a refusal: record it, do not retry the same action, and
  re-plan once. Repeated refusals end the task.
- Traces record `"excluded": true` and nothing else for excluded snapshots or targets.
- Voice: the onset prefetch uses the same redacted snapshot; conversation history never stores
  excluded content because none reaches Python.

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
- **Menu bar and status items.** Whether `SCContentFilter` removes an excluded app's menus and
  status items, and whether AX hit-testing reports them, must be verified per macOS version.
- **Timing.** Checks happen immediately before injection, but the window server can change
  ownership between the check and event delivery (milliseconds). Exclusions narrow that window;
  they cannot close it.
- **Secure text fields** are already hidden by macOS (`AXSecureTextField` has no value). That is
  independent of this feature.
- **Coverage gaps fail closed.** With exclusions configured, an unresolvable owner blocks input.
  That can refuse legitimate actions on transient system UI.

## 4. Test plan (deterministic first)

- Swift, pure: `PrivacyPolicy` matching (exact, `prefix.*`, unresolvable pid), redaction of
  snapshot and element payloads, and the input-refusal decision table above (inject owner
  lookups as closures so no AX permission is needed).
- Swift, live UDS: `privacy.configure` set and clear, `EXCLUDED_TARGET` precedence below
  Yield/Stop, an empty list clearing the policy.
- Python: prompts never contain the excluded app's name, title or labels. Run mode declines when
  the frontmost app is excluded. A planned click inside an `occluded` rect is refused without
  injection. Coach drops annotations in occluded regions. Traces contain only `excluded: true`.
  The list resets between sessions.
- Live (maintainers): an excluded app frontmost, partly overlapping and behind; a helper-process
  app; notification banners from an excluded app (documented as not covered).

## 5. Rollout

1. `PrivacyPolicy`, `privacy.configure`/`status`, and fixing sticky exclusions. Small, and
   valuable on its own.
2. Input refusal (`EXCLUDED_TARGET`). This is the safety-critical part and should land before
   or with any AX redaction.
3. AX redaction, `occluded` regions and prompt and trace changes.
4. Optional masking of occluded regions in frames, after measuring the cost.

Coordination: steps 2 and 3 touch `voice.py` only if the voice prefetch needs an explicit
"excluded" spoken reply. Otherwise the shared agent and prompt changes cover voice. Any
`voice.py` change will be agreed with the owner of the Phase III-A work first.
