---
id: AOSV1-036
title: "Decompose MissionService into explicit domains"
epic: E03
epic_name: "Transactional workflow correctness"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-026
  - AOSV1-027
  - AOSV1-029
  - AOSV1-031
  - AOSV1-033
  - AOSV1-035
review_findings:
  - F16
  - F27
---

# AOSV1-036 — Decompose MissionService into explicit domains

## Objective

Split planning commands, workflow reduction, scheduling, execution, verification, review, delivery, effects, memory, and read projections into independently testable components.

## Why this exists

This task implements part of **Transactional workflow correctness**. It addresses review finding(s) `F16`, `F27` and is ordered in phase 1 with priority P0.

## Included scope

- Define narrow interfaces and ownership for each domain.
- Remove direct SQL and external side effects from the command facade.
- Keep graph/projection reads out of transition logic unless required by a typed guard.
- Migrate incrementally without changing public behavior.

## Acceptance criteria

- [ ] MissionService becomes a thin orchestration facade or is removed.
- [ ] Each domain has focused unit tests and stable error contracts.
- [ ] The canonical end-to-end loop still passes without weakening invariants.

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

- `agentos/workflow/`
- `agentos/service.py`
- `agentos/server.py`
- `agentos/runner/`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-026`, `AOSV1-027`, `AOSV1-029`, `AOSV1-031`, `AOSV1-033`, `AOSV1-035`

## Traceability

- **F16:** MissionService has accumulated too many responsibilities and should be decomposed into explicit workflow and effect domains.
- **F27:** The workflow needs transactional transitions, durable ownership, leases, outbox effects, restart recovery, and race testing.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
