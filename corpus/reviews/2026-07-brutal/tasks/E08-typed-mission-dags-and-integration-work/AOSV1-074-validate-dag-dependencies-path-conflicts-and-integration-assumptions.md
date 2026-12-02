---
id: AOSV1-074
title: "Validate DAG dependencies, path conflicts, and integration assumptions"
epic: E08
epic_name: "Typed mission DAGs and integration work"
priority: P2
phase: 3
status: proposed
dependencies:
  - AOSV1-030
  - AOSV1-072
  - AOSV1-073
review_findings:
  - F11
  - F32
---

# AOSV1-074 — Validate DAG dependencies, path conflicts, and integration assumptions

## Objective

Mechanically reject cycles, impossible ordering, conflicting writable paths, and incompatible child assumptions before approval.

## Why this exists

This task implements part of **Typed mission DAGs and integration work**. It addresses review finding(s) `F11`, `F32` and is ordered in phase 3 with priority P2.

## Included scope

- Build DAG validation and topological ordering.
- Reuse durable path semantics for conflict analysis.
- Require explicit shared-interface contracts where children interact.
- Flag likely merge conflicts and duplicated work.

## Acceptance criteria

- [ ] Invalid DAGs cannot be approved.
- [ ] Parallel children are demonstrably independent or intentionally coordinated.
- [ ] Conflict explanations are visible in the approval evidence pack.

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

`AOSV1-030`, `AOSV1-072`, `AOSV1-073`

## Traceability

- **F11:** Admission, leases, engine capacity, polling, retry, cancellation, and terminal transitions have concurrency race exposure.
- **F32:** Large work should be represented as a typed dependency DAG with independently verified children and an explicit integration mission.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
