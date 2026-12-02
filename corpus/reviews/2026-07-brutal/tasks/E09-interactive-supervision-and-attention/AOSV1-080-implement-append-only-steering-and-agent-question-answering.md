---
id: AOSV1-080
title: "Implement append-only steering and agent question answering"
epic: E09
epic_name: "Interactive supervision and attention"
priority: P2
phase: 3
status: proposed
dependencies:
  - AOSV1-023
  - AOSV1-027
  - AOSV1-078
review_findings:
  - F02
  - F33
---

# AOSV1-080 — Implement append-only steering and agent question answering

## Objective

Allow mid-run clarification without silently changing the approved mission.

## Why this exists

This task implements part of **Interactive supervision and attention**. It addresses review finding(s) `F02`, `F33` and is ordered in phase 3 with priority P2.

## Included scope

- Classify steering as non-consequential guidance or authority-changing revision.
- Require reapproval when scope, policy, success criteria, or bounds change.
- Support structured agent questions and operator answers.
- Pass the full intervention history to later review.

## Acceptance criteria

- [ ] A steer cannot expand authority without a new digest.
- [ ] Questions can pause or continue according to policy.
- [ ] Reviewers see exactly what changed in the instructions.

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

`AOSV1-023`, `AOSV1-027`, `AOSV1-078`

## Traceability

- **F02:** The one-digest approval model, exact base commit, observed facts, and exact-head delivery are core strengths that must not regress.
- **F33:** Interactive supervision should support pause, resume, steer, answer, request evidence, checkpoint, fork, reroute, escalate, compare, and terminate.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
