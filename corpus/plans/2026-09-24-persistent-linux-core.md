---
title: Persistent Linux core with independently recoverable local hosts
source: Brian's 2026-09-24 request, recorded host decisions, current code, and primary platform documentation
fetched: 2026-09-24
topics: hosting, linux, fly, postgres, backup, recovery, cutover
kind: research
corpus_status: historical
applies: planning
---

# Persistent Linux core with independently recoverable local hosts

> Historical record, 2026-11-04. The core moved to Fly in October 2026. The live runbook is `docs/OPERATIONS.md`, "Linux core on Fly". Check current code before acting on any stage here.

## 1. Decision and observable outcome

Move the primary Agent OS service from jammy to a persistent Linux host. Preserve the recorded choice of one Fly Machine with one durable volume in LAX. Keep owned Macs as execution hosts and independently usable recovery hosts.

The core move is complete only when either local host can restore Agent OS and all protected data after loss of the Linux Machine **and its volume**, without reading the lost host or using a Fly snapshot. Restoring the database alone does not meet this requirement.

This document governs the private core-host migration. The accompanying [backup and local recovery plan](2026-09-24-agent-os-backup-and-local-recovery.md) defines the data contract and restore runbook. Existing commercial expansion and Fly execution-worker plans remain separate.

**Planning targets:** at most five minutes of acknowledged changes exposed to loss, and a usable restored service within 60 minutes of declaring recovery. These are proposed, unproved targets, not measured guarantees. The five-minute recovery window is a stated working assumption; Brian has not yet selected it over the zero-acknowledged-loss option. All data categories are covered in either mode. Section 2 of the recovery plan defines the stricter zero-loss alternative.

Saving these plans changes no hosting, credentials, backup scheduler, or active service. The requested plan update supersedes the old snapshots-only recovery design; implementation and the production cutover still use the established authority and release path.

## 2. What the review found

Baseline inspected: `3876cf98506cec2284cf4d7d585d543b65f01be3` in the managed checkout. The running service identified that commit at 2026-09-24 17:22 UTC, with ready status, six healthy engine observations, and dispatch enabled. This is a current service observation, not evidence that Linux hosting is implemented.

| Existing plan or code | Finding | Updated treatment |
| --- | --- | --- |
| [September platform plan, section 5c](2026-09-16-platform-hardening.md) | The one-Machine/one-volume decision and fenced handover remain useful. The claim that provider snapshots replace the local mirror does not satisfy local disaster recovery. | Retain topology; require complete independent backups and local restore qualification before cutover. |
| [August Fly migration](../research/2026-08-20-fly-execution-migration-plan.md) | It describes SQLite-to-PostgreSQL migration, separate control services, cloud-only rollback, and retirement of local execution/SSH. | PostgreSQL is already authoritative. Treat the current task as a host relocation and preserve local recovery and Mac execution. |
| [Cloud authority proposal](future-ideas/02-cloud-authority-and-cutover.md) | It repeats the older backend migration and cloud-only recovery assumptions. | Update it to point to this host move and local recovery contract. |
| [Commercial roadmap](../research/2026-08-12-commercial-release-roadmap.md) | It includes tenancy, billing, credential brokers, and commercial gates beyond this private move. | Preserve those later requirements without making them prerequisites for this migration. |
| Native PostgreSQL backup/restore | Captures database, roles, blobs, host files, and repository bundles. It explicitly marks roles and host files as uncoordinated with the database, and off-host verification false. | Reuse its validation and native history verification; add coordinated checkpoints, off-host transport, and actual local activation. |
| Host inventory | A fixed allowlist omits newer configuration names and records some dependencies as unresolved. | Build a reconciled inventory; reject incomplete recovery sets rather than silently excluding new durable data. |
| Automatic backups | Scheduler defaults off. Inspected launch-agent definitions had no backup interval override; the standard backup root contained the retained pre-PostgreSQL archive. Other configured storage was not exhaustively inventoried. | Do not assume current protection. Design bounded incremental protection instead of restarting the old disk-heavy schedule. |
| Linux portability | Oracle transports invoke local CLIs; verification and deployment contain Mac-specific paths and launchd behavior. | Route every model/verification role explicitly and introduce a portable service lifecycle. Moving the web server alone is insufficient. |
| Native endpoint | iOS stores a configurable base URL and currently defaults to jammy's tailnet address. | Configure primary and recovery endpoints before cutover; do not assume a tailnet hostname automatically moves with the service. |

Provider documentation says Fly volumes are independent, are not automatically replicated, and provider snapshots should not be the primary backup. A persistent volume survives ordinary replacement differently from a complete volume/provider loss. [Fly volume guidance](https://fly.io/docs/volumes/overview/)

## 3. Target topology and responsibility

| Location | Responsibility |
| --- | --- |
| Linux primary in LAX | PostgreSQL 18, authoritative API, graph/workflow writes, scheduler/reconciler, trusted deployment coordinator, artifact store, and backup exporter |
| jammy | Owned execution roles, Mac-specific checks, independent recovery copy, and a tested standby core runtime |
| jamburgr | Owned execution roles, preferred continuously available recovery receiver, independent recovery copy, and a tested standby core runtime |
| Independent object storage outside the Fly account | Encrypted PostgreSQL recovery chain, artifact/checkpoint copies, recovery catalog, and independent authority witness |
| Owner-controlled offline escrow | Recovery keys, administrative bootstrap material, and instructions needed when hosted systems are unavailable |

Use a separate backup storage account and credentials. The concrete proposed default is an AWS S3 backup bucket outside Fly, with versioning and protected completed recovery points. Provisioning is a later implementation action. Tigris may remain useful as an artifact service, but an artifact bucket in the same provider/account is not the only disaster-recovery copy.

One Machine and volume means one primary failure domain. Independent recovery copies provide disaster recovery; this plan makes no automatic high-availability claim.

### Core and execution separation

Run trusted control services together under one process supervisor in the core Machine. Keep database files, bodies, retained artifacts, and required configuration on the mounted durable volume. Container root contains replaceable application code and temporary runtime files only.

Do not execute untrusted repository commands alongside the authoritative database and service credentials. Route coding, planning, review, verification, browser/device observations, and engine canaries through appropriate registered workers. Preserve subscription CLI authentication on the owned hosts. Moving the core does not authorize copying model logins to Fly or switching to paid APIs.

Add a role-placement matrix to readiness and configuration. A healthy control API with no eligible worker is distinguishable from a broken core. Preserve dispatch refusal for unavailable required roles; do not fake a healthy local engine on Linux. Preserve current Brain policy, holding automation only during rehearsal/cutover rather than reviving old blanket enable/disable instructions.

### Portable lifecycle and deployment

- Package the core and restore environment as digest-pinned Linux images with PostgreSQL 18 compatibility, schema identity, and required extensions/locales recorded.
- Use a supervised startup order: mount and validate storage, obtain writer authority, start PostgreSQL, validate schema/artifacts, start read service, then authorized background work.
- Separate the deployment coordinator from test execution. Keep the existing release gate; run Mac-pinned lanes on owned hosts and Linux-clean lanes on their existing qualified infrastructure.
- Make the supervisor/image start the exact approved release. The mutable managed checkout must not drift from the code used by the running image or recorded deployment identity.
- Keep untrusted execution disabled on the core itself, including fallback paths after remote transport failure.
- A missing volume, unknown schema, failed recovery check, or missing writer authority refuses write activation. It must not initialize an empty replacement database that appears healthy.

### Repository, artifact, and path portability

Use stable project/repository identities with host-local root mappings. Preserve historical canonical graph bytes and approval digests; do not rewrite old `/Users/owner/...` strings in the graph. Record an audited relocation map and validate which pending work can resume under it. Changed authority requires a successor or fresh approval.

Keep authoritative candidate bundles and accepted worker output available to the Linux core and recovery receivers. A reference to a file on an execution host is not a recovered artifact. Include local-only branches, staged/unstaged work, required ignored assets, imported archives, Library content, and external configured source snapshots in the recovery inventory.

Model-client sessions stay on their original owned hosts where required. A core restore can recover their registration and task records; it cannot promise to resurrect a provider-owned process or expired login. Missing provider access produces a clear reauthentication requirement without loss of stored work.

## 4. Single-writer authority and client routing

### Fencing is mandatory in both directions

A larger epoch inside the restored database alone cannot stop a disconnected original primary. Establish an independent authority record outside the Fly failure domain, identifying the active host, generation, and lease expiry.

The proposed witness uses a separate, narrowly permissioned S3 object with conditional updates. Compare-and-swap supplies coordination, not fencing by itself; every core producer, worker callback, and external-effect dispatcher must enforce the recorded generation and expiry. [S3 conditional-write semantics](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html)

Start with 120-second leases, renewal every 30 seconds, and a conservative clock-skew/expiry margin. Qualify transaction and in-flight-effect behavior before relying on lease expiry as a fence. The process must stop new mutations when its lease cannot be renewed. Prevent an old generation from reading a newer lease and silently resuming as its owner.

Takeover uses positive evidence that the old Machine/writers are stopped, or a fully qualified expiry fence followed by an owner-controlled conditional generation change. If neither can be established, local restoration and read-only service may proceed; writable activation waits. No finite writable RTO is promised during simultaneous loss of the primary and the independent fencing authority.

Preserve native `fence_project` behavior for stale jobs, launch reservations, process identities, capacity claims, and effects. An external action might have succeeded after the restored checkpoint. Reconcile it; do not rerun all queued/claimed effects merely because the restored database lacks a success receipt.

### Endpoints and notifications

Create a dedicated hosted service endpoint while retaining each Mac's distinct identity. Configure and cache owner-approved recovery URLs on phone/iPad and operator tooling before migration. Existing native base-URL configuration provides an initial manual switch; any automatic routing must validate current authority, not merely choose the first reachable server.

Use proper TLS and tailnet identity verification. Do not restore one Tailscale node key onto two running machines. Preserve APNs registrations and protected server key material; do not resend old notifications automatically during recovery. The recovery runbook must be stored locally, not reachable only through the failed service.

## 5. Ordered implementation and cutover

| Stage | Work | Required exit evidence |
| --- | --- | --- |
| 1. Reconcile and inventory | Record current database, artifacts, role placement, configuration, endpoints, credential references, and backup coverage. | Every durable data category has a capture/restore owner and no unexplained exclusion. |
| 2. Build recovery first | Implement the coordinated recovery-set and local receivers described in the companion plan. | Both Macs verify and restore a complete set independently; missing members fail closed. |
| 3. Port the core lifecycle | Package the Linux services, durable paths, role routing, and deployment lifecycle. | Linux core performs authenticated reads and controlled disposable workflows without local Mac executables. |
| 4. Rehearse with copied data | Restore a fresh copy into a non-production Linux instance with dispatch/notifications/provider mutations disabled. | All projects, graph history, Library, candidate material, native projections, and permissions match the captured source. |
| 5. Prove authority transfer | Test writer lease, double-start refusal, stale callbacks, split network, and post-restore effect reconciliation. | At most one accepted writer and no duplicate external effect in the tested cases. |
| 6. Prove total-loss recovery | Remove access to the rehearsal core and its volume; restore on each Mac using independent copies. | Recoverable-point age and end-to-end restore time meet the proposed targets at actual retained-data size. |
| 7. Perform fenced handover | Agree the maintenance window; drain/fence all writers; make the final coordinated checkpoint; restore and activate Linux. | Freeze-boundary writes survive; the primary endpoint and all client roles point to one verified authority. |
| 8. Verify and retain fallback | Complete a small authorized Work-to-result task and a restore of a new post-cutover marker. | Product behavior works, current backups exist on local hosts, and the previous local service remains a dormant recovery option. |

The cutover fence covers API writes, Brain, planning jobs, workers, delivery, scheduled maintenance, deployment, webhook adoption, and notification/effect producers. A landing freeze alone does not fence all of these.

Before the first Linux write, rollback may restart the unchanged local authority after fencing Linux. After the first Linux write, failback must restore or transfer the latest qualified Linux state. Never reactivate the old local database or SQLite archive as though it contained subsequent changes.

Retire the old local primary's automatic writers after successful migration, but retain the tested core runtime, backups, credentials escrow, and recovery command. Local execution workers remain available. Do not delete SSH placement or local restore capability as part of this move.

## 6. Acceptance, monitoring, and scope boundaries

The release must pass:

- Database and artifact equivalence across all registered projects, including canonical history and operational recovery state.
- Linux-to-local restore on the actual local architecture, not just another matching cloud container.
- Offline local restore with Fly APIs, image registry, live database, and volume unreachable.
- Corrupt/missing blob, missing WAL segment, incomplete host inventory, missing key, wrong runtime/schema, insufficient disk, and stale checkpoint rejection.
- Double-primary refusal and stale worker/effect reconciliation.
- A failed live release with preservation of post-cutover writes during rollback/failback.
- Actual web, phone/iPad endpoint, push, planning, execution, review, and verification behavior under the new role placement.

Run independent backup-health checks from a local host. Report protected checkpoint age, receiver lag, WAL continuity, artifact completeness, disk headroom, key availability, and last restore drill. A healthy Linux process does not imply recoverable data.

This is a private host move with recovery. It does not authorize a new commercial tenancy/billing program, a synthetic enterprise-scale benchmark, a general Fly coding fleet, provider-login migration, or production fault injection. Test loss against disposable/rehearsal resources; production handover follows the existing release and owner-authority procedure.

## References

- [Native backup implementation](https://github.com/btmerr/agent-os-v1/blob/3876cf98506cec2284cf4d7d585d543b65f01be3/agentos/storage/native_backup.py), [native restore verifier](https://github.com/btmerr/agent-os-v1/blob/3876cf98506cec2284cf4d7d585d543b65f01be3/agentos/storage/native_restore.py), and [host inventory](https://github.com/btmerr/agent-os-v1/blob/3876cf98506cec2284cf4d7d585d543b65f01be3/agentos/storage/host_inventory.py).
- [Recovery fencing](https://github.com/btmerr/agent-os-v1/blob/3876cf98506cec2284cf4d7d585d543b65f01be3/agentos/storage/recovery.py), [Oracle transports](https://github.com/btmerr/agent-os-v1/blob/3876cf98506cec2284cf4d7d585d543b65f01be3/agentos/oracle/transport.py), and [native endpoint settings](https://github.com/btmerr/agent-os-v1/blob/3876cf98506cec2284cf4d7d585d543b65f01be3/apps/ios/AgentOS/Store/SettingsStore.swift).

## Owner decisions (2026-09-30)

Brian ruled, in reply to the three open questions:

1. **Host:** keep the recorded choice, one Fly Machine with one durable volume in LAX, joined to the tailnet. A plain VPS was offered and declined.
2. **Loss window:** start with a **30-minute** recovery point objective (asynchronous protection; a complete independently recoverable checkpoint no more than 30 minutes behind acknowledged changes while protection is healthy). The zero-loss synchronous option stays documented and unselected. Tighten the window later only with a measured drill.
3. **Independent backup storage:** **Backblaze B2** (Brian, 2026-09-30 evening, after alternatives to S3 were offered: B2, Cloudflare R2, Hetzner Storage Box, Google Cloud Storage). The bucket lives outside the Fly account, with bucket-scoped application keys in offline escrow and client-side encryption of every checkpoint before upload; the checkpoint uploader talks to B2 through its S3-compatible endpoint so the code stays provider-portable.

Stages 1–3 are queued as Agent OS Ideas under issue #1168; stages 4–8 wait on decision 3 and a cutover window.
