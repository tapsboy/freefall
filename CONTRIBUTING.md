# Contributing to `freefall`

Thanks for your interest in contributing to `freefall`! This project is an open-source showcase exploring real-time, local-first desktop control on macOS / Apple Silicon with open-weight models. We optimize for **clarity, hackability, and clean architectural seams**.

Before opening a PR, please read [AGENTS.md](AGENTS.md) for the hard architectural invariants (Swift vs. Python boundaries, canonical coordinate space, HUD self-exclusion, synthetic input tagging, and MLX GPU isolation).

---

## Local Setup

### Prerequisites
* Apple Silicon Mac (macOS 14+ with `ScreenCaptureKit`, Swift 6+)
* [`uv`](https://docs.astral.sh/uv/) (manages Python 3.12 automatically)

### Build & Run Tests

```bash
# 1. Build the native Swift sidecar (zero external dependencies, no Xcode GUI required)
swift build --package-path core

# 2. Sync the Python 3.12 environment
uv sync

# 3. Verify macOS permissions & sidecar health
uv run freefall doctor

# 4. Run both test suites
swift test --package-path core
uv run pytest -v
```

---

## Engineering Guidelines

* **Respect the Swift / Python Boundary:** All macOS-native APIs (`ScreenCaptureKit`, `AXUIElement`, `CGEvent`, `CGEventTap`, `NSWindow`) belong in `core/` (`freefall-core`). Do not introduce PyObjC into Python.
* **Keep `core/` Zero-Warning under Swift 6:** All changes in `core/` should compile cleanly with `swift build --package-path core` and pass `swift test --package-path core`.
* **Preserve Safety Invariants:**
  * Every synthetic `CGEvent` must remain tagged with `0x46524545` (`"FREE"`).
  * `Capture.swift` must always exclude `freefall-core`'s own windows/application from capture.
  * Never bypass the `YIELDED` / `STOPPED` safety gate enforced inside `freefall-core`.
* **Keep Docs Alive:** If you add a CLI command, change the IPC schema, or ship a milestone, update `README.md` and `AGENTS.md` in the same PR.
* **Small, Demoable Slices:** Prefer focused PRs that leave `freefall` in a working, testable state.

---

## Submitting a Pull Request

1. Fork the repo and create a branch from `main`.
2. Make your changes and add/update tests in `core/Tests/FreefallCoreTests/` or `tests/`.
3. Ensure both `swift test --package-path core` and `uv run pytest -v` pass.
4. Open a PR using the repository template, explaining the motivation and how you verified it on macOS.

---

## Code of Conduct

All contributors and community members are expected to uphold our [Code of Conduct](CODE_OF_CONDUCT.md).
