# AGENTS.md — Contributor & AI Agent Guide for `freefall`

This file captures the architectural invariants, engineering trade-offs, and working agreements for `freefall`. Both human contributors and AI coding agents should follow these guidelines and **keep this file and `README.md` up to date** whenever the design, protocol, or commands change.

---

## 1. Project Goals & Engineering Philosophy

* **Open-Source Showcase First:** `freefall` demonstrates what is possible 100% locally on macOS / Apple Silicon with open-weight models. The long-term goal is to match Skydive’s desktop workflows on macOS and demonstrate additional capabilities through local inference and native Mac APIs. Track parity and differences with dated references and reproducible workflows. Prioritize **clarity, readability, and clean seams** over premature micro-optimization.
* **Beginner-Friendly macOS Layer:** Keep the native Swift sidecar (`core/`) small, well-commented, and buildable with `swift build`—no Xcode GUI project required.
* **Incremental Vertical Slices:** Every milestone must leave the repository in a functional, demoable state. Avoid building large speculative abstractions before they are exercised end-to-end.
* **Living Documentation:** When a phase ships or an architectural assumption changes (e.g., IPC schema, model backend, CLI commands), update `README.md` and `AGENTS.md` in the same commit or PR.
* **Pull Request Workflow (Required):** Never commit or push directly to `main`. Every change—code, tests, or documentation—must be developed on a descriptive branch (e.g., `feat/...`, `fix/...`, `docs/...`) and submitted as a Pull Request against `main`.

---

## 2. Hard Architectural Invariants

### A. Strict Swift vs. Python Boundary
* **All macOS-native APIs live in `core/` (`freefall-core`, Swift):**
  * `ScreenCaptureKit` (`SCStream`, `SCContentFilter`)
  * `ApplicationServices` / `AXUIElement` (accessibility tree & element-at-point)
  * `Quartz` / `CoreGraphics` (`CGEvent` injection, `CGEventTap` human takeover)
  * `AVFoundation` (microphone authorization, capture and playback in `VoiceAudio.swift`)
  * `AppKit` (`NSWindow` transparent click-through HUD & annotation canvas)
* **Do NOT use PyObjC in Python.** Python (`src/freefall/`) communicates with `freefall-core` exclusively over a local **Unix Domain Socket (UDS)** using newline-delimited JSON-RPC.

### B. Canonical Coordinate System
macOS uses three incompatible coordinate systems:
1. `SCStream` captures in **backing pixels** (e.g., 2× on Retina displays).
2. `AXUIElement` and `CGEvent` use **logical points, top-left origin**.
3. AppKit `NSWindow` uses **logical points, bottom-left origin**.

**Invariant:** `freefall-core` MUST perform all coordinate conversions internally. The IPC boundary exposes a single canonical coordinate space (logical display points with top-left origin, plus display dimensions/scale metadata) so Python never deals with Retina scaling or Y-axis flipping.

### C. HUD Self-Exclusion & Privacy Filtering
* `SCContentFilter` in `Capture.swift` MUST always exclude `freefall-core`'s own `SCRunningApplication` / windows. Otherwise HUD glow and annotations will pollute vision frames and constantly trip `dHash` change detection.
* `Capture.swift` should also support an optional user-configured list of excluded bundle IDs (e.g., password managers, messaging apps) for privacy.
  * Today this filters pixels only. Extending it to Accessibility context follows [docs/design/ax-privacy-exclusions.md](docs/design/ax-privacy-exclusions.md) (proposal). Any implementation must refuse input that targets an excluded app in Swift before redacting AX, so an exclusion never makes the agent act on a target it cannot see.

### D. Tagged Synthetic Input & Two-State Human Takeover
* Every synthetic `CGEvent` emitted by `freefall-core` MUST set `kCGEventSourceUserData` to the constant `0x46524545` (`"FREE"`).
* `CGEventTap` monitors physical HID events (ignoring events carrying `0x46524545`) and enforces a **two-state safety model**:
  1. **`YIELDED` (Soft Pause):** Triggered by physical mouse movement above a configurable threshold (default ~15–20 px cumulative delta to avoid trackpad graze false positives) or any physical mouse click. Immediately suppresses queued agent actions and notifies Python, while keeping screen capture active so the agent stays aware.
  2. **`STOPPED` (Hard Stop):** Triggered by double-`Esc` (within ~400 ms) or the HUD stop control. Immediately cancels the active task and clears annotations.

### E. `AXUIElement` Safety & Electron Support
* Always set a short timeout (`AXUIElementSetMessagingTimeout`, e.g., `0.5s`) before querying target apps so a hung application never stalls `freefall-core`.
* When inspecting Chromium/Electron apps (Chrome, VS Code, Slack, etc.), enable `AXManualAccessibility` / `AXEnhancedUserInterface` on the target application element where needed so web/DOM controls appear in the tree.
* Prune the accessibility tree in Swift to interactive/meaningful nodes (roles, titles, bounds, enabled/focused state) before sending over IPC.

### F. MLX GPU Isolation & Swappable Brain
* **Never run concurrent MLX GPU inference across threads in one Python process.** `MLXVLMBrain` serializes all `mlx-vlm` loading and generation through a single-worker `ThreadPoolExecutor(max_workers=1)`. Run audio models (`Silero VAD`, `Whisper`, `Kokoro`) either in a separate process or on CPU/ONNX/CoreML so they cannot contend with or crash the VLM Metal stream.
* Keep all model loading, prompting, `0–1000` coordinate normalization, and output parsing behind the `Brain` protocol in `src/freefall/brain/`. Interactive GUI turns force `enable_thinking: false` and cap generation at ~384 tokens for low latency.
* Preset `MODEL_PROFILES` (`fast`: `Qwen3-VL-2B-Instruct-4bit`, `balanced`: `Qwen3-VL-4B-Instruct-4bit`, `smart`: `Qwen4-35B-A3B-4bit`, `gui`: `UI-TARS-1.5-7B-4bit`) are overrideable via `--model <hf-repo>`, and `MockBrain` enables 100% offline tests.
* Before adding or changing a profile, confirm that the Hugging Face repo is an image-text-to-text MLX conversion and that the locked `mlx-vlm` recognizes its `model_type`. Record any load, memory or latency measurement separately in the README.
* **Agent Loop Hygiene (`src/freefall/agent.py`, `src/freefall/fastpath.py`):** Trivial single-step commands (`open <app>`, `scroll`, `type`, `press`) hit a deterministic zero-VLM fast-path; VLM runs enforce consecutive duplicate-action suppression, an 8-turn sliding observation window, and `AXUIElement` bounds snapping in `coach` mode.

* **Notes smoke test:** Follow the README from a TCC-granted terminal after restarting the daemon. Verify the editor contents independently of model completion. Keep focused elements within the prompt budget and limit `ax_before` trace metadata to focused and AX-targeted nodes without text values. Never commit screenshots or local traces.

### Voice preview
* Run `uv sync --extra voice` and follow the README for weights. Check `uv run freefall voice --check-mic` separately before listening. Never store audio or transcripts in traces. Keep terminal transcripts opt-in via `--show-transcript`, strip control characters and report the route. Incomplete or embedded control phrases may prompt a retry but must never authorize execution. Show approval status without echoing private task text. The coach cannot see the excluded HUD.
* The Swift UDS methods `voice.permission` and `voice.request_permission` separate status from prompting. `voice.open` returns the hardware rate and reserves one connection. `voice.read` drains mono Float32 little-endian PCM as base64. `voice.interrupt` stops playback and returns the next generation. `voice.play` accepts matching `generation` and base64 `pcm` at 24 kHz. `voice.close`, disconnect and hard Stop release both devices.
* For a stopped audio engine, Swift first tries an in-place restart at the same sample rate and invalidates old playback. If a full reopen is needed, cancel the old turn before closing and reopening the stream. Reset VAD and resampling for the new device rate. Bound retries (`No compatible microphone.` and transient `Audio engine failed to start.` errors) and propagate safety Stop and ownership errors immediately.
* Python uses CPU Silero (streaming state tied to the pinned faster-whisper version) independently of the single CPU Whisper/Kokoro worker. Prefetch screen and AX around 224 ms and reuse the result only for that coach turn. Never rearm safety from speech. Report the live safety state on control startup and transitions. Discard paused requests without replaying them on resume. Keep the existing MLX executor separate. Test cancellation offline and measure acoustic barge-in separately from RPC timing.
* Voice observations use a dedicated answer-first coach prompt. Treat screen text as context, keep annotations optional and restrict plain-text replies to voice coaching. Autonomous turns still require structured plans.
* Retain at most four in-memory coaching pairs (300 characters per side). Only accepted playback enters history. Clear on “forget conversation” or full stream reopen. Never pass this history or the prefetched frame to autonomous execution.
* `voice.capabilities` returns version 1. `voice.open` accepts `echoCancel` and can return `ECHO_UNAVAILABLE` for CPU fallback. Keep the AVAudioSinkNode render callback nonblocking and bounded. With `timed: true`, `voice.read` returns `{pcm, age}` (seconds since the packet end, nullable) and `voice.interrupt` returns `{generation, playing}`. Use `--metrics` and the README benchmarks to distinguish RPC, synthetic onset and audible cutoff, and keep human approval wait separate from response timings.
* Desktop control requires `--control`, “Computer, please …” and a generation-bound `voice.confirm` RPC carrying `text` and `generation`. Use a fresh physical two-Shift press and release within 12 seconds, with the owning stream, foreground app, HUD and ready state intact. Track untagged Shift transitions via the takeover tap while a prompt is pending. Reject stale or pre-held chords and cancel on tap loss. The optional `details: true` returns `"approved"` or a rejection reason instead of a Boolean. Only exact success may authorize the current generation. The standalone `voice.check_approval` diagnostic (`voice --check-approval`) uses the same HUD with no active audio stream and grants no task authorization. Reconfirm guardrail decisions separately. Never auto-approve, trace, rearm or accept spoken confirmations. Barge-in during execution must stop already-dispatched input in Swift as well as cancelling Python tasks.

### G. Guardrails
* Destructive-action confirmation must not rely *solely* on `AXUIElement` labels (which miss icon-only buttons and web canvases). Combine:
  1. Target `AXUIElement` title/role inspection (*Delete*, *Send*, *Pay*, *Purchase*, *Remove*).
  2. Model-emitted `risk` / `requires_confirmation` flag.
  3. Command pattern checks (`rm`, `sudo`, `git push --force`, etc.) when typing into terminal apps.
* **Stale-approval protection (Phase III-B).** An approval covers the target that was on screen when it was requested, not whatever is in front later. The VLM loop and the fast path share one review and dispatch path (`_review`, `_dispatch_reviewed`):
  * Before asking, call `ax.target` with `bind: true` for every place the input will land: the point, the cached id, both drag endpoints, the pointer for coordinate-free scrolling, and the focused control for keyboard input. Compare the result with the planning snapshot. A change since planning drops the batch and re-plans without asking. An unreadable or ambiguous target ends the task.
  * Binding requires positive evidence: a focused window, a focused control for keyboard input, and every requested element. Two missing values never compare equal.
  * Swift keeps a native identity under a short-lived token: live AX references (`CFEqual`), the window's `AXDocument`, a digest of the focused value and the selection. It never crosses IPC. Identical-looking windows, a document swapped into a reused editor and a changed selection all differ. Bindings expire after 60 s and are cleared on Yield or Stop.
  * `voice.confirm` cancels when the focused window or control identity, the window's document, the focused value or the selection changes during review (checked about every 200 ms and on release).
  * A voice task is approved once, so before that approval `bind_voice_command` binds the first target-dependent fast-path action (for example plain `type hello`) and dispatch verifies it. If that action also needs its own risky-step approval, `ax.target` binds it with `sameAs` (the task token) and refuses unless it is still the same native target, so the two approvals cover one target. VLM-planned commands observe afresh after approval, and opening an app is not bound.
  * Send the observation as `expect`. Immediately before injecting (for clicks, after the reticle), `freefall-core` re-observes, compares the description and the native identity, and hit-tests each actual injection point against the bound element. It returns `TARGET_CHANGED` or `TARGET_UNVERIFIED` without acting. Yield and Stop keep precedence. A reviewed `ax.press` must name the bound id and presses the verified native element, never a second cache lookup.
  * Never call `ax.snapshot` to revalidate: it renumbers the shared element cache that `ax.press` ids refer to. `ax.target` reads the cache without replacing it.
  * Only `freefall run` (terminal confirmation) may reactivate the approved app with `app.activate` before the same verification. Voice approval never reactivates apps.

---

## 3. Intentional Simplifications (Avoid Over-Engineering)

Unless profiling demonstrates a concrete bottleneck, keep these simple:
* **Frame Downscaling:** Use `SCStreamConfiguration` (`width`, `height`) built-in GPU scaling instead of writing custom Metal compute shaders.
* **Frame Diffing:** Compute a lightweight 64-bit `dHash` on a 9×8 grayscale thumbnail in Swift (<0.1 ms).
* **Frame Transport:** Send downscaled JPEG frames (~80–150 KB) over the Unix Domain Socket rather than managing a POSIX `shm` ring buffer.
* **Single Active Model First:** Do not introduce dual-VLM routing (Tier 1 + Tier 2) or semantic action macro caching until real Phase 2 traces prove they are needed.

---

## 4. Local Development & Toolchain

* **Hardware target:** M5 Pro and higher-end Apple Silicon Macs. Use the M5 Pro with 48 GB unified memory, macOS 27+, and Swift 6.4+ as the current development and test baseline. Keep tested configurations and verified hardware requirements separate in the README. Record the model profile, disk usage, peak unified memory, and whether voice was enabled when measuring hardware needs.
* **Python:** Managed with `uv`, pinned to **Python 3.12** (`.python-version`) to ensure clean MLX/audio wheel compatibility (avoid bleeding-edge Python 3.15+):
  * Sync: `uv sync`
  * Run CLI: `uv run freefall <command>` (`doctor`, `daemon`, `inspect`, `annotate`, `act`, `safety`, `coach`, `run`, `voice`)
  * Test: `uv run pytest -v`
  * **AsyncIO UDS Buffer Note:** Always pass a large `limit` (16 MiB in `src/freefall/client.py`) to `asyncio.open_unix_connection` so base64-encoded JPEG frames (~100–250 KB) never hit asyncio's 64 KiB default line limit.
* **Swift:** Standard Swift Package Manager in `core/` (split into `FreefallCoreLib`, executable `freefall-core`, and `FreefallCoreTests`; zero external dependencies):
  * Build: `swift build --package-path core` (outputs `core/.build/debug/freefall-core`)
  * Test: `swift test --package-path core`
  * Run directly: `core/.build/debug/freefall-core --socket ~/Library/Caches/freefall/core.sock`
  * **Default UDS Path:** `$FREEFALL_SOCKET` or `~/Library/Caches/freefall/core.sock` (permissions `0600`).
  * **Client Connection Note:** When auto-launching `freefall-core`, wait for a successful UDS `connect()` + `health` check (or the `listening on` stderr banner) rather than checking `os.path.exists(sock_path)`, in case a stale socket file exists from a prior `SIGKILL`.
* **macOS TCC Permissions Tip:** Rebuilding an unsigned Swift binary can invalidate Screen Recording / Accessibility grants in macOS System Settings. When testing locally, sign `freefall-core` with a consistent local signing identity or keep the binary at a stable path.

---

## 5. Planned Milestones

1. **Phase 1:** `freefall-core` Swift sidecar + Python UDS client + CLI (`inspect`, `annotate`, `act`) + Yield/Stop verification.
2. **Phase 2:** Swappable `mlx-vlm` Brain (`MODEL_PROFILES` + `0–1000` adapter) + zero-VLM fast-path + `coach` mode (AX-snapped annotations) + `run` mode (autonomous loop + batching + 3-layer guardrails).
3. **Phase 3:** Isolated voice worker (`freefall voice`) with decoupled `VAD + Whisper + VLM + Kokoro`, ~220 ms speech-onset screenshot/AX prefetch, and barge-in. Verify actual audible cutoff, physical approval, target changes during review, and Yield/Stop on real hardware. Use a disposable document for any live action checks.
4. **Phase 4:** Reproduce and record the offline Notes showcase from a fresh source checkout using the `fast` profile. Lead with voice coaching and interruption, then show one physically approved Notes edit and verify its result. Benchmark a small set of verified tasks and report approval wait separately from system latency. Use observed failures to prioritize screen freshness, Accessibility grounding, or OCR. Document hardware needs, permissions, signing, and what privacy presets exclude. Review the README differentiators at each milestone and after material changes in peer projects. Link any direct comparisons to dated evidence.
5. **Phase 5:** Open-source project landing page.
