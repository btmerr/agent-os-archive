---
id: AOSV1-026
title: "Define the legal mission transition table"
epic: E03
epic_name: "Transactional workflow correctness"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-004
review_findings:
  - F10
  - F27
---

# AOSV1-026 — Define the legal mission transition table

## Objective

Represent every allowed state transition, triggering command or observation, guard, and side effect in one canonical machine-readable table.

## Why this exists

This task implements part of **Transactional workflow correctness**. It addresses review finding(s) `F10`, `F27` and is ordered in phase 1 with priority P0.

## Included scope

- Cover normal, side, retry, recovery, supersession, cancellation, delivery, and merge paths.
- Identify transitions that require an expected prior state and exact run ownership.
- Generate documentation and validation tests from the table.

## Acceptance criteria

- [ ] No service method may assign an arbitrary state outside the transition API.
- [ ] Illegal transitions fail with stable codes.
- [ ] The table covers every current state and existing recovery path.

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

`AOSV1-004`

## Traceability

- **F10:** Mission state transitions are not enforced through compare-and-swap or a legal transition reducer.
- **F27:** The workflow needs transactional transitions, durable ownership, leases, outbox effects, restart recovery, and race testing.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
