---
id: AOSV1-005
title: "Enforce the feature freeze and release-gate process"
epic: E00
epic_name: "Product contract and governance"
priority: P0
phase: 0
status: proposed
dependencies:
  - AOSV1-002
  - AOSV1-003
  - AOSV1-004
review_findings:
  - F38
  - F39
---

# AOSV1-005 — Enforce the feature freeze and release-gate process

## Objective

Freeze nonessential expansion until the stop-ship safety, workflow, review-completeness, and evaluation gates are met.

## Why this exists

This task implements part of **Product contract and governance**. It addresses review finding(s) `F38`, `F39` and is ordered in phase 0 with priority P0.

## Included scope

- Freeze new engine adapters, graph visualizations, roles, heuristic intelligence, automated skills, broader auto-merge, native mobile work, compliance marketing, and recursive self-improvement.
- Define who can waive a freeze, what evidence is required, and how the waiver is recorded.
- Create a release-gate dashboard covering the seven independently testable claims from the review.

## Acceptance criteria

- [ ] Frozen work cannot be admitted without an explicit recorded exception.
- [ ] Each release gate has an owner, test, current status, and evidence link.
- [ ] Unfreezing requires all predecessor gates rather than a prose declaration.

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

- `README.md`
- `AGENTS.md`
- `docs/`
- `agentos/web/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-002`, `AOSV1-003`, `AOSV1-004`

## Traceability

- **F38:** Nonessential expansion should be frozen until the stop-ship safety, correctness, completeness, and evaluation gates are satisfied.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
