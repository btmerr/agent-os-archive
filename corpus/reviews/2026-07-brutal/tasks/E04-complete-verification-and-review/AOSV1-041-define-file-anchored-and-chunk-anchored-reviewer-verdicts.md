---
id: AOSV1-041
title: "Define file-anchored and chunk-anchored reviewer verdicts"
epic: E04
epic_name: "Complete verification and review"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-040
review_findings:
  - F13
  - F28
---

# AOSV1-041 — Define file-anchored and chunk-anchored reviewer verdicts

## Objective

Require reviewers to return structured findings tied to exact evidence units.

## Why this exists

This task implements part of **Complete verification and review**. It addresses review finding(s) `F13`, `F28` and is ordered in phase 1 with priority P0.

## Included scope

- Add chunk ID, file path, line/range where applicable, severity, blocker category, and explanation.
- Reject vague blockers and vague approvals.
- Separate reviewer transport failure, incomplete review, policy violation, and code defect.

## Acceptance criteria

- [ ] Every blocking finding names the evidence it concerns.
- [ ] An approval states which chunks were reviewed.
- [ ] Malformed or incomplete verdicts fail over or block without consuming fix budget incorrectly.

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

`AOSV1-040`

## Traceability

- **F13:** The independent reviewer can currently approve a truncated diff and therefore incomplete evidence.
- **F28:** Review must be complete and fail closed through a full manifest, hashes, deterministic chunks, coverage aggregation, and exact binding.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
