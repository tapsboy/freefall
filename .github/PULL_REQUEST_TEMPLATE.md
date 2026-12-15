## Summary
Briefly describe what this PR changes and why.

## Changes
- [ ] `core/` (Swift sidecar)
- [ ] `src/freefall/` (Python orchestrator / CLI / Brain)
- [ ] Docs (`README.md`, `AGENTS.md`)

## Verification
- [ ] `swift test --package-path core` passes (0 warnings)
- [ ] `uv run pytest -v` passes
- [ ] Manually tested on macOS (describe what you tested)

## Checklist
- [ ] Respects the invariants in `AGENTS.md` (coordinate normalization, HUD self-exclusion, `0x46524545` event tagging, safety gate)
- [ ] Updated `README.md` / `AGENTS.md` if architecture, protocol, or CLI changed
