---
id: AOSV1-035
title: "Migrate mutable operational tables to rebuildable projections"
epic: E03
epic_name: "Transactional workflow correctness"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-027
  - AOSV1-033
review_findings:
  - F03
  - F10
  - F16
  - F27
---

# AOSV1-035 — Migrate mutable operational tables to rebuildable projections

## Implementation reconciliation — 2026-09-07

This archived proposal is not an implementation-status authority. Current code
already rebuilds `missions`, `mission_workflow`, and `workflow_effect_outbox`
from graph facts and checks projection drift. Jobs, conversation associations,
and process ownership do not have equivalent graph-only recovery guarantees.
Active leases and uncertain external effects must be reconciled, not replayed.
The remaining work and accepted PostgreSQL direction are recorded in
`docs/notes/2026-09-07-database-and-graph-migration.md`.

## Objective

Make authoritative workflow events durable while keeping fast query tables explicitly rebuildable and verifiably consistent.

## Why this exists

This task implements part of **Transactional workflow correctness**. It addresses review finding(s) `F03`, `F10`, `F16`, `F27` and is ordered in phase 1 with priority P0.

## Included scope

- Define projection schemas and rebuild order.
- Add projection versioning and integrity checks.
- Provide a migration from the current missions, conversations, processes, and job tables.
- Allow read-only startup diagnostics even when a projection is stale.

## Acceptance criteria

- [ ] Deleting and rebuilding projections reproduces the same mission views.
- [ ] Projection drift is detected by doctor.
- [ ] Migration preserves every current mission and receipt relationship.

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

`AOSV1-027`, `AOSV1-033`

## Traceability

- **F03:** The append-only typed artifact graph and causal provenance model are core strengths and the likely long-term substrate.
- **F10:** Mission state transitions are not enforced through compare-and-swap or a legal transition reducer.
- **F16:** MissionService has accumulated too many responsibilities and should be decomposed into explicit workflow and effect domains.
- **F27:** The workflow needs transactional transitions, durable ownership, leases, outbox effects, restart recovery, and race testing.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
