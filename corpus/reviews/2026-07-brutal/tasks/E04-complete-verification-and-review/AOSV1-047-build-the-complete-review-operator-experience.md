---
id: AOSV1-047
title: "Build the complete-review operator experience"
epic: E04
epic_name: "Complete verification and review"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-037
  - AOSV1-038
  - AOSV1-040
  - AOSV1-041
  - AOSV1-042
  - AOSV1-043
  - AOSV1-044
  - AOSV1-045
  - AOSV1-046
review_findings:
  - F04
  - F13
  - F25
  - F28
---

# AOSV1-047 — Build the complete-review operator experience

## Objective

Present manifests, coverage, deterministic findings, verification attestations, chunks, reviewer identity, and unresolved evidence clearly on desktop and mobile.

## Why this exists

This task implements part of **Complete verification and review**. It addresses review finding(s) `F04`, `F13`, `F25`, `F28` and is ordered in phase 1 with priority P0.

## Included scope

- Show full coverage percentage and uncovered items.
- Provide file/chunk navigation without encouraging blind approval.
- Display exact-head and policy binding.
- Allow export of the complete review packet.

## Acceptance criteria

- [ ] A fifteen-second approval card summarizes risk without hiding missing evidence.
- [ ] A deep review path exposes every changed artifact and verdict.
- [ ] Desktop, mobile, push, and future native surfaces remain semantically equivalent.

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

`AOSV1-037`, `AOSV1-038`, `AOSV1-040`, `AOSV1-041`, `AOSV1-042`, `AOSV1-043`, `AOSV1-044`, `AOSV1-045`, `AOSV1-046`

## Traceability

- **F04:** The local-first cockpit, attention queue, mobile/desktop parity, receipts, and read-only GET architecture are meaningful current strengths.
- **F13:** The independent reviewer can currently approve a truncated diff and therefore incomplete evidence.
- **F25:** The defensible wedge is the combination of exact authority, mandatory independent recorded review, causal provenance, and exact-head delivery.
- **F28:** Review must be complete and fail closed through a full manifest, hashes, deterministic chunks, coverage aggregation, and exact binding.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
