---
id: AOSV1-075
title: "Implement child approval, DAG scheduling, and failure propagation"
epic: E08
epic_name: "Typed mission DAGs and integration work"
priority: P2
phase: 3
status: proposed
dependencies:
  - AOSV1-027
  - AOSV1-029
  - AOSV1-030
  - AOSV1-031
  - AOSV1-072
  - AOSV1-073
  - AOSV1-074
review_findings:
  - F27
  - F32
---

# AOSV1-075 — Implement child approval, DAG scheduling, and failure propagation

## Objective

Run independently approved child missions according to dependencies and policy while preserving parent truth.

## Why this exists

This task implements part of **Typed mission DAGs and integration work**. It addresses review finding(s) `F27`, `F32` and is ordered in phase 3 with priority P2.

## Included scope

- Define parent-level approval options and per-child digest behavior.
- Schedule ready children through transactional leases.
- Propagate failure, cancellation, revision, and retry deterministically.
- Avoid auto-canceling unrelated completed work.

## Acceptance criteria

- [ ] No child runs without valid authority.
- [ ] Dependency completion is based on observed accepted outcomes, not model claims.
- [ ] Parent state remains truthful under partial completion.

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

- `agentos/mission.py`
- `agentos/workflow/`
- `agentos/oracle/`
- `agentos/web/`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-027`, `AOSV1-029`, `AOSV1-030`, `AOSV1-031`, `AOSV1-072`, `AOSV1-073`, `AOSV1-074`

## Traceability

- **F27:** The workflow needs transactional transitions, durable ownership, leases, outbox effects, restart recovery, and race testing.
- **F32:** Large work should be represented as a typed dependency DAG with independently verified children and an explicit integration mission.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
