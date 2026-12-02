---
id: AOSV1-082
title: "Implement fork, executor change, and reviewer escalation"
epic: E09
epic_name: "Interactive supervision and attention"
priority: P2
phase: 3
status: proposed
dependencies:
  - AOSV1-019
  - AOSV1-024
  - AOSV1-028
  - AOSV1-043
  - AOSV1-046
  - AOSV1-078
review_findings:
  - F17
  - F33
---

# AOSV1-082 — Implement fork, executor change, and reviewer escalation

## Objective

Allow deliberate comparison or recovery without reusing invalid authority or evidence.

## Why this exists

This task implements part of **Interactive supervision and attention**. It addresses review finding(s) `F17`, `F33` and is ordered in phase 3 with priority P2.

## Included scope

- Fork from base or checkpoint into a new run lineage.
- Select a different capable executor through admission.
- Escalate review tier or add reviewers without weakening prior requirements.
- Track comparative cost and outcome.

## Acceptance criteria

- [ ] Forks have separate run identities and evidence.
- [ ] Changing executor does not mutate the approved mission silently.
- [ ] Escalated review remains bound to the same exact head or triggers new review.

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

- `agentos/attention.py`
- `agentos/service.py`
- `agentos/server.py`
- `agentos/web/`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-019`, `AOSV1-024`, `AOSV1-028`, `AOSV1-043`, `AOSV1-046`, `AOSV1-078`

## Traceability

- **F17:** The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.
- **F33:** Interactive supervision should support pause, resume, steer, answer, request evidence, checkpoint, fork, reroute, escalate, compare, and terminate.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
