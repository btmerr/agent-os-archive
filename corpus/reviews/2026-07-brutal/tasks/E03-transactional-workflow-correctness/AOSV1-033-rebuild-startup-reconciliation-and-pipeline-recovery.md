---
id: AOSV1-033
title: "Rebuild startup reconciliation and pipeline recovery"
epic: E03
epic_name: "Transactional workflow correctness"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-027
  - AOSV1-028
  - AOSV1-030
  - AOSV1-031
  - AOSV1-032
review_findings:
  - F10
  - F11
  - F12
  - F27
---

# AOSV1-033 — Rebuild startup reconciliation and pipeline recovery

## Objective

Recover workflow ownership, runtime state, worktrees, leases, outbox effects, and orphaned stages from durable truth.

## Why this exists

This task implements part of **Transactional workflow correctness**. It addresses review finding(s) `F10`, `F11`, `F12`, `F27` and is ordered in phase 1 with priority P0.

## Included scope

- Classify each live or recorded run as active, completed, lost, orphaned, or conflicting.
- Resume only stages whose exact inputs and ownership remain valid.
- Require new review when the head or evidence changed.
- Make startup non-blocking while recovery proceeds through workers.

## Acceptance criteria

- [ ] Every interrupted stage has a deterministic recovery action.
- [ ] No recovery path silently reruns a consequential effect.
- [ ] Doctor reports unresolved discrepancies with repair commands.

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

`AOSV1-027`, `AOSV1-028`, `AOSV1-030`, `AOSV1-031`, `AOSV1-032`

## Traceability

- **F10:** Mission state transitions are not enforced through compare-and-swap or a legal transition reducer.
- **F11:** Admission, leases, engine capacity, polling, retry, cancellation, and terminal transitions have concurrency race exposure.
- **F12:** External effects and idempotency need a durable outbox and restart-safe workers rather than process-local coordination alone.
- **F27:** The workflow needs transactional transitions, durable ownership, leases, outbox effects, restart recovery, and race testing.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
