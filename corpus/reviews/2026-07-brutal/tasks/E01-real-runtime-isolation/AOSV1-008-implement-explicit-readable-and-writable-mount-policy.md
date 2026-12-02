---
id: AOSV1-008
title: "Implement explicit readable and writable mount policy"
epic: E01
epic_name: "Real runtime isolation"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-006
  - AOSV1-007
review_findings:
  - F05
  - F07
  - F26
  - F39
---

# AOSV1-008 — Implement explicit readable and writable mount policy

## Objective

Make mission path declarations actual runtime capabilities rather than post-hoc drift checks.

## Why this exists

This task implements part of **Real runtime isolation**. It addresses review finding(s) `F05`, `F07`, `F26`, `F39` and is ordered in phase 1 with priority P0.

## Included scope

- Separate readable paths from writable paths.
- Mount undeclared host paths as absent, not merely read-only where possible.
- Keep the base repository immutable and expose only the allocated worktree.
- Handle temporary directories and tool caches through declared ephemeral mounts.

## Acceptance criteria

- [ ] Attempts to read an undeclared host secret fail.
- [ ] Attempts to write outside writable paths fail at the runtime boundary.
- [ ] Tests prove path traversal, symlink, mount, and temporary-directory edge cases.

## Verification

- [ ] Run the repository canonical suite: `python3 -m unittest discover -s tests`.
- [ ] Add targeted positive, negative, and fail-closed tests for this task.
- [ ] Where the task changes a user surface, verify both desktop and mobile behavior against the same graph truth.
- [ ] Attach observed evidence; model narration alone is not completion proof.

## Guardrails and explicit non-goals

- Do not weaken the one-digest authority model, exact-base binding, observed-facts rule, independent review, or exact-head delivery.
- Do not add unrelated frameworks, abstractions, tests, roles, adapters, or UI surfaces outside this packet.
- Any consequential expansion discovered during implementation must be proposed as a separate task.

## Suggested implementation areas

- `agentos/runtime/`
- `agentos/runner/`
- `agentos/service.py`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-006`, `AOSV1-007`

## Traceability

- **F05:** Current security and bounded-execution claims are stronger than the implementation can prove.
- **F07:** The current macOS sandbox leaves reads, keychain access, execution, and broad host visibility available.
- **F26:** A real runtime boundary must cover mounts, read/write policy, network egress, secrets, non-root execution, resource limits, process cleanup, and verification.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
