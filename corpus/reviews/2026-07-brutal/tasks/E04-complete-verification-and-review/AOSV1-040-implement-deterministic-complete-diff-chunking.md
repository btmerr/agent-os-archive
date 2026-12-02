---
id: AOSV1-040
title: "Implement deterministic complete diff chunking"
epic: E04
epic_name: "Complete verification and review"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-037
  - AOSV1-038
  - AOSV1-039
review_findings:
  - F13
  - F28
---

# AOSV1-040 — Implement deterministic complete diff chunking

## Objective

Review arbitrarily large changes without truncating evidence.

## Why this exists

This task implements part of **Complete verification and review**. It addresses review finding(s) `F13`, `F28` and is ordered in phase 1 with priority P0.

## Included scope

- Chunk by complete file or deterministic ranges with stable identifiers.
- Include manifest context and cross-file references in each chunk.
- Guarantee that every changed item maps to one or more chunks.
- Set resource limits without dropping content.

## Acceptance criteria

- [ ] Re-running chunk generation on the same base/head produces identical chunk IDs and coverage.
- [ ] No truncation marker can coexist with an approval path.
- [ ] Chunk order and coverage are independently verifiable.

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

`AOSV1-037`, `AOSV1-038`, `AOSV1-039`

## Traceability

- **F13:** The independent reviewer can currently approve a truncated diff and therefore incomplete evidence.
- **F28:** Review must be complete and fail closed through a full manifest, hashes, deterministic chunks, coverage aggregation, and exact binding.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
