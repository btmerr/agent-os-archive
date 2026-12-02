# E03 — Transactional workflow correctness

Turn the mission lifecycle into a legal, transactional, restart-safe workflow with durable effects and explicit domain boundaries.

- Phase: **1**
- Default priority: **P0**
- Task count: **11**

## Exit criteria

- Every task in this epic is complete or explicitly superseded.
- The canonical test suite remains green.
- Relevant release gates have observed evidence.
- No task weakened the baseline invariants.

## Tasks

- [AOSV1-026](../tasks/E03-transactional-workflow-correctness/AOSV1-026-define-the-legal-mission-transition-table.md) — Define the legal mission transition table (P0)
- [AOSV1-027](../tasks/E03-transactional-workflow-correctness/AOSV1-027-implement-the-transactional-workflow-reducer.md) — Implement the transactional workflow reducer (P0)
- [AOSV1-028](../tasks/E03-transactional-workflow-correctness/AOSV1-028-add-mission-ownership-epochs-and-worker-leases.md) — Add mission ownership epochs and worker leases (P0)
- [AOSV1-029](../tasks/E03-transactional-workflow-correctness/AOSV1-029-make-admission-lease-acquisition-and-run-creation-atomic.md) — Make admission, lease acquisition, and run creation atomic (P0)
- [AOSV1-030](../tasks/E03-transactional-workflow-correctness/AOSV1-030-persist-durable-path-leases-and-engine-quotas.md) — Persist durable path leases and engine quotas (P0)
- [AOSV1-031](../tasks/E03-transactional-workflow-correctness/AOSV1-031-implement-a-durable-transactional-outbox.md) — Implement a durable transactional outbox (P0)
- [AOSV1-032](../tasks/E03-transactional-workflow-correctness/AOSV1-032-build-restart-safe-effect-workers-and-persistent-idempotency.md) — Build restart-safe effect workers and persistent idempotency (P0)
- [AOSV1-033](../tasks/E03-transactional-workflow-correctness/AOSV1-033-rebuild-startup-reconciliation-and-pipeline-recovery.md) — Rebuild startup reconciliation and pipeline recovery (P0)
- [AOSV1-034](../tasks/E03-transactional-workflow-correctness/AOSV1-034-add-concurrency-race-and-crash-fuzz-testing.md) — Add concurrency, race, and crash-fuzz testing (P0)
- [AOSV1-035](../tasks/E03-transactional-workflow-correctness/AOSV1-035-migrate-mutable-operational-tables-to-rebuildable-projections.md) — Migrate mutable operational tables to rebuildable projections (P0)
- [AOSV1-036](../tasks/E03-transactional-workflow-correctness/AOSV1-036-decompose-missionservice-into-explicit-domains.md) — Decompose MissionService into explicit domains (P0)
