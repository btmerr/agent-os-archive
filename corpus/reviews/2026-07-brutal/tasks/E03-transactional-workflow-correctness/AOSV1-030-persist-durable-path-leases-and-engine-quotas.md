---
id: AOSV1-030
title: "Persist durable path leases and engine quotas"
epic: E03
epic_name: "Transactional workflow correctness"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-029
review_findings:
  - F11
  - F27
---

# AOSV1-030 — Persist durable path leases and engine quotas

## Objective

Replace implicit state-derived capacity checks with queryable, expiring, restart-safe lease records.

## Why this exists

This task implements part of **Transactional workflow correctness**. It addresses review finding(s) `F11`, `F27` and is ordered in phase 1 with priority P0.

## Included scope

- Record repository, normalized path prefixes, engine slot, mission, run, epoch, acquisition, and expiry.
- Support renewal, release, recovery, and conflict explanation.
- Add fairness and starvation controls for queued work.

## Acceptance criteria

- [ ] Leases survive service restart and are reconciled against live runtimes.
- [ ] Queued missions receive stable, human-readable blockers.
- [ ] Dead leases are reclaimed only after ownership proof.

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

`AOSV1-029`

## Traceability

- **F11:** Admission, leases, engine capacity, polling, retry, cancellation, and terminal transitions have concurrency race exposure.
- **F27:** The workflow needs transactional transitions, durable ownership, leases, outbox effects, restart recovery, and race testing.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
