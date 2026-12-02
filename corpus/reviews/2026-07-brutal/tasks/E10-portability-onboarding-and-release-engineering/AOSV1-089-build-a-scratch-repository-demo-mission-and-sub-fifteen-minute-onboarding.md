---
id: AOSV1-089
title: "Build a scratch-repository demo mission and sub-fifteen-minute onboarding"
epic: E10
epic_name: "Portability, onboarding, and release engineering"
priority: P1
phase: 3
status: proposed
dependencies:
  - AOSV1-017
  - AOSV1-025
  - AOSV1-047
  - AOSV1-055
  - AOSV1-087
  - AOSV1-088
review_findings:
  - F25
  - F34
---

# AOSV1-089 — Build a scratch-repository demo mission and sub-fifteen-minute onboarding

## Objective

Let a stranger experience the complete safe loop without risking an existing repository.

## Why this exists

This task implements part of **Portability, onboarding, and release engineering**. It addresses review finding(s) `F25`, `F34` and is ordered in phase 3 with priority P1.

## Included scope

- Create a disposable demo repository and bounded task.
- Guide engine selection, policy, planning, approval, run, verification, review, and evidence inspection.
- Measure time and failure points.
- Offer a clean transition to the user’s first real repository.

## Acceptance criteria

- [ ] A supported fresh environment reaches a reviewed result in under fifteen minutes.
- [ ] The demo uses the same runtime and evidence path as real work.
- [ ] Failure states preserve progress and explain recovery.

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

- `pyproject.toml`
- `agentos/cli.py`
- `agentos/doctor.py`
- `agentos/config.py`
- `tools/`
- `docs/`
- `tests/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-017`, `AOSV1-025`, `AOSV1-047`, `AOSV1-055`, `AOSV1-087`, `AOSV1-088`

## Traceability

- **F25:** The defensible wedge is the combination of exact authority, mandatory independent recorded review, causal provenance, and exact-head delivery.
- **F34:** The product needs portable macOS/Linux runtime support, simple packaging, engine/auth detection, a demo mission, and first success in under fifteen minutes.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
