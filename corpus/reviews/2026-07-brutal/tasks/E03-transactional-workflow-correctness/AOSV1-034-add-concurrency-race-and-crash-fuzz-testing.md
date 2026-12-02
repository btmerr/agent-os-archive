---
id: AOSV1-034
title: "Add concurrency, race, and crash-fuzz testing"
epic: E03
epic_name: "Transactional workflow correctness"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-029
  - AOSV1-030
  - AOSV1-031
  - AOSV1-032
  - AOSV1-033
review_findings:
  - F10
  - F11
  - F12
  - F27
  - F39
---

# AOSV1-034 — Add concurrency, race, and crash-fuzz testing

## Objective

Test the workflow under simultaneous API calls, pollers, workers, restarts, delays, duplicate events, and injected failures.

## Why this exists

This task implements part of **Transactional workflow correctness**. It addresses review finding(s) `F10`, `F11`, `F12`, `F27`, `F39` and is ordered in phase 1 with priority P0.

## Included scope

- Cover start/start, start/cancel, poll/retry, poll/poll, terminal/terminal, effect/effect, lease expiry, server death, runtime death, and database busy conditions.
- Use randomized schedules and deterministic seeds.
- Assert workflow invariants and absence of duplicate effects.

## Acceptance criteria

- [ ] The test suite reproduces at least one pre-fix stale-state race.
- [ ] Thousands of randomized schedules complete without invariant violation.
- [ ] Failures preserve enough trace to replay the schedule.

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

`AOSV1-029`, `AOSV1-030`, `AOSV1-031`, `AOSV1-032`, `AOSV1-033`

## Traceability

- **F10:** Mission state transitions are not enforced through compare-and-swap or a legal transition reducer.
- **F11:** Admission, leases, engine capacity, polling, retry, cancellation, and terminal transitions have concurrency race exposure.
- **F12:** External effects and idempotency need a durable outbox and restart-safe workers rather than process-local coordination alone.
- **F27:** The workflow needs transactional transitions, durable ownership, leases, outbox effects, restart recovery, and race testing.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
