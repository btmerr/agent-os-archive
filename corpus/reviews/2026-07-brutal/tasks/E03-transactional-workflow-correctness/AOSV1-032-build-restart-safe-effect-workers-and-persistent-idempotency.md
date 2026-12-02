---
id: AOSV1-032
title: "Build restart-safe effect workers and persistent idempotency"
epic: E03
epic_name: "Transactional workflow correctness"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-031
review_findings:
  - F12
  - F27
---

# AOSV1-032 — Build restart-safe effect workers and persistent idempotency

## Objective

Process the outbox with leases, bounded retries, dead-letter handling, and durable receipts.

## Why this exists

This task implements part of **Transactional workflow correctness**. It addresses review finding(s) `F12`, `F27` and is ordered in phase 1 with priority P0.

## Included scope

- Replace process-local idempotency caches for authoritative writes.
- Claim effects with worker epochs.
- Record remote identifiers and observed outcomes before marking complete.
- Support manual retry, abandon, and reconciliation.

## Acceptance criteria

- [ ] Server restart during any external call yields one eventual effect or an explicit unresolved state.
- [ ] Duplicate HTTP/API requests replay the stored result across restarts.
- [ ] Dead-letter effects page the operator with evidence.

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

`AOSV1-031`

## Traceability

- **F12:** External effects and idempotency need a durable outbox and restart-safe workers rather than process-local coordination alone.
- **F27:** The workflow needs transactional transitions, durable ownership, leases, outbox effects, restart recovery, and race testing.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
