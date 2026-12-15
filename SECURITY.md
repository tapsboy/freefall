# Security Policy

Because `freefall` captures your screen, reads accessibility trees, and injects synthetic mouse/keyboard events locally on macOS, security and human safety are first-class design requirements.

---

## Security & Safety Model

* **100% Local Processing:** `freefall` does not send screen frames, accessibility data, or audio to external servers by default.
* **User-Scoped IPC Socket:** The `freefall-core` Unix Domain Socket (`~/Library/Caches/freefall/core.sock`) is created with `0600` permissions so only your local macOS user account can connect.
* **Tagged Synthetic Input & Physical Takeover:** All synthetic `CGEvent`s carry `kCGEventSourceUserData = 0x46524545`. Physical mouse movement/clicks immediately transition `freefall-core` to `YIELDED`, and double-`Esc` transitions to `STOPPED`, blocking further synthetic input inside the Swift sidecar regardless of Python state.
* **Privacy App Exclusion:** `ScreenCaptureKit` capture supports `excludedBundleIDs` so sensitive applications (password managers, messaging apps) can be excluded from frames.
* **Destructive Action Guardrails (Phase 2+):** High-consequence UI actions (*Delete*, *Send*, *Pay*, terminal `rm`/`sudo`) require explicit human confirmation before execution.

> **Disclaimer:** `freefall` is an experimental open-source project. Always keep an eye on autonomous actions and use double-`Esc` or mouse movement to take back control immediately if anything unexpected happens.

---

## Reporting a Vulnerability

**Please do not report security vulnerabilities via public GitHub Issues.**

If you discover a security issue (for example, a safety-gate bypass, privilege/socket exposure, prompt-injection guardrail bypass, or unintended screen data leakage):

1. Use **GitHub Private Vulnerability Reporting** under the repository's **Security → Advisories → Report a vulnerability** tab.
2. Include a clear description, reproduction steps, macOS/Swift/Python versions, and any suggested mitigation.

We will acknowledge reports promptly and coordinate a fix before public disclosure.
