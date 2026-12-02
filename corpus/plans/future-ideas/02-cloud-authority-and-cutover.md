---
title: Cloud authority and production cutover
source: repo synthesis
fetched: 2026-09-24
topics: fly, postgres, tigris, disaster recovery, cutover
kind: research
corpus_status: current
---

# Cloud authority and production cutover

Status: **updated host-migration proposal; queue status must be read from the graph**

## Outcome

Move the already-authoritative PostgreSQL service and required durable files
to the persistent Linux core. Preserve canonical history, effect
reconciliation, and the ability to restore the complete service and data on
jammy or jamburgr after loss of the Linux Machine and volume.

The current implementation plans are:

- [Persistent Linux core](../2026-09-24-persistent-linux-core.md): topology,
  role placement, Linux lifecycle, client routing, and fenced cutover.
- [Backup and local recovery](../2026-09-24-agent-os-backup-and-local-recovery.md):
  complete data inventory, coordinated checkpoints, independent copies,
  compatible local runtime, key escrow, restoration, and failback.

The older SQLite import and cloud-only rollback proposal is superseded.
Commercial onboarding and a broad Fly execution fleet remain separate work.

## Boundaries

- One accepted writer; local backup copies and standby runtimes are inactive
  until an explicit, fenced recovery activation.
- Do not claim automatic regional failover or a proven RPO/RTO before drills.
- Provider volume snapshots supplement independent backups; they do not
  replace local recoverable copies.
- Preserve SQLite as a read-only historical archive. A current failback
  restores PostgreSQL and all companion data from a qualified recovery point.
- Preserve local execution and restore tooling. Disable obsolete local
  primary auto-start jobs only after the hosted handover succeeds.

## Adjacent queued work

Historical Idea references in the August plan are not current queue status.
Reuse current execution contracts, native PostgreSQL recovery verification,
owned-worker routing, and the release gate. Reconcile existing graph work
before creating a bounded implementation item.

Historical source: `corpus/research/2026-08-20-fly-execution-migration-plan.md`.
Current authority for the private move is the two dated plans linked above.
