---
id: AOSV1-081
title: "Implement request-evidence and checkpoint controls"
epic: E09
epic_name: "Interactive supervision and attention"
priority: P2
phase: 3
status: proposed
dependencies:
  - AOSV1-023
  - AOSV1-037
  - AOSV1-045
  - AOSV1-078
review_findings:
  - F04
  - F33
---

# AOSV1-081 — Implement request-evidence and checkpoint controls

## Objective

Let the operator ask for current facts and capture inspectable intermediate state without trusting model narration.

## Why this exists

This task implements part of **Interactive supervision and attention**. It addresses review finding(s) `F04`, `F33` and is ordered in phase 3 with priority P2.

## Included scope

- Request live diff stats, changed files, logs, runtime state, test progress, and budget use.
- Create immutable checkpoint commits or snapshots.
- Bind checkpoint evidence to the active epoch.
- Avoid turning reads into mission-advancing side effects.

## Acceptance criteria

- [ ] Requested evidence is observed by the harness.
- [ ] Checkpoint creation is deterministic and does not imply acceptance.
- [ ] A checkpoint can be inspected or forked without corrupting the active run.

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

`AOSV1-023`, `AOSV1-037`, `AOSV1-045`, `AOSV1-078`

## Traceability

- **F04:** The local-first cockpit, attention queue, mobile/desktop parity, receipts, and read-only GET architecture are meaningful current strengths.
- **F33:** Interactive supervision should support pause, resume, steer, answer, request evidence, checkpoint, fork, reroute, escalate, compare, and terminate.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
