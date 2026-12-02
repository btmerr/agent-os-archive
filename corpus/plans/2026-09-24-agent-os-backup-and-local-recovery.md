---
title: Complete Agent OS backups and local recovery after Linux primary loss
source: Brian's 2026-09-24 recovery requirement, current native recovery code, and primary backup documentation
fetched: 2026-09-24
topics: backup, recovery, postgres, WAL, local hosts, encryption, fencing
kind: research
corpus_status: historical
applies: planning
---

# Complete Agent OS backup and local recovery

> Historical record, 2026-11-04. Recovery checkpoints, off-host copies and local recovery sets shipped after this plan. The live runbooks are in `docs/OPERATIONS.md`. Check current code before acting on any stage here.

## 1. Required outcome

After loss of the Linux core and its persistent volume, Brian can restore the complete protected Agent OS state on jammy or jamburgr. A local restore must not need files, keys, manifests, container images, or administrative endpoints that exist only on the lost Linux host or in its Fly account.

This is the recovery contract for the [persistent Linux core plan](2026-09-24-persistent-linux-core.md). “All data” means every authoritative or retained durable data category through a declared, complete recovery point. It includes active candidate work at its captured checkpoint. It does not mean a volatile provider process or never-saved application edit can be recreated.

The current PostgreSQL backup format is a foundation, not the finished solution. It captures useful data and performs substantial history checks, but its manifest explicitly reports uncoordinated role/host snapshots. Its verifier restores into a disposable cluster and then removes it; an actual restore-and-activate command is still required.

## 2. Recovery objectives and operating assumptions

| Objective | Proposed default |
| --- | --- |
| Recovery point objective (RPO) | Complete independently recoverable checkpoint no more than five minutes behind acknowledged changes while protection is healthy |
| Recovery time objective (RTO) | Usable local service within 60 minutes of declaring recovery, using preprovisioned local runtime and available keys |
| Coverage | All registered projects, authoritative records, retained artifacts, configuration, candidate work, and required secrets |
| Ordinary compute loss | Replace/restart the container against the existing verified volume |
| Catastrophic storage loss | Restore from independent off-host copies, never relying on the lost volume |
| Local copies | One complete current copy on jamburgr and another independent copy on jammy; each reports its actual recovery watermark |
| Independent remote copy | Encrypted backup storage outside the Fly account, with separate administrative credentials |
| Promotion | Owner-controlled, single writer, after restoration checks and external fencing |

These are engineering targets to prove at the actual data size. The five-minute choice is an explicit assumption pending Brian's answer; “all data” is not presented as a zero-loss guarantee under asynchronous backup.

**Zero acknowledged-loss alternative:** require database commit acknowledgement to wait for durable synchronous PostgreSQL replication to an independent recovery host, and require referenced artifacts/configuration to reach that same protection boundary before their authoritative commit/acknowledgement. Synchronous WAL alone does not protect files outside PostgreSQL. The receiving database must use a compatible Linux/CPU/PostgreSQL runtime. If no qualified receiver is reachable, stop acknowledging new protected writes; do not silently switch to asynchronous mode. Reads may remain available. This option adds local-host uptime and latency requirements and must be explicitly selected and drilled.

Ordinary asynchronous mode keeps the core independent of sleeping laptops, but protection becomes degraded when required copies lag. An independent remote copy may remain current while both Macs are asleep; offline recovery then uses the age of the last local copy, not the remote watermark. Prefer jamburgr as an always-available receiver on external power, with jammy catching up on wake. Do not claim a five-minute offline-local RPO when neither local receiver was available.

## 3. Complete data inventory

| Category | Must be captured | Restoration rule |
| --- | --- | --- |
| PostgreSQL authority | All application schemas, every project's graph and journal, Work/Build/Library records, queue, decisions, approvals, receipts, jobs, attempt history, outbox, API replay state, principals, memberships, and recovery generations | Restore database and verify graph/journal/domain consistency for every workspace/project |
| Database administration | Roles, grants/password hashes where applicable, extensions, major/minor version, locale/collation, encoding, configuration, access rules, and required tablespaces | Restore into an isolated compatible runtime; remap private DSN paths without connecting to the old authority |
| Immutable bodies | Every referenced body, prompt, source attachment, accepted material, evidence blob, source/candidate bundle, and retained archive | Digest-verify every referenced object; a missing object prevents complete activation |
| Git and active work | Managed repositories and refs, local-only commits, private Program snapshots, staged and unstaged changes, required untracked/ignored files, submodules, and LFS objects | Restore self-contained bundles and working-state manifests; never depend on a vanished external `.git` directory or GitHub ref |
| Run and planning material | Retained run directories, supervisor outcomes, bounded streams, planning/Oracle logs, verification artifacts, screenshots, and reports | Preserve original identities and bytes; old process/session IDs are history, not commands to resume |
| Application configuration | Effective policy, repository/host registries, epoch/configuration, publication targets, Library sources and collections, deployment identity, and integration settings | Capture effective values plus origin; remap host-local paths through an audited recovery configuration |
| Credentials and service identity | Runtime/admin database access, owner recovery access, APNs server keys, GitHub App material, authorized deployment/backup credentials, certificates, and relevant connector/bootstrap references | Encrypt and escrow separately; rotate compromised or ephemeral credentials; do not clone live Tailscale identities onto multiple hosts |
| External local dependencies | Required files under explicitly authorized Library roots, linked attachments, archived import data, and registered repository data outside the state root | Resolve an explicit inventory; archive required bytes rather than only symlink text or source paths |
| Recovery software | Application source/release, OCI image export, PostgreSQL/backup binaries and extensions, dependency locks, restore utilities, VM configuration, and runbook | Keep local verified copies that work without the image registry or Fly network |
| Reconstructible data | Package caches, disposable temp files, reproducible build products | May be excluded only with a recorded regeneration recipe; retained unique artifacts are never classified as cache for convenience |

Extend the current fixed host inventory. At minimum, reconcile actual configuration such as `publication-targets.json`, `library-sources.json`, deployment state, both `archive` and configured `archives` roots, provider keys stored outside the state root, and registered repository dependencies. Use allowlisted source roots and explicit classifications, not a blind copy of Brian's home directory.

Exported canonical history remains byte-identical. Restore aliases and new host paths belong in runtime configuration, not rewritten historical Mission payloads. Retention of old recovery points does not authorize deletion of application data still referenced by the current graph.

## 4. Backup mechanism and consistent recovery points

### Database protection

Use pgBackRest for PostgreSQL physical base backups and continuous write-ahead-log (WAL) archiving to the independent repository. Start with a weekly full and daily differential backup, encrypted in transit and at rest. Configure PostgreSQL `archive_timeout` initially at 60 seconds and monitor actual archive lag; that setting is not itself proof of the five-minute target.

Retain the complete base/differential/WAL chain for every promised recovery point. A logical `pg_dump` cannot be combined with WAL replay as a physical base backup. Keep a separate regular logical export for portable recovery and schema/data verification. [PostgreSQL recovery requirements](https://www.postgresql.org/docs/18/continuous-archiving.html), [pgBackRest guide](https://pgbackrest.org/user-guide.html)

Do not set PostgreSQL durability options off in production. Monitor archive failures and WAL disk growth. Do not delete unarchived WAL to relieve disk pressure; pause admission or expand the approved storage before exhausting the database volume.

### Files, artifacts, and keys

Use restic for encrypted, incremental capture of stable host/configuration/repository checkpoint exports. Never use a restic filesystem copy of a running PostgreSQL data directory as the database backup. Immutable blobs can be copied as surplus after a database checkpoint, provided every required reference is present and retention cannot delete them mid-capture.

Give the running core upload/read capability only where required. Separate backup-expiration authority from the core's routine credentials. Protect finalized checkpoint manifests and required backup objects through independent retention/versioning. Account for backup-tool lock and metadata writes explicitly; do not claim that a simplistic bucket-wide append-only rule works unchanged with every backup tool.

### Coordinated recovery checkpoint

Introduce `agentos.recovery-set.v3`. A set names database system/timeline identity and target WAL position, graph/journal heads, backup chain IDs, all artifact/file manifest digests, configuration and secret-escrow versions, code/image/schema identity, repository snapshots, and receiver acknowledgements.

Publish a complete point through this sequence:

1. Pre-copy immutable blobs and already-finalized artifacts incrementally.
2. Enter a bounded recovery-checkpoint barrier. Drain application transactions; fence new authoritative mutations and external-effect dispatch. Coordinate roles/config changes and checkpoint managed worker outputs. This is not a shutdown of unrelated user apps.
3. Capture stable mutable configuration, repository/worktree state, and retained stream prefixes. Preserve staged/deleted files, executable modes, link intent, and dependency resolution. A changing or unreachable required source produces incomplete coverage.
4. Record the database restore point and corresponding application journal heads while the mutation barrier is held. Confirm the necessary WAL exists and will be retained. Hash/seal the file snapshot so copying can continue after the barrier is released.
5. Upload all named dependencies and wait for durable verification at the independent store and local receivers. A file containing a hash is not a copy of the hashed file.
6. Publish the immutable complete manifest last. Only then advance that receiver's recovery watermark. Retain incomplete attempts for diagnosis without advertising them as usable recovery points.

Build checkpoint exports from incremental dirty-state records and immutable artifacts rather than taking a full logical dump or rereading all repositories every minute. Aim for a checkpoint attempt every minute; measure barrier duration and total completion lag on real data. If active workers cannot safely checkpoint within the target, expose that as an implementation gap. Do not mark an older worktree copy current to make the metric green.

Database WAL newer than the last complete file/configuration checkpoint may be useful during recovery, but it is not an automatically usable whole-system recovery point. Default restoration selects the newest **complete** checkpoint. Advancing beyond it requires proof that every additional durable reference and configuration dependency is available.

## 5. Independent copies, retention, and monitoring

Local receivers pull completed recovery inventories and retain full payloads on owner-controlled encrypted disks. Each verifies checksums, base/WAL continuity, suite/code versions, and key availability before marking a checkpoint locally recoverable. Use completion manifests and immutable object identities; do not copy a live repository while a remote prune can remove its dependencies.

Keep the two local repositories independent. Remote deletion must not propagate through an `rsync --delete` mirror and erase the last local good copy. Hydrate all required cloud placeholders; an iCloud filename that needs a network download is not an offline recovery copy.

Proposed retention:

- Fourteen days of qualified point-in-time database recovery and compatible artifact checkpoints.
- Seven daily, four weekly, and six monthly complete recovery sets; retain the needed database bases, WAL, blobs, and file packs for each selected set.
- At least two locally verified complete generations on each host, including one independently restored generation.
- Keep the existing pre-PostgreSQL archive as historical evidence, never as a current failback database.

Use the backup tools' dependency-aware expiration. The retention controller joins database and file requirements before pruning; a separately pruned file snapshot can invalidate an otherwise valid WAL recovery point. Pruning old snapshots and reclaiming storage are distinct operations. [Restic retention guidance](https://restic.readthedocs.io/en/stable/060_forget.html)

Measure actual compressed database size, retained artifacts, WAL rate, and staging requirements before selecting disks and volume size. Reserve space for two restore generations plus current backup staging and operating headroom. The existing inventory's 100 GiB bound and fixed copy timeout must report capacity/coverage failure honestly; neither is a reason to omit data. Do not restart the old unbounded/disk-heavy backup behavior.

Monitor from a local host independently of the primary:

- Last complete checkpoint age at the offsite store and each local receiver.
- Actual WAL archival/receipt lag and missing segments.
- Missing blobs, uncoordinated roles/config, unresolved repositories, and failed checksums.
- Free space, retention backlog, receiver reachability, and offline-key availability.
- Last successful full restore on each host, elapsed time, and protected watermark.

Warn before five-minute protection is breached; report degraded protection at breach. Page through existing attention routing, with a locally visible fallback when the primary cannot deliver push. Restoration failure is actionable even if backups continue to upload. Never report a green backup merely because the cron job exited or a provider snapshot exists.

## 6. Local recovery runtime and key escrow

Physical PostgreSQL restore needs compatible major version and hardware architecture. The inspected Mac is arm64. Do not plan to apply an x86 Linux physical backup directly to native arm64 macOS PostgreSQL. [PostgreSQL compatibility requirements](https://www.postgresql.org/docs/18/warm-standby.html)

Default emergency path: keep a prebuilt Linux VM/container environment on each Mac matching the primary image's CPU architecture, PostgreSQL build, extensions, and relevant filesystem layout. If the primary is x86_64, qualify x86_64 emulation on the actual Macs and include its restore time in the RTO. Keep the image and VM assets locally; registry access is not a prerequisite during disaster recovery.

Also retain a portable logical backup with roles and the corresponding file checkpoint. Logical dumps support movement across machine architectures, but restoring an older logical export has its own recorded recovery watermark. It cannot inherit the latest WAL recovery point by assertion. [PostgreSQL logical export](https://www.postgresql.org/docs/18/app-pgdump.html)

If the matching-runtime path cannot meet the target at actual data size, the host/runtime choice must change or a qualified logical recovery pipeline must close the gap before cutover. Do not quietly relax the recovery target after migration.

Each local host needs the code/image, restore utilities, restore storage, repository manifest, and public verification material. Store decryption secrets in the owner's password manager plus an offline recovery escrow independent of Fly. Protect provider and database secrets in a separately encrypted recovery package. Never make the only decryption key part of the data encrypted with that key.

Do not publish actual secrets in the repo, runbook, command arguments, receipts, or diagnostic output. Record how to obtain them, who may unlock them, and a tested fingerprint/version check. Provider credentials may need revocation/re-enrollment after compromise; preserve data while treating credentials according to the incident.

## 7. Recovery runbook: lost primary and volume

The following are proposed product operations, not commands claimed to exist today. Extend the native recovery code with separate inspect, restore, verify, fence, activate, and failback actions. Keep the existing `restore --verify` as a non-activating drill.

1. **Declare recovery.** Select jammy or jamburgr. Disable local ordinary auto-start paths so they cannot point at the old database accidentally. Record the incident and intended target.
2. **Establish the fence.** Verify the old primary is stopped, or use the qualified independent lease-expiry procedure. Acquire a new owner-controlled generation. If the old writer cannot be fenced, continue only with isolated restoration/read-only inspection.
3. **Select a complete point.** Validate one local manifest and every required base, WAL segment, artifact, configuration version, and key. Show the exact recovery timestamp and possible exposed interval. Fall back to an older complete set only with that loss disclosed.
4. **Restore into a new directory.** Start the matching local Linux runtime without dispatch, notifications, deploy jobs, or provider writes. For a physical restore, recover the cluster to the manifest target and verify its restored roles; do not replay a second role-creation script into that cluster. For a logical restore, restore roles first and then the database dump. Restore matching configuration, blob bodies, repositories, working state, retained streams, and service material. Do not overwrite an existing local authority or contact the lost primary's DSN.
5. **Verify completeness.** Run native graph/journal/domain checks across every workspace; resolve every artifact reference; compare checkpoint counts/digests; restore repository objects and staged/working state; test project permissions and effective policy. Missing non-cache data prevents a complete verdict.
6. **Rebind and fence runtime state.** Apply audited host-path mappings. Preserve historical bytes. Advance recovery authority and invalidate stale process/worker/attempt credentials. Reconcile queued, claimed, in-flight, and uncertain external effects before allowing any replay.
7. **Open read service.** Verify Work, Builds, Library, evidence, configuration, and operator access through the local endpoint. Confirm that independent local backups—not the lost host—supply all required bytes.
8. **Activate one writer.** After owner confirmation of the fence and recovery point, enable writes under the new authority. Re-enroll/rebind workers as needed and resume only reconciled work. Keep unknown provider outcomes blocked for observation.
9. **Switch clients.** Select the preconfigured local service URL on native clients and operator tooling. Verify TLS, authentication, a new saved Work item, and one new notification without replaying old notifications.
10. **Re-establish protection.** Back up the recovered authority to the other local host and independent store immediately. Record the measured RPO/RTO and any unavailable execution credential before resuming normal load.

If the original Linux instance returns, it starts fenced/read-only and cannot regain writer authority automatically. Rebuild it from the current recovered state before failback. Failback repeats the checkpoint and single-writer handover; it never copies the old primary over newer local work.

## 8. Proof and release gates

Before primary relocation, perform a full restore on each Mac using a copy of actual retained data, including all configured projects. Block Fly APIs, the source DSN, source volume, and image registry during the offline phase. Record that the restore command never opened the live database.

Required cases include:

- Ordinary container replacement with the original volume intact.
- Complete Machine and volume loss, with successful local-only restore.
- One unavailable local host; recovery using the other.
- Corrupt latest set; selection of a verified older point with its real loss interval shown.
- Missing WAL/blob/key, unreadable source, disk exhaustion, unsupported architecture/schema, and a required ignored file absent from capture.
- A write at the checkpoint boundary and another after hosted cutover, each surviving its applicable recovery path.
- An old primary returning after local promotion; no second accepted writer.
- GitHub mutation accepted but receipt lost, and a notification sent after the restored snapshot; no blind duplicate replay.
- Reconstructed private Git branches plus staged, unstaged, untracked, LFS/submodule, and link-dependent data.
- A post-restore new transaction, authenticated client operation, permitted worker task, and fresh backup under the new authority.

Schedule daily lightweight completeness checks, weekly isolated database-plus-artifact restores, and a monthly full service-recovery drill alternating local hosts. Requalify after PostgreSQL upgrades, storage-layout/schema changes, encryption-key rotation, backup-tool changes, or large data growth. These schedules are proposed implementation behavior; this planning task creates no automation.

## 9. Implementation order

1. Reconcile complete data and credential inventories; establish storage sizing and recovery keys.
2. Extend the native recovery manifest and coordinated checkpoint exporter.
3. Configure continuous database protection, encrypted file snapshots, independent storage, and bounded retention.
4. Implement both local receivers and offline runtime packages.
5. Add standalone restore/verify/activation commands and independent writer fencing.
6. Run actual-data loss drills on both Macs and record the measured targets.
7. Permit the Linux core cutover only after those gates pass.

Saving this plan does not enable the old automatic backup scheduler or alter its historical owner decision. The new request establishes the requirement for a complete backup/recovery design. The eventual implementation should provide bounded incremental protection and explicit monitoring, not reproduce the previous storage-growth problem.

## Source pointers

- [Native recovery-set creation](https://github.com/btmerr/agent-os-v1/blob/3876cf98506cec2284cf4d7d585d543b65f01be3/agentos/storage/native_backup.py), [restore verification](https://github.com/btmerr/agent-os-v1/blob/3876cf98506cec2284cf4d7d585d543b65f01be3/agentos/storage/native_restore.py), and [backup diagnostics](https://github.com/btmerr/agent-os-v1/blob/3876cf98506cec2284cf4d7d585d543b65f01be3/agentos/storage/backup_diagnostics.py).
- [Host capture](https://github.com/btmerr/agent-os-v1/blob/3876cf98506cec2284cf4d7d585d543b65f01be3/agentos/storage/host_inventory.py), [repository reconstruction](https://github.com/btmerr/agent-os-v1/blob/3876cf98506cec2284cf4d7d585d543b65f01be3/agentos/storage/repository_recovery.py), and [recovery fencing](https://github.com/btmerr/agent-os-v1/blob/3876cf98506cec2284cf4d7d585d543b65f01be3/agentos/storage/recovery.py).
