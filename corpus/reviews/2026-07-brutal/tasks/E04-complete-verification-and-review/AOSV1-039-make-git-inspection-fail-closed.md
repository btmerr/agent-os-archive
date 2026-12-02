---
id: AOSV1-039
title: "Make Git inspection fail closed"
epic: E04
epic_name: "Complete verification and review"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-037
review_findings:
  - F14
  - F28
  - F39
---

# AOSV1-039 — Make Git inspection fail closed

## Objective

Replace empty-string or best-effort fallbacks with explicit blocking observations for every Git failure.

## Why this exists

This task implements part of **Complete verification and review**. It addresses review finding(s) `F14`, `F28`, `F39` and is ordered in phase 1 with priority P0.

## Included scope

- Check exit codes and stderr for diff, status, manifest, hash, and head inspection.
- Record failure evidence and stop before reviewer invocation.
- Add corruption, missing object, invalid commit, and command timeout tests.

## Acceptance criteria

- [ ] A failed git diff can never reach a reviewer as an empty change.
- [ ] Every inspection failure has a stable code and remediation hint.
- [ ] The pipeline cannot deliver with incomplete Git evidence.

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

- `agentos/overseer.py`
- `agentos/runner/verify.py`
- `agentos/review/`
- `agentos/evidence.py`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-037`

## Traceability

- **F14:** A git diff failure can be converted into an empty review input instead of a blocking failure.
- **F28:** Review must be complete and fail closed through a full manifest, hashes, deterministic chunks, coverage aggregation, and exact binding.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
