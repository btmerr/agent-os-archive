---
id: AOSV1-046
title: "Enforce reviewer tiers and fallback semantics at runtime"
epic: E04
epic_name: "Complete verification and review"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-024
  - AOSV1-041
  - AOSV1-042
  - AOSV1-043
review_findings:
  - F17
  - F25
  - F28
---

# AOSV1-046 — Enforce reviewer tiers and fallback semantics at runtime

## Objective

Turn light, standard, and strict reviewer tiers from advisory metadata into actual policy.

## Why this exists

This task implements part of **Complete verification and review**. It addresses review finding(s) `F17`, `F25`, `F28` and is ordered in phase 1 with priority P0.

## Included scope

- Define required reviewer count, independence, fallback constraints, reasoning budget, and failure behavior for each tier.
- Prevent same-provider fallback when strict independence is required.
- Distinguish transport failure from substantive blocker.
- Record all attempts and errors.

## Acceptance criteria

- [ ] Selected tier behavior is deterministic and mission-bound.
- [ ] All-reviewers-failed cannot be mistaken for code rejection.
- [ ] Strict review cannot complete without the required independent coverage.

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

`AOSV1-024`, `AOSV1-041`, `AOSV1-042`, `AOSV1-043`

## Traceability

- **F17:** The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.
- **F25:** The defensible wedge is the combination of exact authority, mandatory independent recorded review, causal provenance, and exact-head delivery.
- **F28:** Review must be complete and fail closed through a full manifest, hashes, deterministic chunks, coverage aggregation, and exact binding.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
