---
id: AOSV1-027
title: "Implement the transactional workflow reducer"
epic: E03
epic_name: "Transactional workflow correctness"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-026
review_findings:
  - F10
  - F11
  - F27
  - F39
---

# AOSV1-027 — Implement the transactional workflow reducer

## Objective

Move lifecycle authority into a reducer that applies commands and observed events through compare-and-swap transitions.

## Why this exists

This task implements part of **Transactional workflow correctness**. It addresses review finding(s) `F10`, `F11`, `F27`, `F39` and is ordered in phase 1 with priority P0.

## Included scope

- Define workflow commands and observed events separately.
- Apply state change, workflow version, and emitted effects atomically.
- Reject stale commands using the expected version or prior state.
- Keep read projections outside the authority path.

## Acceptance criteria

- [ ] A stale poller cannot overwrite a newer state.
- [ ] Every transition records the causal command or observation.
- [ ] Reducer tests exhaustively cover the transition table.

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

`AOSV1-026`

## Traceability

- **F10:** Mission state transitions are not enforced through compare-and-swap or a legal transition reducer.
- **F11:** Admission, leases, engine capacity, polling, retry, cancellation, and terminal transitions have concurrency race exposure.
- **F27:** The workflow needs transactional transitions, durable ownership, leases, outbox effects, restart recovery, and race testing.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
