<p align="center">
  <img src="assets/logo.png" alt="freefall logo" width="120" />
</p>

<h1 align="center">freefall</h1>

<p align="center">
  <strong>A local-first, open-weights real-time desktop agent for macOS (Apple Silicon), inspired by OpenAI Skydive.</strong>
</p>

> **Project Status:** Phase 2 complete (`mlx-vlm` Brain, `coach` & `run` modes, 3-layer guardrails, and zero-VLM fast-path). Phase 3 conversational coaching and opt-in voice control are in preview. Docs and diagrams evolve as each phase ships.

---

## Intent & Philosophy

`freefall` is an **open-source showcase** for desktop assistance running entirely on Apple Silicon with open-weight models. It gives contributors a way to reproduce the demo, inspect the implementation, and measure where local models help or fall short.

The long-term goal is feature parity with Skydive’s desktop workflows on macOS, followed by capabilities that Freefall can demonstrate beyond that baseline. We’ll track parity workflow by workflow as Skydive evolves, using reproducible tasks for voice, on-screen guidance, desktop actions, and interruption. Mac-native Accessibility, capture filtering, and input handling give us useful places to explore beyond parity while keeping inference local.

### What distinguishes Freefall

* **On-device screen and voice processing.** After the first model downloads, the bundled MLX vision and CPU speech paths process screenshots, Accessibility data, and microphone input on the Mac. App exclusions filter screenshot pixels. See the details on Accessibility context and terminal transcripts in the [voice preview](#try-voice-coaching-phase-3-preview).
* **Voice coaching with native on-screen guidance.** Ask a question about the current app, hear an answer, and get a circle, arrow, or highlight anchored to a matching Accessibility control when available. Coach mode leaves the mouse and keyboard under your control. [Try voice coaching](#try-voice-coaching-phase-3-preview).
* **Physical approval and takeover for desktop control.** Voice control is opt-in and requires a fresh physical approval. Mouse input yields control and double Esc stops the session. [See how approval works](#optional-desktop-control).
* **A small, inspectable Mac architecture.** A Swift package owns capture, Accessibility, input, audio, and the HUD. Python runs the agent and models over a local socket and exposes a mock Brain for offline tests. [See the architecture](#proposed-architecture).

Review these claims at each milestone and whenever a material change in Freefall or a comparable project affects them. Link each claim to a demo, implementation, or measurement. Use dated sources for direct comparisons.

---

## Proposed Architecture

`freefall` splits responsibilities cleanly across two processes communicating over a local **Unix Domain Socket (UDS)**:

1. **`freefall-core` (Swift Sidecar):** Owns all macOS-native APIs (`ScreenCaptureKit`, `AXUIElement`, `CGEvent`, `CGEventTap`, and the transparent `NSWindow` HUD). Runs persistently so macOS permissions stay warm while you iterate rapidly on Python.
2. **`freefall` (Python Orchestrator):** Owns the async perceive → plan → guardrail → act/annotate loop, swappable MLX model backends, and CPU-only speech inference.

```mermaid
flowchart TB
    subgraph macOS["macOS Desktop"]
        direction LR
        Apps["Applications & Windows"]
        HID["Physical Mouse & Keyboard"]
    end

    subgraph Core["freefall-core (Native Swift Sidecar)"]
        SC["Capture.swift<br/>ScreenCaptureKit + dHash<br/>Excludes HUD & private apps"]
        AX["Accessibility.swift<br/>Pruned AXUIElement tree<br/>Electron a11y + AXPress"]
        HUD["Overlay.swift<br/>Click-through NSWindow<br/>Edge glow + annotations"]
        Input["Input.swift<br/>Tagged CGEvent (0x46524545)<br/>CGEventTap: Yield / 2x Esc"]
        Audio["VoiceAudio.swift<br/>Microphone + interruptible player"]
        Approval["VoiceApproval.swift<br/>Physical two-Shift HUD approval"]
        IPC["Server.swift + CoreController.swift<br/>Unix Domain Socket (JSON-RPC)"]

        SC --> IPC
        AX --> IPC
        HUD <--> IPC
        Input <--> IPC
        Audio <--> IPC
        Approval <--> IPC
        Input -->|"Untagged Shift events"| Approval
        Approval --> HUD
    end

    subgraph Py["freefall (Python Orchestrator)"]
        Client["client.py<br/>Async UDS Client"]
        Loop["agent.py + fastpath.py<br/>Perceive · Plan · Act · Annotate"]
        Brain["brain/<br/>Swappable open-weight VLM via mlx-vlm<br/>(Qwen3-VL / Qwen4 / UI-TARS · MockBrain)"]
        Guard["guardrails.py<br/>AX + model risk + terminal checks<br/>Destructive action gate"]
        Voice["voice.py (Phase 3 preview)<br/>CPU Silero VAD + Whisper + Kokoro<br/>Coach / confirmed control / barge-in"]

        Client <--> Loop
        Loop <--> Brain
        Loop <--> Guard
        Voice --> Loop
        Voice <--> Client
    end

    Apps -->|"Live frames"| SC
    Apps -->|"UI tree"| AX
    Apps <-.->|"Visual overlay"| HUD
    Apps <-->|"Synthetic input"| Input
    HID -->|"Hardware events"| Input

    IPC <-->|"Unix Domain Socket (0600)<br/>JSON-RPC + downscaled JPEG"| Client
```

### Key Design Choices
* **Why Swift + Python instead of PyObjC?** Fighting the GIL and AppKit `RunLoop` from Python makes `ScreenCaptureKit`, `CGEventTap`, and `NSWindow` brittle. Keeping a small, dependency-free Swift package in `core/` makes macOS APIs rock-solid and leaves Python free for AI orchestration.
* **Normalized Coordinates at the Boundary:** macOS mixes backing pixels (`SCStream`), top-left logical points (`AXUIElement`/`CGEvent`), and bottom-left logical points (`NSWindow`). `freefall-core` handles all conversions so Python works in one canonical coordinate space.
* **HUD Self-Exclusion:** `SCContentFilter` always excludes `freefall-core`'s own windows so HUD animations and annotations never trigger false frame diffs or confuse the vision model.
* **No Premature Complexity:** We rely on `ScreenCaptureKit`'s built-in GPU downscaling (no custom Metal shaders), simple UDS framing (no complex POSIX `shm` ring buffers), and a single swappable model backend before considering multi-model routing or action caching.

---

## Repository Layout

```text
freefall/
├── README.md
├── AGENTS.md
├── LICENSE, SECURITY.md, CONTRIBUTING.md, CODE_OF_CONDUCT.md
├── .github/                         # Issue and pull request templates
├── assets/
│   └── logo.png                     # Brand icon (transparent macOS squircle)
├── pyproject.toml                   # Python project & dependencies (uv, Python 3.12+)
├── .python-version                  # Pinned Python 3.12
├── core/                            # Native Swift Package (freefall-core)
│   ├── Package.swift
│   ├── VoiceInfo.plist              # Embedded Info.plist (microphone usage description)
│   ├── Sources/
│   │   ├── FreefallCoreLib/
│   │   │   ├── Protocol.swift       # Sendable JSONValue & NDJSON JSON-RPC types
│   │   │   ├── Coordinates.swift    # Retina / top-left logical / AppKit coordinate mapper
│   │   │   ├── DHash.swift          # 64-bit perceptual difference hash (9x8 grayscale)
│   │   │   ├── TakeoverStateMachine.swift # Pure Yield / Double-Esc Stop state machine
│   │   │   ├── Capture.swift        # ScreenCaptureKit snapshots + SCStream + HUD/app exclusion
│   │   │   ├── Accessibility.swift  # Pruned AXUIElement tree + Electron a11y + AXPress
│   │   │   ├── AppLauncher.swift    # Native NSWorkspace + AX window raise/unminimize (app.open)
│   │   │   ├── Input.swift          # Tagged CGEvent injector (0x46524545) + CGEventTap
│   │   │   ├── Overlay.swift        # Transparent click-through NSWindow HUD & annotations
│   │   │   ├── VoiceApproval.swift  # Physical confirmation of voice tasks and risky actions
│   │   │   ├── VoiceAudio.swift     # Connection-owned microphone and interruptible playback
│   │   │   ├── Server.swift         # Dependency-free Unix Domain Socket JSON-RPC server
│   │   │   └── CoreController.swift # RPC method router & safety transition coordinator
│   │   └── freefall-core/
│   │       └── main.swift           # Accessory NSApplication entrypoint (--socket, signals)
│   └── Tests/FreefallCoreTests/
│       └── FreefallCoreTests.swift  # Coordinate, dHash, takeover & live UDS integration tests
├── src/freefall/                    # Python orchestrator
│   ├── protocol.py                  # Typed dataclasses & RPC error helpers
│   ├── client.py                    # Async UDS client & auto-launcher for freefall-core
│   ├── brain/                       # Pluggable open-weight VLM backends & 0-1000 norm coords
│   │   ├── base.py                  # Brain protocol, MODEL_PROFILES, turn parser, AX snap
│   │   ├── prompts.py               # Grounded Coach & Run system/user prompt builders
│   │   ├── mlx_vlm.py               # Single-thread Apple Silicon MLX VLM backend
│   │   └── mock.py                  # Deterministic offline MockBrain for tests
│   ├── guardrails.py                # 3-layer destructive checks (model risk + AX + terminal)
│   ├── fastpath.py                  # Zero-VLM deterministic fast-path (open/scroll/type/press)
│   ├── agent.py                     # Perceive -> Plan/Batch -> Guardrail -> Act/Annotate loop
│   ├── cli.py                       # CLI: doctor, daemon, inspect, annotate, act, safety, coach, run, voice
│   └── voice.py                     # (Phase 3 preview) VAD + Whisper + coach/control + Kokoro, barge-in
├── benchmarks/
│   ├── README.md                    # Recorded voice measurements and limitations
│   ├── voice.py                     # Synthetic Whisper/Kokoro timing and accuracy (no devices)
│   └── interrupt.py                 # Device interruption timing with synthetic speech
└── tests/
    ├── test_client_and_cli.py       # Python unit + live UDS integration + CLI tests
    ├── test_phase2_agent.py         # Brain, guardrails, fast-path, and agent integration tests
    └── test_voice.py                # Voice routing, approval, barge-in and offline speech tests
```

---

## Quick Start

```bash
# 1. Build the native macOS sidecar (no Xcode GUI required)
swift build --package-path core

# 2. Create the Python 3.12 environment with uv (includes mlx-vlm)
uv sync

# 3. Check sidecar health & macOS TCC permissions
uv run freefall doctor

# 4. Coach Mode: live visual guidance without touching your mouse
uv run freefall coach "How do I export this as a PDF?"
uv run freefall coach "Walk me through these settings" --follow --profile smart

# 5. Autonomous Mode: open-weights local desktop control
uv run freefall run "open Notes"                          # zero-VLM fast-path
uv run freefall run "open Notes and write a grocery list" # default fast profile (Qwen3-VL-2B)
uv run freefall run "organize my open tabs" --profile smart # Qwen4-35B-A3B-4bit (~32 GB download; memory unmeasured)
uv run freefall run "check downloads" --model mlx-community/UI-TARS-1.5-7B-4bit

# 6. Low-level primitives & safety verification
uv run freefall annotate circle 600 400 --radius 55 --text "Hello freefall!" --ttl 3000
uv run freefall safety watch
uv run freefall inspect --save /tmp/freefall-screen.jpg

# 7. Run Swift & Python test suites
swift test --package-path core
uv run pytest -v
```

---

### Try voice coaching (Phase 3 preview)

Start with headphones. The microphone stays active during replies. By default, voice answers English questions and draws coach annotations without controlling your Mac. Desktop control requires an explicit flag and physical approval.

Run the following once for the optional CPU dependencies and local speech weights (about 410 MiB). The fast vision profile also needs its usual first-run model download.

```bash
uv sync --extra voice
models="$HOME/.cache/freefall/voice"
mkdir -p "$models"
uv run hf download Systran/faster-whisper-tiny.en --local-dir "$models/whisper"
for file in kokoro-v1.0.onnx voices-v1.0.bin; do
  curl -fL "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/$file" -o "$models/$file"
done
```

To exercise the speech pipeline with a synthetic question and a mock Brain, run `FREEFALL_VOICE_MODELS="$HOME/.cache/freefall/voice" uv run --extra voice pytest -v tests/test_voice.py`. This uses no devices or live screen data.

From a terminal with Screen Recording and Accessibility grants, rebuild and restart the daemon. Check the event tap in `doctor` and check Microphone separately. If its status is `undetermined`, add `--request-mic` to the listening command. For a denied grant, check System Settings → Privacy & Security → Microphone.

```bash
swift build --package-path core
uv run freefall daemon stop
uv run freefall doctor
uv run freefall voice --check-mic
uv run freefall voice
```

Switch to Notes and ask “Where is the option to open a new note?” Voice asks the model to describe the location and circle a matching accessibility control when available. Check the result against the actual toolbar. The small model can misidentify controls or shortcuts.

Ask “Where is the file menu?” and start another question mid-reply. Check that playback cuts off, the old reply stays cancelled and the new question gets a fresh answer. Move the mouse to verify Yield stays latched. Double Esc stops both devices. Ctrl+C exits. Use `freefall safety resume` explicitly before restarting after a hard stop.

* If the audio engine stops, Swift tries to restart it in place. If the input rate changes or restart fails, voice can reopen the devices up to three times. Wait for “Listening again” and repeat your question. If it keeps stopping, check both devices in System Settings → Sound and try the built-in microphone.
* Use `--models PATH` for a different speech directory. Repeat `--exclude BUNDLE_ID` to set screenshot exclusions. Screenshot exclusions do not redact AX data. Audio and transcripts stay in memory. No voice traces are written.
* Swift pulls in microphone samples and plays replies. Python resamples to 16 kHz and runs Silero on 32 ms windows. It starts screenshot and AX capture around window seven (224 ms of audio), ends a turn after 448 ms of silence or 20 seconds, then runs Whisper → agent → Kokoro. A long question can outlast the screen state captured near onset.

#### Conversation and echo

Ask a follow-up such as “What keyboard shortcut does that?” The coach keeps up to four question and answer pairs in memory, capped at 300 characters per side. Answers enter history when queued, so the coach may remember a reply you interrupted. Say **“Forget conversation”** to clear history. Exiting or fully reopening the audio device also clears it. Use `--profile balanced` to try a larger vision model.

For speakers, try `uv run freefall voice --echo-cancel --metrics`. Swift requests native voice processing. Python also subtracts strongly correlated, delayed copies of Kokoro audio before VAD. If the current audio route rejects native processing, the CLI reports the fallback and uses CPU suppression alone. Room reflections, distortion and simultaneous speech can still cause missed or false interruptions. Headphones remain the most reliable option.

#### Optional desktop control

Run `uv run freefall voice --control` in a **ready** session, then say **“Computer, please open Notes.”** If Freefall hears only a partial prefix or a bare command such as “open Safari”, it asks you to repeat the full request. Questions such as “How do I open Safari?” stay in coach mode. The prefix is an explicit routing cue. Anyone nearby or audio from a speaker could trigger a proposal.

1. Check the full task in the HUD. To approve, hold **left Shift**, press **right Shift** while still holding left, then release both within 12 seconds. The HUD shows which key is held and when to release. Moving the mouse enough to yield, clicking, changing foreground apps or waiting cancels the proposal. Double Esc hard-stops the session.
2. The task uses the existing fast path or autonomous agent. It takes fresh observations for planning and does not inherit the coaching conversation. The initial approval authorizes the whole task. Model risk flags, destructive AX labels and terminal command checks each trigger an additional HUD review when applicable. Each review, including fast-path commands, is bound to the window, document, focused control and target element on screen when it appears. Switching documents, windows or focused controls during review cancels it. Immediately before acting, `freefall-core` re-checks that binding and the element actually under the pointer. Keyboard input needs a known focused control. If the target changed, is ambiguous or cannot be read, nothing happens and the task ends. Never approve an unexpected task. The model and checks can miss risks.
3. Speaking while the initial proposal is pending cancels it. New speech during autonomous execution triggers hard Stop, including during a risky step review. Actions that already happened cannot be undone. Mouse takeover stays latched. Only use `uv run freefall safety resume` manually when ready to rearm.

To test the keys alone, stop voice and run `uv run freefall voice --check-approval` in a ready session. Wait for the test HUD, keep the mouse still and use the same gesture. The check opens no microphone, runs no task and grants no future approval. On timeout the terminal reports which Shift events arrived. After rebuilding Swift, restart the daemon from your permission-granted terminal with `uv run freefall daemon stop` followed by `uv run freefall doctor`.

For a live check, use a disposable document. Let one proposal expire, approve another and verify the actual result. Check that mouse takeover blocks the next command and double Esc stops playback and input. Do not test destructive actions on real data.

**If control is paused**, the daemon has yielded to mouse input. The `--control` flag never rearms it. Press Ctrl+C and use the following single command when ready, then keep the mouse still. You can also run just the resume command from a second terminal while voice is listening. Repeat your request after “Control ready”. Paused requests are discarded.

```bash
uv run freefall safety resume && uv run freefall voice --control --echo-cancel --metrics --show-transcript
```

#### Debugging a spoken request

Use `uv run freefall voice --control --show-transcript` to print recognized speech, the route and queued replies. Say “Computer, please open Safari” without a long pause. `You [control]` means Freefall recognized the command format. Wait for `[approval]` and check the task at the top center of your main display. Stay silent while pressing and releasing both Shift keys. Reading the transcript aloud cancels the pending approval. A command embedded in a longer utterance triggers a retry. There is no approval button. `[repeat]` asks for a complete command, `[help]` explains how to approve a Freefall command, `[coach]` gives guidance, and `[reset]` clears conversation memory.

This is opt-in. Terminal scrollback, shell redirection and subsequent screenshots may expose the displayed text. “Forget conversation” does not clear scrollback. Freefall does not create a transcript file.

#### Measuring the voice loop

`--metrics` prints rolling p50 and p95 timings for up to 100 samples per stage (`Whisper`, `Coach VLM`, `Command exec`, `Kokoro`) without printing transcripts, and excludes human approval wait from `Endpoint to playback queued`. The interruption estimate runs from the first **Silero-positive frame** to the Swift acknowledgement while audio was queued. This omits any earlier undetected speech and physical output delay. To check the **under 200 ms audible target**, measure actual speech onset to audible cutoff separately. In-flight inference may finish after cancellation.

```bash
# Synthetic speech, no devices needed
uv run --extra voice python benchmarks/voice.py
uv run --extra voice python benchmarks/voice.py --short-prefix
# Optionally compare a second local CTranslate2 English Whisper directory
uv run --extra voice python benchmarks/voice.py --compare /path/to/whisper-base.en

# With an authorized, idle daemon and no other voice session
uv run --extra voice python benchmarks/interrupt.py
```

The interruption benchmark opens the microphone and queues digital silence. It discards microphone content and uses packet sizes and timestamps to pace synthetic clips through Silero. See [measurement notes](benchmarks/README.md) for results and limitations.

### Verify typing in Apple Notes

From a terminal with Screen Recording and Accessibility access, select a disposable note and run:

```bash
uv run freefall daemon stop
uv run freefall doctor
uv run freefall run "open Notes and write a quick hello" --trace-dir /tmp/ff-trace
```

Check both grants in `doctor` before starting the run. The model is prompted to create a new note or use a focused blank editor. Verify that `hello` appears once and existing text is intact. A completed plan alone does not verify the edit.

Keep traces private. They include screenshots, model output and action text. Each JSON file's `ax_before` records the frontmost bundle and focused or targeted accessibility elements before the step, when available. Use a fresh trace directory for each run.

## Incremental Roadmap

Every phase is scoped to leave `freefall` as a working, demoable tool:

* [x] **Phase 1 — Native Engine & Safety (`freefall-core` + CLI)**
  * [x] **1a:** Swift sidecar (`freefall-core`) with `ScreenCaptureKit` capture, `dHash`, `AXUIElement` snapshot/`AXPress`, tagged `CGEvent` injection, `CGEventTap` **Yield** (mouse) / **Hard Stop** (double-`Esc`), transparent `NSWindow` HUD with drawing primitives, and unit + live UDS tests.
  * [x] **1b:** Python async UDS client (`FreefallClient`) + CLI (`doctor`, `daemon`, `inspect`, `annotate`, `act`, `safety`) + unit & live IPC tests.
* [x] **Phase 2 — Open-Weights Vision Agent (`coach` & `run` modes)**
  * Pluggable `Brain` backend (`mlx-vlm` with presets `fast`: `Qwen3-VL-2B`, `balanced`: `Qwen3-VL-4B`, `smart`: `Qwen4-35B-A3B`, `gui`: `UI-TARS-1.5-7B`), multi-action batching, zero-VLM deterministic fast-path, duplicate-action suppression, and 3-layer destructive-action confirmation gates.
  * **Coach Mode** (`freefall coach "..."`): live AX-snapped on-screen annotations with zero mouse/keyboard control (plus `--follow` step-by-step tracking).
  * **Autonomous Mode** (`freefall run "..."`): full perceive → ground → guardrail → act → verify loop with live Yield/Stop handling.
* [ ] **Phase 3 — Full-Duplex Voice & Barge-In (`freefall voice`)**
  * [x] CPU Silero + Whisper → coach → Kokoro with onset prefetch and interruptible playback.
  * [x] In-memory follow-ups, native and CPU echo handling, device recovery, timing metrics and synthetic benchmarks.
  * [x] Opt-in desktop commands with physical HUD confirmation and existing action guardrails.
  * [x] Bind each risky-step review to its target and refuse stale actions after same-app document, window or focus switches (deterministic tests only).
  * [ ] Verify the live voice loop with speakers and headphones. Measure speech onset to audible cutoff and exercise approval, expiry, mouse Yield, and double-Esc Stop. Switch documents, windows and focused controls inside one app during review and confirm the stale action is rejected before dispatch.
* [ ] **Phase 4 — Reproducible Showcase & Benchmarks**
  * [ ] Reproduce the Notes walkthrough from a fresh source checkout with the `fast` profile. Record setup, model downloads, permissions, and the hardware and audio route used. Run offline after setup. Lead the demo with a spoken coaching question, an on-screen annotation, and an interruption during the reply. In a short follow-on, physically approve one edit in a disposable note and verify the final text in Notes. Show the actual waits and outcomes.
  * [ ] Publish a small task set for Notes, System Settings, and one Chromium-based app. Report pointing accuracy, verified task success, and p50/p95 time to visible feedback with sample count and cold/warm status. Record approval wait separately. Use the failures to choose whether to refresh screen context, improve Accessibility grounding, or evaluate OCR.
  * [ ] Measure hardware use by model profile on the M5 Pro test machine. Record tested unified memory, model download size, peak memory during a task, and whether optional voice was enabled. Publish the tested configuration and label gaps in the [hardware requirements](#target-environment).
  * [ ] Document local signing and permissions. Verify how privacy presets affect both screenshot pixels and Accessibility context before describing what each preset excludes. See the [Accessibility exclusion proposal](docs/design/ax-privacy-exclusions.md): today `--exclude` filters pixels only, and an excluded window can hide what the model is pointing at.
  * [ ] Refresh the [differentiators](#what-distinguishes-freefall) when the showcase and benchmarks are published. Recheck them at later milestones and after material changes in comparable projects.
* [ ] **Phase 5 — Landing Page**
  * Open-source project landing page showcasing live demos, architecture, benchmarks, and quickstart.

**Longer-term parity and exploration.** Track each workflow as demonstrated, partial, or open. Start with switching between voice and text within a task, steering while actions are underway, and multi-step work across Mac apps. Use first-hand results and dated references to identify genuine gaps in either direction. Prioritize experiments that demonstrate what local inference and native Mac integration make possible together.

---

## Target Environment

* **Hardware requirement.** An Apple Silicon Mac for the local MLX model path. Optional voice needs a microphone and an audio output device. The default speech weights take about 410 MiB of disk space in addition to the vision weights and dependencies. See [voice setup](#try-voice-coaching-phase-3-preview).
* **Current hardware target.** M5 Pro and higher-end Apple Silicon Macs. The development and test baseline is an M5 Pro with 48 GB unified memory. Minimum unified memory and vision model storage by profile still need verification.
* **OS and toolchain.** The Swift package declares macOS 14 as its deployment target and Swift tools 6.0. The end-to-end development environment is macOS 27 with Swift 6.4 and Python 3.12 managed by `uv`. The package deployment target alone does not establish compatibility for the full model and voice stack.
* **`smart` profile check (2026-12-15).** `mlx-community/Qwen4-35B-A3B-4bit` exists on Hugging Face as an `image-text-to-text` MLX conversion (`qwen4_moe`, 4-bit, about 32 GB of weights, text and image input only). The locked `mlx-vlm` 0.8.4 maps `qwen4_moe` to a vision-language model and parses its `config.json`, and the chat template accepts `enable_thinking`. Weights have not been loaded or timed, so peak memory, latency and plan quality remain unverified. Older `mlx-vlm` releases allowed by `pyproject.toml` (`>=0.3.0`) may not recognize `qwen4_moe`; use `uv sync` with the lockfile.
* **macOS permissions.** Screen Recording and Accessibility for desktop observation and control, plus Microphone for optional voice.

---

## Contributing & Security

* **Contributing:** See [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md) for local setup, tests, and architectural invariants.
* **Security & Safety:** See [SECURITY.md](SECURITY.md) for our local-first safety model and how to report vulnerabilities privately.
* **Community:** All participants are expected to follow our [Code of Conduct](CODE_OF_CONDUCT.md).

---

## License

`freefall` is released under the [MIT License](LICENSE).
