---
id: AOSV1-079
title: "Implement pause, resume, terminate, and preserve-worktree controls"
epic: E09
epic_name: "Interactive supervision and attention"
priority: P2
phase: 3
status: proposed
dependencies:
  - AOSV1-012
  - AOSV1-028
  - AOSV1-032
  - AOSV1-033
  - AOSV1-078
review_findings:
  - F27
  - F33
---

# AOSV1-079 — Implement pause, resume, terminate, and preserve-worktree controls

## Objective

Give the operator reliable lifecycle controls that work across supported runtimes and survive service restart.

## Why this exists

This task implements part of **Interactive supervision and attention**. It addresses review finding(s) `F27`, `F33` and is ordered in phase 3 with priority P2.

## Included scope

- Pause or checkpoint only when the runtime supports it.
- Resume under the same or explicitly new epoch.
- Terminate the complete process tree.
- Offer discard, preserve for inspection, or create recovery branch outcomes.

## Acceptance criteria

- [ ] Controls are idempotent and reflected in workflow state.
- [ ] Terminate proves process-tree death.
- [ ] Preserved work cannot be delivered without fresh verification and review.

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

`AOSV1-012`, `AOSV1-028`, `AOSV1-032`, `AOSV1-033`, `AOSV1-078`

## Traceability

- **F27:** The workflow needs transactional transitions, durable ownership, leases, outbox effects, restart recovery, and race testing.
- **F33:** Interactive supervision should support pause, resume, steer, answer, request evidence, checkpoint, fork, reroute, escalate, compare, and terminate.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
