---
id: AOSV1-042
title: "Aggregate complete review coverage before approval"
epic: E04
epic_name: "Complete verification and review"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-040
  - AOSV1-041
review_findings:
  - F13
  - F28
  - F39
---

# AOSV1-042 — Aggregate complete review coverage before approval

## Objective

Produce a final verdict only after every manifest item has valid coverage and all deterministic gates pass.

## Why this exists

This task implements part of **Complete verification and review**. It addresses review finding(s) `F13`, `F28`, `F39` and is ordered in phase 1 with priority P0.

## Included scope

- Track chunk assignment, completion, retries, fallbacks, and unresolved items.
- Require zero uncovered entries.
- Combine blockers without losing reviewer provenance.
- Support strict-tier multiple reviewers where policy requires it.

## Acceptance criteria

- [ ] A reviewer cannot approve a subset of the change.
- [ ] Coverage is machine-checkable from the evidence pack.
- [ ] Any missing or failed chunk keeps delivery blocked.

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

`AOSV1-040`, `AOSV1-041`

## Traceability

- **F13:** The independent reviewer can currently approve a truncated diff and therefore incomplete evidence.
- **F28:** Review must be complete and fail closed through a full manifest, hashes, deterministic chunks, coverage aggregation, and exact binding.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
