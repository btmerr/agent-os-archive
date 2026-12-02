# Shared-team database and graph migration

Accepted by Brian on 2026-09-07. Implementation branch:
`codex/database-projections`. Starting main: `e0d667c9`.

## Outcome and decisions

### Current scope — Brian's correction, 2026-09-10

Brian canceled the synthetic enterprise-scale benchmark program. It is removed
from completion criteria and must not be run, rescheduled, or treated as deferred
required work. Verify this private development migration against Brian's actual
data, required application flows, authorization, migration correctness, and
local backup/restore. Historical benchmark measurements below record past work;
they do not create further load-testing obligations.

Brian explicitly authorized the PostgreSQL cutover and parallel agents on
2026-09-10. The remaining delivery scope is existing-client routing, integrated
application verification, and the running app plus worker on PostgreSQL for his
three repositories. Cutover does not require another approval. Off-host/PITR
qualification is outside this development cutover. Preserve the closed SQLite
capture and use the verified local PostgreSQL recovery path.

The actual three-project import now includes every source table, including the
115 historical PR observations and empty policy staging domain. Existing bearer
credentials and the iPad push device were explicitly activated in the prepared
database with their original secrets and permissions. This is preparation;
deployment and the final live observations determine cutover completion.

### Maintenance progress — 2026-09-10

Brian authorized stopping the unused development service. Serve, its worker,
continuous deployment, watchdog, corpus refresh, and factory report are stopped.
The closed three-database capture also contains 13,320 host files and 44 prompt
indexes. Its disposable import and cold restore preserved 65,902 nodes, 52,744
edges, and 1,002 Mission workflows in 198 seconds. Native startup, Work/Brain
reads, prompt collections, cache rebuilding, and private recovery sets landed
as `2d196829e496`. No database authority switch has occurred.

Native Brain delegation now uses scoped predicates for grants, lifecycle,
derived-work budgets, and ratification. Completed planning jobs resolve their
exact stored result, including later Missions in the same Conversation family.
Grant creation and action ratification deduplicate inside the write transaction.
Graph neighbors read edges, nodes, and cache boundaries in one statement, so
public navigation works inside atomic actions without changing isolation rules.

`tools/postgres_delegation_proof.py` runs 32 existing authorization/audit cases
against disposable PostgreSQL plus concurrent grant creation, rollback, settled
job binding, project isolation, and principal revocation. The native Jobs/HTTP/
Brain/Work proof and cache cold-restore proof pass. This completes these paths;
remaining Brain actions, provider reconciliation, complete
service adoption, recovery verification, and approved cutover remain open.

Delegation landed as `6bc0b915f926`. Native Goal acceptance jobs now retain the
Goal actor and exact merge binding, deduplicate under the workspace writer lock,
and run through leased native workers. Withdrawn Goals cannot execute; expired
attempts remain uncertain and require reconciliation. Eleven disposable proof
cases include an actual contained verification command against the recorded Git
commit, plus concurrent submissions, scope denial, cleanup, and restart. Native
Mission navigation validates its references in one SQL statement so acceptance
can safely read it inside a write transaction. No model or live workload ran.

Acceptance jobs landed as `381a08be0970`. Native backup format v2 now includes
PostgreSQL roles, password hashes, and grants. `restore --verify` reads private
configuration without connecting to the operating database, copies the newest
complete local or mirrored set, restores roles and data into a private socket-only
cluster, checks every workspace's history/artifacts, and exercises the restored
runtime role and configured project scope. It never activates restored workers.
Old sets without roles and corrupted or mismatched sets refuse. Local and mirror
retention use the same rule. Role and host-file capture are not claimed to share
the database snapshot; off-host/PITR qualification and complete host recovery
inventory remain open. The backup proof includes an unreachable live DSN,
password-hash preservation, private role restoration, and failed-drill freshness.

PostgreSQL 18 becomes the operating database for a shared organization with
many projects and agents. Local development uses disposable PostgreSQL.
SQLite remains an import/archive/cache format, not a permanent second backend.
Keep immutable provenance, transactional workflow authority, and disposable
read models distinct. First payoff: live cross-project portfolio intelligence.
No Fly execution migration, model trials, paid hosting, or production cutover
without the separate approval already specified in the accepted plan.

## Implementation sequence

### Current reconciliation — 2026-09-10, after cutover

The running application and worker use PostgreSQL at
`30431f442fa051ad82ae5c457316addb31099cc1` for all three repositories.
The earlier maintenance and tranche entries below describe their historical
checkpoints; statements there that SQLite is still authoritative are obsolete.

The approved development cutover is complete. Private evidence under the state
root's `postgres/` directory includes `live-verification.json`,
`cutover-restore-report.json`, and `final-stability-verification.json`.
These record existing-client authentication, three-project application reads,
native recovery, and stable worker observations. One initial Work request
returned HTTP 500; its immediate retry and subsequent full live verification
passed. Its cause was not established.

The final reporting implementation is deployed and both scheduled jobs are
active. The full release gate passed all nine Fly shards and ten Mac groups,
with no fallback. Browser and bearer portfolio reads and Work routes passed
against the deployed commit: three projects, 1,002 current Missions and zero
missing Mission nodes. The watchdog's native graph, readiness, authenticated
page and worker observations are healthy. A 332-second live observation covered
the five-minute cleanup cadence with the same healthy worker, no new traceback
and no recurring page-size error. The forced Driver-tick regression also passes.
`postgres/report-release-completion.json` records final acceptance.

Reporting landed as `1d873a7be0c2`. During its release gate, Claude reported a
live `storage.invalid_page_size` traceback from the five-minute supersession
cleanup sweep. Native startup verification had ended before that timer fired.
The repair landed as `f844261abad7`: the sweep pages one scoped Mission snapshot
and checks an exact supersession receipt predicate. Its disposable proof now
forces a due full Driver tick, verifies one-time Decision withdrawal, preserves
Mission state, rejects read-only mutation and avoids repeated provider calls
when a close receipt exists. This repair is included in the deployed commit.
`30431f442fa0` also makes watchdog page probes use the configured host identity;
the readiness probe remains unauthenticated.

| Retained requirement | Implementation and observable evidence |
| --- | --- |
| B: bounded current reports, evidence, missingness and portfolio coverage | Browser and bearer portfolio routes select authenticated native project/workspace scope. The response carries source/applied journal positions, project coverage, bounded attention details, linked receipts and unknown cost. `postgres_http_context_proof.py` exercises both routes, reader isolation and foreign-project denial. Actual-data reporting observes 1,002 Missions across three projects, with zero missing Mission nodes. |
| C: stable identities, ordered journal and rebuildable generations | `storage/identity.py`, `journal.py` and `projections.py` implement catalog lifecycle, commit order, checkpointed shadow rebuild and validated activation. `postgres_core_proof.py` covers concurrent ordering, rollback, stale generations and online rebuild. Current portfolio reads use authoritative Mission rows directly and therefore do not depend on an asynchronous projector. |
| D: domain stores, roles, schema upgrades and isolation | Native service/API adoption and schema 28 are running. Domain import, security/device, effect/worker and HTTP proofs retain rejection and recovery checks. The runtime role cannot own the schema or bypass RLS. Existing-client and three-project live verification is recorded in `live-verification.json`. |
| E: actual-data rehearsal, fencing, cutover and recovery | Closed capture retained; actual import and cold restore verified; PostgreSQL is the sole live authority. `cutover-restore-report.json` and `final-stability-verification.json` record the development cutover evidence. |
| F: incremental analytical materialization and reproducible evidence reports | Versioned, scoped Parquet deltas and isolated DuckDB reports remain implemented in `storage/exports.py` and `analytics.py`. Graphmart now retains verified unchanged archive epochs and refreshes changed graph components, including late evidence and state changes, into an atomically published private mart. It still scans the current source to identify changes; this is not a journal-only or constant-time refresh claim. `postgres_maintenance_proof.py` compares incremental and full materializations and verifies failed-refresh preservation. Actual-data mart covers 113,903 nodes, 169,184 edges and 1,364 Missions including the historical archive. |

The watchdog and factory-report implementations now use PostgreSQL, including
existing opt-in live probes. Cleanup obtains fresh complete-workspace protection
and refuses when coverage or graph observation is unavailable. Disposable proofs
exercise denied scope, missing database, private temporary files and cleanup
refusal without calling providers. The watchdog runs every 120 seconds and the
factory report every 86,400 seconds. The scheduled factory run exited 0 and
published JSON, Markdown and HTML from PostgreSQL for all three projects,
including retained archive history. Private records are
`postgres/maintenance-live-verification.json` and
`postgres/factory-live-verification.json` under the state root.

One release attempt failed when the Mac exhausted disk space. It is not counted
as a pass. Incomplete capture attempts and unused temporary compiler-tool caches
were removed; final source captures, live data and backups were preserved. The
subsequent complete gate passed. Its Fly machines were removed; the twelve
pre-existing stopped machines were left untouched.

Enterprise-scale benchmarks are canceled. Off-host/PITR qualification remains
outside the approved development cutover. Private evidence summaries are not
public-sharing or compliance certification features. Knowledge-time reporting,
failure/module hotspot products and dependency-graph product views were listed
as subsequent capabilities; they are not migration completion requirements.

- [x] A: classify every operational table; reconcile AOSV1-035 with existing
  implementation; capture reproducible query and storage baselines.
- [x] B: bounded current-state reads and a read-only portfolio report with
  source evidence, freshness, missingness, and cross-project coverage.
- [x] C: stable workspace/project/person/principal/host IDs, explicit legacy
  mappings, missing lifecycle facts, commit-ordered journal, versioned
  projection generations and online rebuild/catch-up.
- [x] D: PostgreSQL domain stores, schema migrations, scoped roles, local
  development setup, focused concurrency and isolation qualification.
- [x] E: rehearsal, approved maintenance window, old-writer fencing, final
  import/comparison, single-authority cutover and live proof.
- [x] F: incremental Graphmart, versioned analytical exports, reproducible
  reports, evidence exports and local artifact restore drill. Off-host/PITR
  qualification was removed from this development cutover's required scope.

All retained stages are complete under the approved development scope. There
is no remaining implementation or cutover step in this migration. The
continuation remains paused. Historical partial deliveries remain below;
their earlier open-work lists do not override this final reconciliation.

## Storage review and preservation contract

The existing workflow reducer already commits current state/version, causal
events, and effect intents together. `service._PROJECTION_TABLES` covers only
missions, mission_workflow, and workflow_effect_outbox. Rebuild verifies both
node and asserted-edge history. Keep that authority and CAS behavior.

| Existing tables / records | Recovery classification |
| --- | --- |
| nodes; asserted edges | Immutable authority. Preserve canonical bytes, IDs, insertion order, hashes, and relationships. |
| derived edges | Disposable cache; never grant authority. |
| missions; mission_workflow | Existing rebuildable current-state projections. |
| workflow_effect_outbox | Rebuildable intent/receipt history, but live claims and uncertain external outcomes require fencing and reconciliation. |
| conversations | Durable navigation association; prove revision/root and Mission mapping before declaring rebuildable. |
| planning_jobs; planning_job_attempts; planning_job_retries | Durable command/job ledger; lifecycle evidence is incomplete for graph-only recovery. |
| mission_queue | Durable queue-entry history until equivalent lifecycle facts exist; do not reset waiting intervals on import. |
| mission_launch_reservations; mission_launch_claims | Coordination authority; fence old holders and reconcile, never replay execution. |
| admission_evidence_state; admission_claim_evidence | Preserve admission binding and evidence; prove reconstruction before discarding. |
| processes; wedged_idle_samples | Historical process observations, not proof of a live PID after restore. |
| github_deferrals | Durable retry/delegation state with claims; preserve intent and reconcile ownership. |
| github_pr_observations; github_quota_observation; remote_pool_health | Cached external observations; expire/reobserve, retain timestamps and parked-state meaning. |
| github_repository_links | Durable project/provider binding; migrate explicitly. |
| github_webhook_deliveries | Deduplication ledger; preserve to avoid duplicate handling. |
| service_counters; queue_groom_state | Operational bookkeeping; preserve until each consumer's reconstruction rule is proved. |
| policy_change_staging | Pending authority changes; preserve exact policy bindings. |
| agent_principals; agent_api_idempotency; agent_api_scoped_idempotency | Protected identity in operational.db and request authority in agent-api-idempotency.sqlite3; not graph projections. Unscoped legacy requests remain retained ambiguity tombstones, not replayable responses. |
| notification_action_capabilities; connector_devices; connector_pairing_challenges | Security-sensitive grants/device state; preserve expiry, consumption, and revocation semantics. |
| push_devices; push_send_state | Device registration and delivery deduplication; protect tokens and reconcile pending delivery. |
| meta | Per-store schema/epoch authority; not interchangeable across databases. |
| sqlite_sequence | SQLite implementation detail; not application authority. |
| corpus/failure indexes; compact graph projections; Graphmart | Derived stores; retain source manifests and metric/extractor versions. |
| artifacts (flight-recorder index) | Preserve the artifact index, metadata, and compressed bytes together. Graph-only reconstruction has not been proved. |
| flight recorder artifacts; run directories; repository registry; secret files | Outside the graph DB; inventory and back up by their own recovery rules. |

Unknown tables found during rehearsal block a claim of complete migration;
they do not block or alter the running service. Never export credential values
in an inventory or analytical dataset.

Retention default: preserve authority and durable ledgers under existing epoch
rules until an explicit retention decision replaces them. Rebuildable does not
authorize deletion. Expire/reconcile leases using their existing semantics;
do not reset retry or deduplication history. Disposable rehearsal databases are
stopped and removed after their proof; no daemon is installed by the runner.

## Target implementation contracts

Use Psycopg 3 with a bounded connection pool and narrow domain stores. Replace
the 32 modules' raw operational-connection assumptions incrementally; no SQL
string-rewriting compatibility shim. Typed fields serve common filters;
JSONB holds flexible metadata. Canonical payload bytes remain separate because
JSONB normalization cannot preserve integrity-chain input.

Add workspace, project, person, principal, and host IDs. Checkout paths are
bindings, not project identity. Legacy adoption maps into an explicit default
workspace without changing historical payloads. Never infer a person from an
email local part. Scope idempotency by workspace/principal/operation. Record
accepted commands, results, and effect intents in one transaction where
possible; external-response loss stays honestly ambiguous.

Use project membership checks and PostgreSQL RLS with a non-owner runtime
role. Bind request identity per transaction; pooled sessions must not leak it.
Agents receive bounded named query tools, not production SQL credentials.

Commit-ordered journal entries cover nodes, asserted edges, and semantic
operational changes. Allocate workspace positions under a transactional head
lock until commit; timestamps, ULIDs, and ordinary sequences are not commit
ordering. Anchor new streams to preserved legacy history.

Projectors atomically update rows and checkpoints. Record version, generation,
applied/source positions, freshness, and error. Rebuild a shadow generation,
catch up, compare, then atomically switch. Keep authorization and admission
current in the command transaction. Projection replay never executes effects.

New large bodies become content-addressed artifacts: stage upload, then commit
the reference; delay unreferenced-staging cleanup. Old payloads stay intact.
Restore checks referenced bytes, not just rows. Fence workers and reconcile
external effects after database/PITR recovery.

## Product/read contracts

Reuse Graphmart metric definitions. Current portfolio reads use relational
views. Expensive historical analysis uses an isolated DuckDB worker over
versioned Parquet exports, not unrestricted reads/writes on production.
No Kafka, Neo4j, Materialize, or vector infrastructure without workload proof.

Reports show work, actual blockers, recorded delivery, known cost and coverage,
elapsed/waiting time, and evidence links. Missing cost is not zero. Decision
wait is not human effort. Activity volume is not delivery. Recommendations
remain advisory. Subsequent capabilities: knowledge-time historical reports,
failure/module hotspots, commit-specific derived dependency graphs, and scoped
evidence exports. Evidence export is not a compliance certification.

API additions: project/workspace filters, opaque continuation cursors, and
freshness metadata. Existing clients remain compatible; Swift and web use the
same server-owned status meaning. No interface redesign or push-policy change.
The first local operator report is not a multi-user authorization boundary.

## Cutover and proof

SQLite remains authority until a complete PostgreSQL path passes disposable
qualification. Shadow comparisons are read-only; no uncontrolled dual writes.
During an approved window, stop admissions, drain/reconcile work, fence old
writers, import and compare canonical history and operational state, then
switch once. After PostgreSQL accepts writes, never fall back to stale SQLite.

Test: canonical bytes/hashes and relationships; concurrent transitions and
claims; stale fencing; request-response loss; cross-project denial; pool
identity reset; crash around projector checkpoint; rebuild with new node/edge
commits; missing costs/evidence; report reproduction; missing artifact restore.

Use the closed actual-data snapshot and disposable functional/concurrency tests
to verify the development instance. Fix observed query failures and preserve
existing readiness and pool limits. Synthetic enterprise-scale qualification
was canceled by Brian and is not a migration gate.

Track normalized query latency, lock/pool waits, rows/bytes processed, journal
and projection lag, oldest effects, and disk/WAL growth without secrets.

## Research basis

- https://sqlite.org/whentouse.html
- https://learn.microsoft.com/en-us/azure/architecture/patterns/event-sourcing
- https://learn.microsoft.com/en-us/azure/architecture/patterns/cqrs
- https://www.postgresql.org/docs/18/datatype-json.html
- https://www.postgresql.org/docs/18/ddl-rowsecurity.html
- https://www.postgresql.org/docs/18/queries-with.html
- https://www.postgresql.org/docs/18/continuous-archiving.html
- https://duckdb.org/docs/current/connect/concurrency
- https://vldb.org/cidrdb/papers/2023/p66-wolde.pdf

## Delivered slices and measurements

### Parallel native adoption and recovery fencing — 2026-09-10

Brian authorized additional agents and Claude help. Separate worktrees completed
native doctor/usage, Brain authority/Event anchors, and pending-effect recovery
fencing while the integration task adopted GitHub webhooks. Claude's direct CLI
request failed before inference because its OAuth session had expired; the
existing handoff note retains the request. Agent OS remains stopped.

Native GitHub webhook ingress uses the existing HMAC boundary and explicit
catalog repository mapping. Concurrent deliveries deduplicate atomically with
their graph Event, private payload reference, and repository binding. Imported
links remain inert until a new scoped provider event supplies authority. Token
lookup checks project writer access, current binding and recovery epoch; a
suspension during token exchange prevents returning the token. Schema 28 and
its interrupted-upgrade rollback pass. Signed HTTP, forbidden scope, duplicate
delivery, token cache invalidation, and cold restore use disposable fixtures
without contacting GitHub.

PostgreSQL shallow/deep/CLI doctor now reports scoped database, push, process,
usage and backup facts without SQLite. Usage streams full totals and bounds
displayed details. Unadopted host/remote/quota diagnostics remain explicitly
unknown or deferred. Brain authority and trust reads work inside atomic writes;
Event result matching and anchor cycles are scoped. Exact grant predicates now
precede limits, fixing a reproduced existing failure under unrelated history.

Recovery fences pending as well as claimed effects: a backup captured before
dispatch must not replay work subsequently executed on the original database.
The disposable proof restores that sequence, preserves history, rejects stale
acknowledgments, and admits new work after fencing. Combined verification passed
97 focused tests and native Jobs/HTTP/Work/Brain/cold restore.

Read-only inspection of the frozen actual source found no queued/running planning
jobs, unfinished workflow effects, GitHub deferrals, or policy staging. One
Mission is DRAFT_READY. Real catalog mappings, complete host/repository recovery
inventory, remaining adoption and qualification, and separately approved
authority cutover remain unfinished.

### Offline development snapshot, startup and backup integration — 2026-09-10

Brian authorized completely stopping Agent OS for migration work. After the
existing gate owner released the landing lock, the service and worker were
stopped and the deployment, watchdog, corpus-refresh and factory-report schedules
were unloaded. SQLite has not been edited or replaced as authority.

The coordinated maintenance capture contains three closed databases, 13,320 host
files totaling 2,002,888,320 bytes, 44 prompt indexes with 45 rows, and five symlink
records archived without following their targets. Holding the three read snapshots
through capture kept source database metadata stable. Import and separate-cluster
cold restore passed on 65,902 nodes, 52,744 edges and 1,002 Mission workflows in
198.3 seconds. Identity/project mappings remain disposable fixture mappings.

One legacy Mission observation timestamp was later than its last workflow event:
legacy `_set_blocked` updates that timestamp without appending a transition.
Import now preserves the exact observed time in its archive and native baseline,
requiring it not to precede the causal transition. State, version, blocker,
navigation and effect facts still compare exactly. Workflow and combined-import
proofs cover malformed/earlier timestamp and changed-state refusal, exact archived
time, atomic rollback and cold restore.

The existing backup scheduler now selects a native private recovery set when
PostgreSQL is configured. An explicit private backup DSN and PostgreSQL binary
directory select the dump process; a different database refuses. Each set contains
one database snapshot, immutable blobs, Run/transcript files, private configuration
and configured host credentials. File hashes, interrupted publication, corrupted
members, safe symlink records, a separate-directory mirror and another-cluster
restore pass. This is not off-host/PITR qualification or a coordinated snapshot of
host files while the live application is writing them.

The real serve lifecycle now starts Brain status, Work HTTP, backup scheduling and
worker functions, then shuts down cleanly, in a disposable native fixture. Worker
functions run in a test thread; provider canaries and Brain provider threads are
stubbed. Startup recovery-card reads apply their kind predicate before the bound.
Native imported GitHub holds remain inert and report reconciliation required;
claim adoption/release is still unfinished. All live restart, final identity
mapping, remaining Brain/API adoption, qualification and cutover gates remain open.

### Consolidated development integration and real-data rehearsal — 2026-09-10

Local implementation is being consolidated in `/private/tmp/agentos-postgres-service`
after queued planning landed as `28466193a438`. It is not a completed cutover.
`AGENTOS_POSTGRES_CONFIG` selects a private configuration with explicit workspace,
principal, project, host, DSN-file and blob-directory bindings. Invalid native
configuration refuses startup. The optional `browser_login` explicitly links the
configured Tailscale subject to that service scope; neither loopback alone nor an
email guess grants native browser access. Reads and writes recheck membership.

The native Jobs rehearsal now exercises actual CLI composition, readiness under
pool contention, paginated job/recovery history and blob-backed stream events,
Work pagination, competing revisions, and the HTTP Handle action. It also reads
Brain goals, thread history, authorization state and trust, and constructs both
resident Brain roles with their provider threads disabled. A reader cannot submit
browser or bearer writes, and revocation blocks the next request. Nested native
graph writes share one transaction; rollback removes the complete action, and
scope changes or unavailable nested snapshots refuse. These remain scripted,
disposable checks with no model calls or live-service changes.

The first actual-data rehearsal imported 65,837 nodes, 52,682 edges, 1,002 Mission
workflow rows, 820 Conversation bindings, 315 queue rows, 731 jobs, 837 process
identities and 800 admission Mission bindings. Canonical graph and supported
ledger comparisons, plus a second-cluster cold restore, passed in 222.1 seconds.
It captured 715 current planning transcripts; 16 recorded paths were missing and
remain explicit missingness in the private archives.

A second rehearsal also captured the separate operational and request-replay
databases. Three principal records, one push device and one push-send record
survived import and cold restore; historical credentials remained inactive.
That run passed in 224.4 seconds. The sources were read-only snapshots taken at
different times, so this does not replace the final coordinated maintenance
snapshot. The single-project mapping was explicitly a disposable fixture mapping,
not a production identity/project mapping.

A third rehearsal included 44 separately captured prompt indexes containing 45
rows. Every original index, source-specific metadata row and compressed body
survived cold restore, including duplicate content with different metadata across
indexes. Scoped reads, interrupted import, concurrent exclusion and corrupted
blob refusal pass in `tools/postgres_artifact_sets_proof.py`; the original
single-index import proof still passes. Native Work pagination against the actual
data exposed a query timeout. Materializing each scoped join input once fixed it
without increasing the statement deadline. The complete rehearsal then passed
in 384.9 seconds, including the 1,002-Mission pagination boundary and two actual
Work pages. The fixture mapping and incomplete host-artifact coverage remain
explicit limitations.

Native co-occurrence rebuild now appends a project/method cache epoch and commits
the replacement atomically. Old edges stay stored; current derived reads exclude
the retired epoch. Failed rebuilds retain the prior complete cache. The focused
native proof covers a reader spanning replacement, writer denial, other-project
and other-method isolation, repeated rebuild, retained old edges, graph integrity
and cold restore. No schema permissions or immutable graph history were weakened.
Run `tools/postgres_cooccurrence_proof.py` with the disposable PostgreSQL binaries.

Reproduce with `tools/postgres_development_rehearsal.py`, supplying closed graph,
operational and replay snapshots and an explicit development artifact root. The
runner creates and removes its own PostgreSQL cluster. Its report still identifies
the unimported PR/quota/remote-pool observation tables and policy-staging table.
Full artifact inventory, service backup/startup integration, remaining operational
and Brain actions, reconciliation, agreed qualification and separately authorized
cutover remain unfinished. SQLite remains the running authority.

### Queued-Idea planning and backlog adoption — 2026-09-10

Queued planning now uses PostgreSQL transactions from submission through the
Idea claim and append-only failure recovery. Admission checks the current
revision, active jobs, current Conversations and unsettled outcomes before
accepting a job. The worker needs its current attempt lease; a PID cannot
authorize recovery. Two callers cannot both accept planning work for one Idea.
Planner execution, managed snapshots and completed-result adoption reuse the
existing implementation after the claim commits.

The agent and browser backlog planning routes use the native submission path.
Backlog reads use project-scoped SQL and a consistent snapshot, with explicit
overflow and incomplete-visibility refusal. Partial planning failures retain
their Conversation history through failed superseding records and return the
Idea to queued. An unknown job outcome still blocks a new job or retry until
reconciled. Lease loss cannot roll forward another worker's Idea claim.

The composed Jobs rehearsal now covers both real HTTP routes, competing
submissions, exact revision rejection, claim rollback, partial Conversation
failure, uncertain-outcome rejection, and cold restore. All planner responses
are scripted and local. `tools/postgres_queued_planning_proof.py` supplies these
checks to `tools/postgres_service_jobs_proof.py`. This advances service adoption;
it does not close the remaining API, reconciliation or qualification stages.

### Native planning Jobs and scoped HTTP submission — 2026-09-10

The existing Jobs interface now selects the PostgreSQL ledger and leased
planning worker when bound to a ProjectGraph. Supported commands are new ideas,
planning, queued-idea planning and replies. Jobs use explicit content-addressed
blobs, bounded current/attempt views and principal UUID provenance. Concurrent
launches claim one attempt. Retry checks the current Idea lifecycle under the
same writer lock; retired Ideas and unreconciled outcomes refuse. Dismissal
preserves history. Managed planning retains refresh evidence and derives the
snapshot-refresh request from the previous attempt without rewriting intent.

An explicitly composed native HTTP handler requires native credentials and
request replay. Each request rechecks catalog identity and membership, and
must match the service's bound principal/project. No ambient loopback identity
or SQLite job ledger is used. Existing HTTP submission/replay and job views
work with this binding. Repository discovery uses scoped SQL and bounded roots.
Restoring a queued job now holds it for reconciliation too: a job queued at
backup time may have executed after that snapshot. The API does not advertise
retry for an uncertain outcome.

The disposable proof runs actual HTTP submission twice with one idempotency
key, scripted local planning once per command, four concurrent launch attempts,
more than fifty historical attempts, retired and uncertain retry rejection,
membership removal and wrong-principal denial, and cold restore with queued
jobs fenced. No production connection or model/provider call is needed.
Reproduce with `tools/postgres_service_jobs_proof.py`.

This is partial service/API adoption. Multi-principal request dispatch, goal
acceptance jobs, live transcript presentation/pagination and native webhook
writes remain unfinished. Native webhook requests currently return explicit
unavailable status; imported provider ledgers are still retained evidence.
The whole-plan checkboxes remain open and production remains on SQLite.

### Native APNs registrations and delivery diagnostics — 2026-09-10

Push registration and the existing APNs sender now select PostgreSQL for a
`ProjectGraph`. Schema 27 keeps tokens and summaries private to their project
and principal. Tokens must match their public fingerprint. Registration,
rotation and exact-registration pruning commit with graph evidence and journal
commitments. Pruning clears the raw token and retains a tombstone. A stale APNs
410 cannot remove a replacement registration, even when a token is reused.

The sender captures the recovery epoch and checks each registration before
provider I/O. Restored registrations are not delivery targets until renewed by
an authenticated registration request. Old sender objects fail closed after
fencing. Native delivery summaries retain the existing counts and safe failure
reasons; health reads are scoped, and target enumeration refuses over 100 devices
instead of silently truncating. Existing notification dispatch/ambiguity ledgers
still govern whether a send may be invoked; a summary is not a retry grant.

Disposable proof uses the real APNs channel with a fake transport. It covers
four registration contenders, token rotation, stale 410 and stale sender checks,
rollback of evidence/rotation/pruning/summary writes, principal/project isolation,
token-fingerprint constraints, long accepted tokens, raw-material exclusion,
private-state drift, cold restore and explicit renewal. No APNs request or
production registration was made. Request-scoped API/health composition,
remaining placement/recovery, full-data rehearsal, and backup verification
remain unfinished. Imported security archives remain inactive.

### Native single-use notification actions — 2026-09-10

Notification capability minting and consumption now select native storage when
given a `ProjectGraph`. Schema 26 keeps nonce digests and reservation tokens
private to the issuing project owner. Graph receipts and journal snapshots
contain commitments, not usable capability material. The existing safe-choice
allowlist, expiry, disabled-policy refusal and public POST route remain in use.
An actor string cannot replace authenticated project-owner membership.

Issuance, reservation and settlement each commit with their evidence. The
existing service callback runs through a reservation-bound database wrapper
that checks the exact claim and recovery epoch on every transaction. Its
domain writes are not atomic with the final response: loss after an Answer
stays explicitly ambiguous and never repeats the callback. Concurrent pending
requests and restored claims cannot authorize a second invocation. Current
state compares against public commitment snapshots during cold recovery.

Disposable proof exercises the real native pipeline-recovery `defer` path,
four concurrent taps, committed-Answer response loss, owner/project denials,
unsafe choices, wrong choice, expiry, reserve/receipt rollback, raw-material
exclusion, cold restore of pending/reserved records and a fence before callback
execution. The POST handler preserves replay success and ambiguous HTTP 409.
Full request-scoped API composition, push devices/delivery, remaining recovery
paths and full-data/backup verification still remain. Production stays
on SQLite; imported notification grants are not activated.

### Native connector-device pairing — 2026-09-10

The existing `ConnectorDeviceRegistry` facade now selects PostgreSQL for a
`ProjectGraph`. Public registration, signed pairing, challenge consumption,
revocation and removal commit with their graph evidence and journal snapshots.
Project membership must be `owner`; caller-supplied actor/owner labels cannot
grant authority. Readers and writers cannot activate or change device records.
Schema 25 enforces project scope, owner writes, evidence references and one
pending challenge per device. Removal retains a tombstone and immutable history.

New challenges bind workspace, project, registration evidence and recovery
epoch. The established project recovery fence invalidates old registry objects,
pending challenges and prior pairings. Fresh explicit signing and owner approval
are required after that fence. Revoked devices stay unavailable. Protected
imported device archives remain inactive; this does not enroll production devices.

Disposable PostgreSQL proof covers real Ed25519 signatures, four concurrent
approvals with one winner, owner/scope denials, supersession, invalid signatures,
expiry, rejection, revocation, removal/re-registration, rollback after graph
Answer and challenge consumption, current-state drift, cold dump/restore and
fresh pairing after fencing. Schema upgrades through 25 include failed-upgrade
rollback and non-superuser administration. The facade proof forbids SQLite
fallback. Production still uses SQLite; full API adoption, notification actions,
push delivery, reconciliation and full migration qualification remain unfinished.

### Native bearer authentication and administration — 2026-09-10

Schema 24 adds private current credential authority and immutable private
versions. Only schema administration can enroll an explicitly pre-enrolled
`legacy-agent-api` subject, rotate or revoke its credential, or mark its owner
device. Enrollment grants no project membership. Raw tokens are returned once;
stored hashes never enter journal bodies, general artifacts or exports. Journal
attestations contain only version digests, and cold recovery compares every
private version with the current credential projection and catalog binding.

Runtime roles have two narrow authentication reads and no direct access to
credential tables. Resolution binds the configured workspace and exact token,
checks catalog revocation, credential revocation, expiry, scope and recovery
fencing, and returns public principal metadata. Malformed authority rows are
rejected by schema constraints. Public roles cannot execute the resolver.

The HTTP handler accepts an explicit principal store alongside native request
replay. An injected empty store never enrolls a token from an environment
variable or local file. Authentication runs before response replay, so an old
token cannot replay after rotation or revocation. The existing default handler
and production startup still select SQLite. Request-bound native domain service
construction and complete shared-team HTTP authorization remain unfinished;
this embedding seam does not enable a native server backend.

An administrative restore fence invalidates all credentials in its workspace.
Changing the owner marker does not clear that fence. Explicit rotation to a
different token is required; revoked identities remain revoked. This is a
required restore operation, not automatic detection of a database rollback.
Archived legacy credential rows remain untouched and inactive.

`tools/postgres_bearer_proof.py` passes scoped resolution, enrollment races,
negative permission and malformed-row cases, rollback, drift/missing-history
refusal, and cold restore. Four actual HTTP-handler tests combine native
authentication and native replay with mocked domain mutations. The schema
proof upgrades from version 1 through 24, rolls back a failed version-24
installation, and issues/revokes a fixture credential under a non-superuser
administration role without RLS bypass. All 62 focused principal, storage and
structure tests pass. Fixtures are disposable; no production credential,
membership, provider, device registration or service restart was changed.

### Native recovery before Run registration — 2026-09-10

A local dispatch failure before entering the executor now records its absent
execution outcome, retires the reserved Run identity as `aborted`, releases
capacity and moves the Mission to RECOVERY_REQUIRED in one transaction. The
dispatch token must still be live at settlement. Schema 23 adds the retained
reservation status without changing runtime privileges or deleting history.
An aborted identity cannot later resolve to a Run; restore still fences it.

Retry requires the exact original approval, current workflow and recovery
epoch, a registered checkout on the same host, the recorded pre-executor
failure, and settled reservation/retry history. A blocker string alone cannot
authorize execution. A surviving or detached Run, an uncertain executor
outcome, a lost lease, a legacy hold or restored authority prevents retry.
The retry claim and APPROVED transition commit together. A second confirmed
pre-executor failure settles that retry with its recorded outcome; interrupted
callbacks remain unknown. Each attempt gets a fresh reserved Run identity,
and allocated worktrees from failed attempts are retained.

`tools/postgres_dispatch_retry_proof.py` exercises actual allocation and prompt
failures followed by a local fixture supervisor, concurrent retries, atomic
rollback, expiry at settlement, changed evidence and approval, owner unpark,
restart-correlated retry, unrelated history beyond the query limit, uncertain
executor calls, detached Runs and cold restore. The schema upgrade proof and
existing failed-Run recovery proof pass. These are disposable local fixtures;
no model provider or production database is used.

Historical no-Run failures without trusted absent-execution evidence remain
held for reconciliation. This does not infer safety from an old failure label
or migrate production to PostgreSQL. Remaining runtime/API adoption, production
mappings, full-data rehearsal, off-host/PITR recovery and the
separately approved cutover are still open.

### Full native service qualification — 2026-09-10

The complete `tools/postgres_service_proof.py` passed on landed commit
`78b9ea1352d064aab8308168dc11a918869ea069`. This covers planning, approvals,
scoped pages, queues, dispatch, local fixture supervisors, startup reconnect,
cancellation, verification, all five changed-candidate recovery variants,
scripted review, local delivery, artifact capture and cold logical restore.
No SQLite database was created and no model provider or production database
was used. The tracked package/tools fingerprint remained
`90f649272f46d4fbaae66d17c5eb2bd93b616e82d8ca826b64f215a3f8a8d6c6`
throughout the run. The earlier automatic-restart receipt refusal did not
reproduce with fixed source; the receipt validator was unchanged.

This qualifies the service paths covered by that fixture. Remaining runtime
adoption, production mappings, full-data rehearsal, off-host/PITR
recovery and the separately approved cutover are still open. Production uses
SQLite.

### Native owner unpark choices — 2026-09-10

Parked native retries now offer one scoped Decision before process or worktree
inspection. It binds the Mission digest, Run, workflow version, park reason,
recovery epoch and first requested action. Positive answers commit together
with the retry receipt and APPROVED or VERIFYING transition. Approval, host,
candidate and unknown-outcome checks run before consuming that authority; a
failed claim leaves the park and unanswered card intact. No intermediate
operation clears the park. Interrupted execution keeps its unknown receipt.

Keep-parked is graph-only, including its response projection, and closes the
card without changing the blocker. A later retry opens a new choice. Old
epochs and changed park bindings cannot authorize retry; stale pending cards
are retired atomically when a fresh offer is recorded. Existing shared card
copy and first-action behavior are preserved.

`tools/postgres_unpark_proof.py` passes scoped offers amid unrelated history,
concurrent offers/answers, transactional rollback, keep-parked without process
reads, wrong-host/unknown-outcome/stale/epoch refusals, and actual candidate
verification, scripted review and local delivery after owner unpark. Its
PostgreSQL and repository fixtures are disposable; no model provider or
production database is used. All 99 focused recovery/storage/structure checks
pass. The deployment-gate recovery test fixture now supplies the graph field
required by native routing; its finality assertion is unchanged.

No-Run dispatch recovery, remaining API/runtime adoption, clean full-service
verification, real-data rehearsal, off-host/PITR recovery and the
separately approved cutover remain open. Production still uses SQLite.

### Native failed-candidate pipeline reentry — 2026-09-10

Explicit and restart-correlated native retries can resume an eligible surviving
candidate from FAILED or RECOVERY_REQUIRED. The recovery claim and VERIFYING
transition commit together before stage execution. The candidate is checked
before claiming and again before the existing verification/review pipeline.
An interrupted callback retains its unknown claim. A later direct retry in an
active pipeline uses the existing atomic owner-choice path, so racing into
VERIFYING cannot bypass that claim. Owner deferral fences a claimed callback
before its next graph operation.

The shared failed-Run binding now compares the current blocker as well as state,
Run and workflow revision. An automatic collection's stale row cannot override
a park that committed before its first local observation. Recomposition retries
retain their existing candidate checks under the service epoch and refuse an
unsettled earlier recovery claim.

`tools/postgres_failed_pipeline_proof.py` passed with a fixed source fingerprint
before/after: `5def49566c6ba5e2cae37a6e78a9d29b2e523d286d1c45a539f43158a2e5a080`.
It exercises atomic rollback, concurrent callers, direct active-pipeline retry,
unknown attempts, changed candidates, owner deferral and epoch fencing. It also
runs a real changed candidate through verification and scripted review after a
recorded failure, reaching local delivery with captured review artifacts. The
explicit retry and automatic failed-Run proofs pass; 74 focused regression
checks pass. No model provider or production database was used.

The broader service proof now includes the failed-candidate scenario. One broad
run rejected a verification receipt while this worktree's package was being
edited; its diagnostic rerun was stopped rather than accepted as final proof.
Receipts bind the entire Agent OS package through `_definition_identity`.
Neither run is counted as a clean full-service proof. The fixed-source focused
proof above passed without modifying receipt validation; older unexplained
receipt refusals have not been independently diagnosed.

No-Run dispatch recovery, parked unpark Decisions and remaining API/runtime and
migration qualification work remain open. Production still uses SQLite.

### Native automatic failed-Run collection — 2026-09-10

`recover_restart_failures` now uses a scoped, bounded PostgreSQL mission query
and the same atomic retry authority as an explicit retry. Automatic admission
requires the current workflow's recorded transition time to fall in the worker
restart window. Updating an advisory blocker cannot make an old failure recent.
The failure transition, Run, workflow revision and finite worker start time bind
the budget-free retry receipt; correlation is rechecked in its transaction.

Automatic retries require `retry_run` eligibility. The explicit owner's
fresh-lineage exception for an exhausted candidate does not authorize an
automatic replacement Run. Invalid approvals and unresolved outcomes become
reconciliation findings without hiding other candidates. Old or unrelated
failures are not retried. Missing Runs remain explicit holds pending their
native recovery path; eligible candidate pipelines are covered above.

The disposable `tools/postgres_failed_recovery_proof.py` passes advisory-age,
collection overflow, reader/canary/epoch, rollback, concurrent-call, owner-only
fresh-lineage and repeated-restart unknown-outcome checks. The explicit retry
proof still passes, including its real local fixture supervisor. The 64 scoped
storage, architecture and recovery-policy regression checks passed. No model
provider, production database or cutover was used.

### Native explicit failed-Run retry — 2026-09-10

The public PostgreSQL `retry_run` path validates the original approval, current
workflow revision, Run relationship, bound checkout, host and recovery epoch
before reading local process evidence. It requires a recorded terminal outcome
with `provider_group_dead: true` and completed request cleanup. Missing Runs,
unresolved launch ownership and unknown earlier recovery outcomes remain held.
The existing recovery eligibility policy still applies. Changed project journal
evidence during eligibility observation refuses the attempt before mutation.

The retry receipt, prior-Run event and APPROVED transition commit together.
Normal native admission then queues or launches a fresh Run and worktree. The
prior worktree is retained, including unfinished files; retry does not delete it.
The bound service retains its original epoch through dispatch and result
recording. An interruption leaves an unknown attempt rather than permission to
retry the old Run again.

`tools/postgres_run_retry_proof.py` passed on disposable PostgreSQL 18. It covers
reader/host/canary refusals, missing process completion, invalid approval and
allocation, changed workflow/evidence, atomic rollback, concurrent callers,
unknown outcomes, cold restore and callback fencing. A real local shell fixture
launched a new supervisor and worktree while preserving the old files. No model
provider was invoked. The 49 storage/architecture checks, three legacy recovery
checks and isolated legacy retry test passed. The initial combined legacy run
was interrupted while waiting; its diagnostic rerun passed in 113 seconds.

No-Run dispatch recovery and parked recovery unpark Decisions still need native
adoption. This does not complete startup or
the overall migration. Production remains SQLite; no cutover was performed.

### Native owner-directed pipeline recovery — 2026-09-10

Startup and the public orphaned-pipeline observer now record a scoped recovery
Decision when an automatic resume is unavailable. The card, its Run event and
the paused workflow text commit together. Selection filters by pipeline episode
before applying its bound; unrelated historical Decisions cannot hide the card.
The copy and three choices remain shared with the existing SQLite path.

Owner answers bind the exact Decision, Mission/Run, workflow version, episode and
recovery epoch. Answer, event, blocker and any abandonment transition commit in
one transaction. Defer remains effective across later startup passes. An owner
defer arriving after an automatic claim fences the worker's next graph operation
before it can resume the pipeline. Abandon records FAILED without reading process
files, signaling a PID or deleting a worktree.

Resume requires the current local attachment and unchanged candidate, then
atomically records one execution claim with the Answer. A new Answer cannot
override an earlier unknown outcome. Execution retains the original service
epoch and rechecks the claimed workflow/candidate before verification. Restored
cards require a fresh epoch-bound offer; renewed graph-only disposition cannot
revive restored process authority.

Retiring an advanced pipeline card also uses one scoped transaction. The query
selects pending pipeline cards before its bound, rechecks the current workflow
and epoch, and records at most one withdrawal alongside competing owner answers.
The disposable proof covers unchanged-card preservation, rollback, reader denial
and concurrent retirement/owner-answer races.

The disposable owner-choice proof covers concurrent offers and answers,
transaction rollback, reader/canary denial, unrelated history, missing targets,
deferral before and after claiming, unknown outcomes, cold restore and a fence
during the callback. The service proof resumes an interrupted changed candidate
through actual verification and scripted review, retaining captured artifacts.
The focused regression/structure checks pass. One initial broad service run
refused a verification receipt; the isolated owner case and the subsequent full
run passed without weakening receipt validation. The transient cause is not yet
established. No provider or production database was used.

Failed-run restart recovery, remaining service/API adoption, remote/cohort
recovery and migration qualification remain unfinished. Production uses SQLite.

### Native restart-correlated pipeline recovery — 2026-09-10

Startup can resume an interrupted VERIFYING or REVIEWING pipeline when the
existing restart-window rules match and its local supervisor, completed outcome,
candidate manifest and verification evidence still match. The native claim binds
the current Mission/Run, workflow version, host and recovery epoch. Claim and Run
link commit together. Concurrent startup passes cannot issue the same retry.

The retry checks the claimed workflow and candidate again before entering the
existing verification/review path. Every bound graph operation remains fenced
to the original service epoch. A known result receives an append-only outcome
receipt; an interrupted attempt without that receipt prevents a later startup
from replaying it. Imported claims without native outcomes also remain held.
The bound service preserves its configured review scorer and artifact store,
and closes its artifact and notification workers before returning.

`tools/postgres_pipeline_restart_proof.py` covers concurrent public startup,
claim rollback, reader/host/workflow denial, changed candidates before and after
claiming, changed workflows after claiming, interrupted callbacks, cold restore,
and a recovery fence during retry. The native service proof interrupts a real
changed-candidate pipeline after it records its manifest, then resumes actual
verification and scripted review through local delivery, retaining captured
artifacts. No model provider or production database is used.

Owner-decision fallback for an unrecoverable pipeline, failed-run restart
recovery, remote/cohort recovery, remaining service/API adoption and migration
qualification remain unfinished. Production still uses SQLite.

### Native local startup reconciliation — 2026-09-10

The public startup reconciliation path now reads bounded PostgreSQL workflow
rows after its canary barrier and current-epoch write check. It drains durable
effects and reconciles launch ownership before reconnecting local Runs. Each
connection requires the current host and process epoch, exact Mission/Run edge,
canonical run directory, supervisor PID and recorded process identity. Missing,
malformed, changed or restored identities remain unresolved. Other-host records
are refused before reading their process files.

Polling uses collaborators bound to the original service epoch throughout the
operation. A recovery fence raised during polling prevents subsequent graph
writes. Reconnection records a workflow-version-bound observation before polling;
the bound service retains its configured artifact store and notification channels.
Verification/review restart, failed-run recovery, remote placement and candidate
cohorts remain unfinished and cannot silently enter the legacy startup path.

The disposable native service proof reconnects a real local fixture supervisor
and completes its verified no-change result as ALREADY_SATISFIED. The launch
recovery proof covers canary/read-only/other-host denial, missing and malformed
identity, changed live identity, a fence during polling, and restored-process
refusal. Both proofs pass, along with 74 focused regression and structure checks
and git diff --check. No providers or production database were used.

This completes ordinary local startup reconnection, not full service/API adoption
or migration qualification. Production remains SQLite; no cutover was performed.

### Native local launch adoption — 2026-09-10

Startup launch recovery can now adopt a native supervisor that was launched
before its dispatcher stopped. Selection requires the same project, principal,
host and current epoch, a recorded consumed dispatch right, and expired or
interrupted ownership. A live dispatcher is not displaced. Never-dispatched
claims, cancelled workflows, other hosts/principals and restored reservations
cannot authorize attachment lookup or adoption.

The existing executor matches exact durable supervisor attachments using its
process identity checks. Missing or multiple matches stay unresolved. Adoption
then rechecks reservation, claim and workflow versions and validates the exact
Mission, Run, engine, PID and local run directory. Run creation/linkage, process
registration, APPROVED-to-RUNNING transition when needed, reservation resolution,
an adoption receipt and occupancy transfer commit together. Concurrent adopters
have one winner. This starts no new process, sends no signal and cannot reactivate
pre-fence process history.

`tools/postgres_launch_recovery_proof.py` uses fake attachments and disposable
PostgreSQL. It checks approved/already-running cases, rollback, duplicate races,
old dispatcher writes, missing/ambiguous/mismatched attachments, canary and reader
denial, other-principal/host isolation, live versus expired ownership, unconsumed
dispatch and changed workflow rejection, and cold restore with explicit fencing.
The existing process-registry and capacity proofs pass, as do 55 focused
launch/storage/structure checks. No real PID is probed or started by these proofs.

The outer startup reconciliation loop, other native pipeline/placement recovery,
remaining service/API adoption and migration qualification are still unfinished.
Production remains SQLite; this is not a cutover or a deployment claim.

### Native watchdog collection — 2026-09-09

The public watchdog now reads active Missions and overdue owner reminders from
scoped PostgreSQL stores. It uses the existing warning renderer and atomic
notification claims. Read-only principals and stale service epochs refuse
before health refresh or warning work. Each active collection is capped at
1000 records with explicit overflow refusal. Closed/superseded Decisions,
retired ceiling cards, records without valid answer options, terminal Mission
approvals and recorded merged-run blockers are excluded before the reminder cap.

Reminder selection uses recorded facts and does not call GitHub or withdraw
cards; external observation and settlement remain in the delivery sweep. This
is not large-data latency qualification. Startup launch reconciliation and
remaining server/API adoption are still incomplete.

`tools/postgres_watchdog_proof.py` checks the public tick for all five overdue
Mission states plus Decisions, concurrent warning deduplication, older pending
work behind 1001 closed cards, both active-collection overflow paths, reader and
epoch denial, and cold restore without duplicate sends. Mock digest outcomes
prove every member is sent once across count-based and timed flushes. The 206
focused regression/structure checks pass. No provider or production database
is used, and production remains SQLite.

### Durable native planning-schema recovery — 2026-09-09

The native service now admits due schema-recovery probes through the existing
job store. Canonical schema evidence, the service recovery epoch, the prior
probe and the 24-hour cooldown are checked in the same transaction that accepts
and claims the job. Concurrent services admit one attempt. The existing planning
worker renews its lease and binds planner graph writes to the current claim.
Changed eligibility or source evidence suppresses a queued callback before its
provider call. A completed schema rejection records a known negative result;
transport uncertainty, a failed thread start or a restored running attempt does
not authorize automatic replay. Uncertain jobs require explicit reconciliation.

`tools/postgres_planning_probe_proof.py` uses only a fake planner and disposable
PostgreSQL. It checks atomic rollback, concurrent public scheduling, permission
and project denial, restart cooldown, successful and rejected schema results,
uncertain outcomes, thread-start failure, changed eligibility, recovery fencing,
existing worker renewal and transcript snapshots, and equal cold restore without
replay. The existing jobs proof and 170 focused regression/structure checks pass.

This adds no production provider trial or backend switch. Full watchdog
collection, startup reconciliation and the other remaining service, API and
qualification work are still open. Production remains SQLite.

### Native ordinary owner merge — 2026-09-09

The native owner "Merge once" answer also supports the existing ordinary PR
merge lane. It uses the same bound Answer, repository occupancy, worker epoch,
renewable reservation, gate evidence and issued intent as prospective delivery.
Approval-pinned guarded lanes run the declared verification and exactly one
retry for verification failure or stale inputs; a second red check uses atomic
RECOMPOSE_BLOCKED parking. Fast lanes retain their single composition check.
Existing prior-red evidence still blocks an unrequested rerun. Mechanical
recovery and direct native merge entry points remain disabled.

The intent precedes both draft readiness and the sole merge invocation. Exact
claim and provider identity checks run before readiness and again before merge.
The remote adapter checks the current PR state, target branch, reviewed head
and base before sending an exact-head merge request. The ordinary GitHub path
retains its pre-call base check; it does not claim a provider-side atomic base
lease. Prospective-main delivery still uses its existing Git ref compare-and-swap.
The new adapter never falls back to a second merge request after quota or other
errors. Lost readiness, issuance, merge or confirmation responses leave the
attempt uncertain. Exact observed completion settles it without another call.

Closure observed between verification checks is re-observed and settled only
after stopping lease renewal. A reopened PR aborts the unissued attempt instead
of taking a third composition pass. Disposable cases cover these races, claim
or repository changes after readiness, guarded/fast behavior, bad provider
responses and cold restore. Focused adapter, storage and contract checks pass;
legacy fallback behavior remains covered separately. Providers and planning
were mocked or ineligible. Production remains SQLite and the broader migration
qualification is unfinished.

### Native guarded-composition parking — 2026-09-09

A native guarded mission now parks in RECOMPOSE_BLOCKED with its attention
card in the same transaction. Parking requires the two latest exact Run/PR
gate receipts: attempt 1 and the one retry, both red at the reviewed head.
The first receipt must follow the current DRAFT_READY transition. Old evidence
cannot park a manually retried mission, and an unsettled delivery intent blocks
the transition. Workflow history retains both receipt IDs and verification
diagnostics. Duplicate callers do not repeat the transition or planning.

The existing corrective policy runs after commit. A fallback card survives a
worker failure; successful supersession withdraws it before notification.
Existing card re-raise policy is preserved. Disposable cases cover interrupted
state/card writes, concurrent callers, stale or mismatched evidence, reader and
cross-project denial, pending intent exclusion, card suppression/reopening and
simulated corrective supersession. The delivery proof includes cold restore;
SQLite guarded/fast-lane and corrective-policy regression checks pass.

This qualifies parking and attention, not ordinary native merge execution or
mechanical redelivery. Those paths and the wider migration remain unfinished.
No real provider/model call, production connection or cutover was performed.

### Owner-requested native prospective-main delivery — 2026-09-09

The native owner "Merge once" answer now reaches the existing grant-covered
prospective-main lane. It requires the explicit provider/project/host checkout
binding, matching canonical checkout/worktree identity, the local landing mutex,
exact card and approving review, current PR target/head/state, existing canonical
gate and grant, and fresh provider identity/base/head observations. The Answer
and reservation commit together; issuance precedes the sole provider mutation.
Receipt, completion event and intent settlement commit atomically, followed by
the existing terminal workflow and cleanup. Contention consumes no Answer.

The shared worker-lease runner renews reservations through long gates. A trusted
adapter refusal before it invokes git push records a refusal receipt and abort
together. Errors during or after push, even CAS-looking stderr, remain uncertain.
Lost issue/lease/receipt responses cannot produce a retry. Uncertain outcomes
set an explicit mission blocker and carry only acknowledge attention; confirmed
settlement withdraws the attention. Existing quota cooldown evidence is retained.

Claude's bounded coordinator review led to the refusal, uncertainty-copy and
lease changes. Disposable proofs cover races, long gates, response loss,
interrupted refusal writes, grant revocation, changed repository/target/base,
closure during the gate, reader denial, cooldowns and cold restore. Focused
storage, contract, owner-action and local Git composition checks pass. External
providers were mocked; real Git checks used disposable local repositories.
Ordinary direct native merges, mechanical recovery, startup/API selection and
full migration qualification remain unfinished. Production still uses SQLite.

### Composed-delivery recovery against delayed PR state — 2026-09-09

An issued composition cannot now settle as unperformed or closed from PR status
alone. It additionally requires an exact repository-bound main-ref observation
newer than the stopped-worker fence, in the current worker epoch, showing the
gate's unchanged base. The prospective commit itself or any other advanced main
keeps the attempt unsettled. A subsequently confirmed merge still closes it.
Latest evidence follows journal commit order; failed observation writes roll
back with their edges. No provider call or retry is made by reconciliation.

All 60 focused checks and the disposable delivery/upgrade/restore proof pass,
including delayed OPEN/CLOSED state after a possible main push, pre-fence reads,
stale workers, wrong repository/head, reader denial and interrupted evidence.
Native provider execution remains disabled pending coordinator qualification.

### Stable provider identity at delivery issuance — 2026-09-09

Native issuance now requires a fresh input observation containing the GitHub
repository's numeric ID, matched against the project's unique catalog binding.
Missing mappings, different IDs/providers/names, and old observations lacking
identity refuse a new call right. The read-only remote identity observer checks
all fetch and push URLs before reading GitHub's repository ID. Retained GitHub
installation links do not become active credentials or inferred mappings.

Direct native merge entry points now explicitly refuse execution, matching the
existing owner-resume denial, until the provider coordinator uses the durable
intent. Already-recorded terminal results remain readable and idempotent.
All 65 focused checks and the disposable delivery/upgrade/restore proof pass;
negative cases include extra push targets, malformed provider IDs, mismatched
PR URLs, duplicate project mappings and missing identity at issuance. Provider
responses were mocked. Native execution and mechanical recovery remain open.

### Native gate evidence and blockage attention — 2026-09-09

The shared merge and grant paths now record native gate receipts with their
exact PR links atomically. Native prior-failure lookup follows that PR instead
of a global recent-receipt window. Blockage evidence and its owner card commit
together, with concurrent fingerprint deduplication and the existing re-raise
policy preserved. Notifications follow commit. Ambiguous PR links, wrong Runs,
stale bindings and incomplete scope refuse; oversized PR relations refuse
instead of silently omitting evidence.

The disposable proof covers interrupted receipt/card writes, competing writers,
old failures beneath unrelated activity, reader/project denials, both re-raise
settings, material fingerprint changes and cold restore. All 66 focused storage,
contract and merge checks pass. Native provider execution and mechanical
recovery remain unfinished; production still uses SQLite.

### Native delivery occupancy and schema 20 — 2026-09-09

Delivery intent changes now update a current-head projection in the same
transaction. Its project/active-phase index makes admission bounded: competing
missions in one project get one reservation, and the loser keeps its owner card
open. Issuance also refuses competing unresolved historical claims. Neither
clock expiry nor recovery fencing silently releases this occupancy.

Schema 20 backfills current heads from the intent journal without changing
history. It retains old competing claims rather than dropping one to satisfy a
new uniqueness constraint. Cold verification detects drift between the heads
and their journal source. The upgrade proof preserves an outstanding issued
call, rolls back interrupted backfill and verifies idempotent installation.

The disposable delivery proof covers competing missions, access denials,
upgrade, drift and cold restore. All 60 focused checks and the existing schema,
bookkeeping and policy-staging upgrade proofs pass. Provider execution remains
disabled: it must first verify the remote against the project's unique stable
provider repository ID and preserve the existing canonical gate and local
landing mutex. This project-level index alone is not provider identity proof.

### Native delivery intent and reconciliation foundation — 2026-09-09

An owner-bound recovery Answer and delivery reservation commit together. The
worker's captured recovery epoch, principal, token, lease, workflow version,
review and exact PR/card bindings are checked before issuing one call right.
A different principal can reconcile the outcome but cannot inherit that right.
Issuance requires a green gate plus a later recorded read of the same base and
candidate. The provider executor still must send that exact base/head lease.

Unsettled attempts block workflow changes, including cancellation. Fresh merged
receipts settle the intent atomically with the receipt and explicitly name the
reviewed head. A closed in-flight attempt requires stopped-worker fencing and a
newer closed observation. An owner can abort an issued attempt after that fence
only with a fresh OPEN observation at the same reviewed head and no merge
evidence. A fenced reservation with no issued-call record can abort without a
provider action. Expiry alone never releases an uncertain outcome or replays it.

Claude's bounded review identified stale-gate reuse, the issued-but-never-called
OPEN case and an absent head field on merge receipts. The implementation and
disposable proof now cover all three, plus races, rollback, stale worker epochs,
owner-only reconciliation and pending intent preservation after cold restore.
All 62 focused storage, compatibility and architecture checks pass.
This remains a storage foundation: native provider execution, mechanical
redelivery and their public recovery actions are not enabled yet. Public resume
still refuses before writing an Answer. Production remains SQLite.

### Native owner delivery decisions — 2026-09-09

Changed-head cards, owner supersession, workflow transition, effect intents and
withdrawal of the other mission cards now commit atomically. Exact Run/PR/card
and Answer bindings are required, including on replay of an imported Answer.
Later advisory text cannot obscure the terminal supersession. This retires the
recorded attempt without asserting that the changed head was reviewed.

Open-PR recovery cards and owner deferral now use native transactions with
current review binding. Concurrent observers create one card. Deferral keeps
the PR open and records its Answer, causal Event and advisory together. A
deferred recovery can surface a fresh card; a consumed resume stays bound.
The shared card copy and SQLite behavior are preserved.

The disposable delivery proof covers public observation and answers, competing
creators/answerers, rollback, replay, changed reviews, foreign relations,
partial membership, reader denials and cold restore. The changed-head slice
passed 64 focused checks; the recovery slice passed 63. Native resume refuses
before recording an Answer until fenced external execution and its outcome
reconciler are connected. No provider mutation or production connection occurs.

### Public native observation of completed PRs — 2026-09-09

`observe_draft_ready` now records confirmed merged and closed-unmerged outcomes
through native transactions and reaches the native finalizers. Receipt, PR link
and merge-observation Event commit together. Concurrent merged observations
reuse one receipt and one Event. The pre-merge closed-PR check uses the same
storage path and retains the observed closure timestamps.

New completion evidence is validated before duplicate lookup. Wrong PR numbers,
heads and incomplete SHAs refuse even when an older receipt exists. Conflicting
merge SHAs refuse rather than replacing recorded evidence. A PR that reopens
between the first read and closure confirmation remains DRAFT_READY.

The disposable proof exercises public merged/closed observations, competing
observers, pre-merge closure, exact bindings, rollback after the event edge,
reopened PRs and cold restore. All 66 focused storage, merge-observation and
architecture checks pass; the final storage/structure subset passes after the
last validation changes. All remote observations are fixtures, with no provider
mutation or production connection. Changed-head owner cards, open-PR recovery
choices, fenced external merge attempts and broader startup remain unfinished.

### Native PR polling and cooldown history — 2026-09-09

PR polling timestamps and GitHub cooldowns now use scoped native journal
streams. Polls use database time and exact Mission/Run/PR bindings. A successful
read after a cooldown restores pacing by commit order, including two reads in
the same second. Cooldown records preserve stage, reset time, quota and
delegation; they grant no delivery or merge retry authority.

The public observer can inspect an open, unreviewed fixture PR, pace repeated
reads, honor a future cooldown and observe again after expiry. Imported holds
always require reconciliation, even after their recorded time expires or a
fresh native observation is appended. The combined migration proof verifies
that guard against a real imported hold and preserves equal cold restore.
The settlement proof pins same-second ordering, binding and reader denials,
rollback after journal append and full cold restore. No provider is invoked.
All 82 focused storage, delivery, polling, quota and architecture checks pass.

Completed-outcome polling branches, recovery cards and fenced external merge
attempts remain to be connected. Normal startup and production cutover remain
disabled while those paths and the other accepted prerequisites are unfinished.

### Native delivery evidence and terminal settlement — 2026-09-09

The delivery coordinator records changed PR observations in one native
transaction. It checks the exact Mission/Run/PR association and recorded
repository, number, URL, branch and head. Competing identical observations
append one Event. Native receipt lookup no longer scans the latest 200 receipts
from unrelated Runs.

Merge and closed-unmerged finalizers now validate the linked receipt inside
the writer transaction. Workflow state, causal evidence, effect intents and
withdrawal of open Mission decisions commit together. Detached, multiply bound,
cross-project, wrong-head and malformed receipts refuse. Prior cancellation
cannot be overwritten; a merge receipt prevents a closed-unmerged transition.
Effects and worktree cleanup run after commit.

The disposable settlement proof exercises both finalizers, native merge-memory
delivery, competing observers/finalizers, complete rollback, reader denial,
receipt lookup beyond 200 newer records and cold restore. Reproduce with
`tools/postgres_delivery_settlement_proof.py`. Fixtures call no provider.
All 151 focused storage, merge, delivery-binding and architecture checks pass.
PR polling/pacing, quota deferrals, owner recovery cards and fenced external
merge attempts still need native integration; this is not a complete delivery
loop or production cutover.

### Complete native automatic grooming sweep — 2026-09-09

The service sweep now loads one project-scoped PostgreSQL snapshot and uses
the same matcher as SQLite. Node, edge and payload-byte bounds refuse an
incomplete observation. Partial workspace visibility and cross-project
relations also refuse. Automatic retirement rechecks the current revision,
planning claims and conversation links under the native writer lock. Fork
retirement additionally rechecks ancestry, repository, normalized first line
and the newest sibling before appending a retired revision.

The disposable sweep proof compares identical SQLite and PostgreSQL history,
then exercises merge and fork retirement, batch suggestions, keep-all fallback,
stable heartbeat receipts, policy disablement and degraded reads. Negative
checks cover stale fork findings, unrelated siblings, active planning, failure
after the retirement edge and two competing retirements. Cold restore passes.
The 206 focused storage, grooming and architecture checks pass. Reproduce with
`tools/postgres_groom_sweep_proof.py` using disposable PostgreSQL 18.

This completes the automatic grooming service path. Other public service and
startup paths, protected domains, reconciliation, full-data rehearsal,
off-host/PITR qualification and approved cutover remain open. Production uses
SQLite; this proof connects to no provider or production database.

### Native stale-card reconciliation — 2026-09-09

The grooming service hook now withdraws obsolete native single-Idea cards and
batches with append-only Answers. One writer transaction rechecks current
revisions, exact target sets, evidence fingerprints, repository bindings,
planning claims and existing answers. Duplicate single-Idea cards retain the
newest valid card; a malformed newer card cannot displace it. Changed or
claimed batch candidates withdraw the whole card without retiring any Idea.
Foreign or unresolved lineage remains untouched. More than 1,000 open cards
refuses before any write.

Idea lifecycle and selected planning-job reads now use native snapshot
transactions, including complete-visibility checks for legacy cross-project
associations. The retirement proof covers rollback, competing cleanup passes,
reader denial, malformed cards, lifecycle reads and re-suggestion after a
stale card is withdrawn. All 206 focused checks and cold restore pass.
The automatic sweep still needs native matcher reads and automatic/forked-head
retirement before its complete path is enabled. Production remains on SQLite.

### Native retirement batch creation — 2026-09-09

The service now creates native retirement batches after validating every
candidate's evidence fingerprint, authority SHA, current Idea head, repository
and planning claims. Existing open batches and owner-resolved fingerprints
suppress overlapping cohorts. A withdrawn batch permits a different cohort,
while its exact historical batch key remains deduplicated. Invalid evidence is
rejected before duplicate lookup, including when a malformed retained card
contains the same invalid fingerprint.

SQLite and native storage share the same batch payload. The Decision and all
target edges commit before notification. The disposable retirement proof covers
concurrent creation, overlap, keep-all, withdrawal, subsequent retirement,
failure after the second target edge, reader denial, active planning and cold
restore. The 206 focused checks pass. Recurring matcher reads, stale-card
withdrawal and forked-head reconciliation remain unfinished.

### Native retirement suggestion creation — 2026-09-09

The service can now create and answer single-Idea retirement suggestions using
native storage. Creation rechecks the current queued revision, planning claims,
evidence fingerprint and existing cards under the writer lock. Concurrent
creators produce one Decision. Keeping a suggestion suppresses its unchanged
evidence even when origin/main moves; different evidence can create a new card
after the preceding card is answered. An open card anywhere in the lifecycle
prevents another. Stale-card withdrawal remains a separate unfinished path.

SQLite and PostgreSQL use the same recorded suggestion payload. Notifications
now follow the committed Decision and target edge on both paths. The disposable
retirement proof verifies create/keep/new-evidence/retire, duplicate suppression,
reader denial, stale heads, active planning, rollback and notification timing.
All 206 focused checks pass. Recurring matcher reads, native batch creation,
stale-card cleanup and forked-head retirement remain unfinished.

### Native retirement batch answers — 2026-09-09

Existing retirement batches now accept `retire_all` and `keep_all` through the
public native service. One transaction rechecks every recorded candidate,
evidence fingerprint, exact target set, repository, live Idea head and planning
claim before writing any result. Retirements, supersession edges, the Answer and
its per-candidate results commit together. An invalid or stale candidate leaves
the whole batch unanswered. Concurrent answers have one winner.

The retirement proof includes a failure after writing the second retired Idea,
stale revisions, mismatched fingerprints and repositories, active planning,
reader denial, keep-all behavior, concurrency and cold restore. The single and
batch paths share post-commit decision-memory capture. Complete workspace
visibility remains required for legacy cross-project claim detection. Automatic
batch creation, recurring sweep reads and forked-head reconciliation remain
unfinished. Production remains on SQLite.

### Native Idea retirement and grooming answers — 2026-09-09

Public `retire_idea` appends a retired native Idea revision and its supersession
edge atomically. Answering an existing single-Idea grooming suggestion commits
its Answer and retirement in the same transaction. The writer lock serializes
competing answers; the losing caller cannot create a second Answer or head.
The command rechecks the Decision digest, exact target, offered choice, current
Idea revision and planning claims. A newer queued revision keeps the old card
unanswered. An already-retired lifecycle can be acknowledged without another
retired revision. Decision-memory capture remains best effort after commit,
matching the existing SQLite behavior.

An active job anywhere in the workspace blocks retirement. Only a graph bound
to that job's exact live planning attempt can exempt its own claim; token,
selected attempt and expiry are checked before and after the transaction.
Legacy imports can still contain cross-project Idea links and job associations,
so retirement currently requires complete workspace visibility. Cross-project
lineage/Decision edges and ambiguous forked lifecycles refuse. Project-scoped
retirement for partial readers needs project-closure enforcement first.

`tools/postgres_retirement_proof.py` exercises the public commands, concurrent
answers, post-write rollback, stale revisions, active and foreign-project jobs,
foreign lineage and Answer edges, reader denial, attempt fencing, and cold
restore. The automatic grooming sweep, creation and answering of retirement
batches, and forked-head reconciliation remain unfinished. No provider or
production service is used by this proof.

### Historical global bookkeeping preservation — 2026-09-09

Schema version 19 preserves exact `service_counters` and `queue_groom_state`
rows from the frozen legacy graph. These are whole-graph observations, so they
remain historical evidence and never seed new project counters, accepted
grooming fingerprints, or current decisions. Opaque timestamps, negative and
zero counters, malformed observation JSON and nullable fingerprints survive
unchanged. An explicit anchor project binds the journal records without
claiming the old values describe that project.

The optional combined-import selection adopts both tables atomically with the
other domains. Missing lazy tables mean zero rows; an import receipt still
prevents replay. Schema-owner import requires visibility of the whole workspace.
Runtime reads require the same complete visibility, enforced by forced row
security, including a restrictive journal policy that hides bookkeeping archive
references from readers with partial workspace access. Runtime writes are
denied. The receipt binds the import to its source graph manifest. Cold recovery compares each archive,
journal baseline and protected row, and refuses missing bytes or drift.

`tools/postgres_bookkeeping_proof.py` covers exact preservation, partial-reader
and partial-writer denial, runtime write refusal, rollback, concurrent import,
empty-source replay refusal and cold restore. Combined migration/restore,
upgrades through version 19 and the preceding policy-staging upgrade pass.
Native grooming decisions, other operational/security domains, live service
adoption and the separately approved production cutover remain unfinished.

### Native grooming heartbeat persistence — 2026-09-09

Queue grooming now records its heartbeat and accepted outcome in one scoped
journal transaction. A changed outcome creates its Receipt in that transaction;
unchanged observations retain the same Receipt across restarts. Concurrent
groomers cannot duplicate a changed receipt. Failed journal or graph writes
leave the preceding heartbeat and accepted fingerprint intact. Reads are
project-scoped, and cold recovery checks every observation against its exact
receipt. No schema version change is needed.

The disposable `tools/postgres_groom_checks.py` proof covers the public service
hook, repeated and concurrent observations, reader and foreign-project denial,
invalid input, rollback, receipt corruption and cold restore. Existing SQLite
grooming tests still pass. Historical `queue_groom_state`/`service_counters`
imports and the remaining grooming decision/retirement paths are not completed
by this persistence change. Production remains on SQLite.

### Public native local dispatch — 2026-09-09

Ordinary local `start_run` now consumes the native capacity claim and uses the
existing adapter, prompt, worktree and real supervisor. Its separate service
composition binds graph, workflow, process and effect writes to that claim;
the shared service's graph is never swapped. The dispatcher reuses the
service's original host/epoch binding, rechecks policy and workflow immediately
before spawn, and transfers occupancy only to the exact recorded running Run.

Two service instances cannot launch the same approved version twice. A waiting
caller does not advance the version owned by an in-flight dispatcher. A lost
capacity race leaves the Mission approved. A failed launch retains uncertain
occupancy and requires recovery, even if a local caller believes the process
did not start. Cancellation still fences the dispatcher. If launch returned a
handle before registration failed, the dispatcher cancels its own process and
waits for verified group death. A lost response has no such handle; unknown
outcomes and restored claims are never retried automatically. Consumed claims
cannot be reclaimed merely because their lease expired.

`tools/postgres_launch_checks.py` runs actual fixture subprocesses through the
public start method. It covers competing starts, queue draining after release,
verified no-change completion, reader denial, cancellation before and after
spawn, lost launch response, retained occupancy, and cold restore. No provider is
invoked. The existing approval proof now verifies an immediate local placement
without issuing a launch grant. The executor-ledger selector also positively
identifies `ProjectGraph`, preserving existing non-PostgreSQL test adapters.

Remote hosts, owner-Mac requirements and candidate cohorts remain queued.
Their native placement/canary/dispatch integration is unfinished; this change
does not choose a local fallback for them. Server/CLI backend selection,
reconciliation of unrecorded launches and imported holds, protected stores,
production rehearsal, backup verification and cutover remain open.
Production remains on SQLite.

### Pending policy recovery evidence — 2026-09-09

Schema version 18 retains policy staging markers and stage files as separate,
project-scoped records. Their exact original rows, file bytes, legacy paths and
Event bindings survive import and cold restore. Missing files, missing Events,
orphan files, invalid documents and foreign policy paths stay visible as
reconciliation findings. A lazily absent staging table imports as zero rows.
Only the schema owner can import; runtime roles can read scoped records but
cannot insert, update, delete or activate them. Every record has the single
status `reconciliation_required`. Copied host paths remain unvalidated.
Classifications use graph evidence frozen with the source snapshot, including
recorded absence; later graph additions cannot change the imported findings.
The result reports classification counts. An ordinary marker with its file
produces two evidence records, each requiring an explicit project mapping.

The importer never calls policy recovery, writes policy.json or removes source
files. Inputs must be closed snapshots; it refuses symlinks, schema drift,
incomplete project mappings, mismatched graph projects and changing stage
bytes. Markers and total stage bytes are bounded at 10,000 entries and 64 MiB
per collection, with refusal instead of truncation. Combined import includes
the domain only when its directory and explicit source-key mappings are supplied.
The copied snapshot directory is separate from its explicitly declared original
stage directory, which must match the original policy path's parent. Legacy
paths stay verbatim; a captured file match does not validate a restored host path.

Disposable proofs cover read isolation, runtime write denial, one concurrent
import winner, rollback after staged writes, version 17 upgrade and rollback,
combined migration and cold restore with missing/corrupt blob detection.
Production policy activation and migration cutover remain excluded. Pending
stages must be reconciled through the existing SQLite recovery before cutover;
preserving them does not resolve their outstanding authority decision.

### Native owner-approved engine recovery — 2026-09-09

Engine health offers now use bounded project-scoped Decision/Answer reads.
The writer transaction rechecks the exact approved workflow episode before
offering or answering. The original Mission digest and recorded offer bind the
answer. A reroute atomically creates one successor, its approval Decision and
its workflow/navigation record; retries resume the recorded answer. The
existing service then cancels the predecessor and approves the fresh digest.
Repository, base, scope, limits, checks and execution role remain unchanged.

The disposable native proof covers concurrent offers/answers/successors,
keep-waiting windows, reader and cross-project denial, stale episodes, wrong
digests, rollback, incomplete-successor refusal, public start/health recovery
and cold restore. Existing SQLite reroute behavior remains covered. Native
capacity admission still keeps the approved successor queued; this does not
enable providers, production startup or cutover.

### Native checkpoint and idle-advisory blockers — 2026-09-09

Runtime blocker text now has an explicit native journal fact, bound to the
current Mission version and prior source position. The graph observation,
Mission text and journal fact commit together. Duplicate text does not write;
reader updates, stale versions and observations from a superseded or stopped
Run refuse. Advisory changes cannot alter workflow state, Run identity, approval
version or effect intents. Normal transitions replace the advisory as before.

Portfolio projection version 2 and cold workflow comparison replay advisory
facts separately from transitions and reject changed authority fields. Old
projection generations require rebuilding before serving current reads.
The disposable blocker proof covers concurrency, rollback, scope, stale Run
observations, idle Decisions, rebuilding and cold restore. The native candidate
proof covers both on-track and off-track checkpoint review followed by final
verification/review and local delivery waiting. The full native service and
cold-restore proof passes without SQLite files or real model/GitHub providers;
137 focused storage, checkpoint, workflow and architecture checks pass.
Normal native startup, host/policy selection, provider delivery, remaining
security/operational domains and complete migration qualification remain open.

### Historical prompt index and compressed artifact adoption — 2026-09-09

The administrative importer now preserves a closed flight-recorder index,
every indexed row (including exact metadata text), and the exact compressed
bytes. Each digest requires an explicit project mapping. It does not infer
Run ownership from paths or prompt metadata. New native capture and historical
reads share the scoped recorder interface without creating a SQLite file.

Import refuses missing mappings, schema drift, live SQLite sidecars, symlinks,
changing index bytes, invalid compression, mismatched sizes/digests and occupied
targets. Index and individual body inputs are bounded at 64 MiB and refuse
larger inputs without truncation. Private archives retain original bytes;
runtime journal facts expose digest/reference bindings, not prompt metadata.
Unindexed files are explicitly not imported and remain part of the separate
filesystem inventory requirement.

Artifact adoption can join the combined migration transaction. Failure after
any domain, including artifact comparison, rolls back all native references.
The disposable artifact proof and combined rehearsal cover concurrent imports,
scope denials, exact preservation, empty-import replay refusal, and cold restore.
Recovery refuses missing or corrupt index, row-archive or compressed-body bytes.
Fifty-five focused storage, recorder and architecture checks pass. Full real-data
rehearsal, other files/security domains, remaining service paths, and
off-host/PITR qualification, and approved cutover remain unfinished.

### Native mid-run checkpoint prompt capture — 2026-09-09

The service's mid-run reviewer now uses the same explicit native recorder as
final review. The disposable candidate proof enables checkpoint review only
inside the test, records a scripted on-track checkpoint while the workflow is
RUNNING, refuses a repeated threshold, and then completes final verification
and review. Both prompts remain dereferenceable after native capture, no
SQLite file appears, and cold restore passes. Seventy-nine focused local checks
pass. Off-track and idle-advisory blocker updates, historical artifact import,
provider delivery and normal service startup still require native adoption.

### Native changed-candidate review and prompt retention — 2026-09-09

A changed native candidate now passes actual verification and a scripted
independent review, then reaches WAITING with its branch ready locally when
there is no GitHub origin. The proof checks exact review evidence, repeated
polling and absence of a fabricated pull-request receipt. It creates no SQLite
file and invokes no real model or GitHub provider.

Advisory choices audits now retain their result atomically for the exact Run,
executor ledger and candidate identity. Scope, ledger digest, execution links
and any binding Review must agree. Concurrent writes retain one result;
detached historical evidence is reattached and failed attachment rolls back.
The existing non-binding semantics and external audit behavior are preserved.

Final-review prompt capture reuses the bounded background recorder queue and
redaction, with an explicitly configured private blob store. Native graph
facts retain original and redacted digests plus allowlisted metadata. Capture
failures remain counted and cannot interrupt review. Reads enforce project
scope; recovery verifies referenced bytes and refuses missing bodies. The
full service/cold-restore proof, focused artifact fault checks, 85 local checks
and 25 final recorder/structure checks pass. Legacy artifact-index import,
mid-run checkpoint capture, provider delivery and full service startup remain
unfinished. Public native launch and production cutover remain disabled.

### Native local supervision and cancellation authority — 2026-09-09

Native cancellation now checks project write permission before any process
signal or provider cancellation. A later database denial cannot undo an
external stop. Existing process-registry epoch and reconciliation checks still
refuse old worker handles before signalling after a restore.

The disposable service proof starts actual local fixture processes through a
renewable native dispatch claim. Each process has a real supervisor attachment,
an isolated Git worktree and private completion markers. Public polling checks
the live process identity and records an idle sample. A successful fixture
passes real verification and reaches ALREADY_SATISFIED; operator cancellation
stops another fixture and records CANCELLED. Read-only callers, pre-restore
workers and fresh workers facing unreconciled records cannot signal a process.
All fixture processes finish before cleanup. Native service/cold-restore proof
and 118 focused checks pass. No coding provider or production process starts.
Normal service policy/host selection and public native launch remain closed;
changed-candidate review, delivery and full operational adoption remain open.

### Native executor ledger and verified no-change completion — 2026-09-09

Successful native Runs now record their canonical executor decision ledger in
one scoped transaction. Concurrent callers retain one ledger. Historical
detached evidence is reattached using the existing newest-record rule and an
exact project/Run query; another project's matching body cannot be adopted.
Mission provenance and execution links must agree. Failed attachment rolls
back the Evidence and journal; a mismatched linked ledger refuses.

The service proof now drives public polling through the actual candidate
pipeline and local verification runner in disposable Git worktrees. A successful
no-change outcome reaches ALREADY_SATISFIED only after its declared command
passes. Missing commands and a failing command reach FAILED. Terminal effects
complete with notification channels disabled; repeated polls append nothing.
Ledger concurrency, scope, rollback, historical attachment and cold restore
pass, along with 97 focused local checks. These fixtures start no coding
provider and never probe the recorded fake PIDs. Changed-candidate review and
delivery, live supervision and native public launch still require qualification.

### Native terminal Run observations — 2026-09-09

Quota and usage observations now deduplicate inside the graph transaction.
Native terminal polling no longer requires a SQLite lock for these facts.
Each Event and its Run edge commit together; an edge failure leaves neither
the Event nor an advanced journal head. Quota caches update only after commit.
Unknown usage stays unknown, and repeated usage observations retain the first
record rather than creating duplicate costs.

The disposable service proof exercises public failed-Run polling using local
outcome files and recorded fake handles; it never probes or signals their PIDs.
It checks concurrent deduplication, read-only denial, rollback, repeated polling,
terminal effects with notification channels disabled, cold restore and a stale
poll after cancellation. An explicitly empty native notifier needs no SQLite
lock or notification receipt. The stale
poll can retain actual outcome evidence but cannot overwrite the newer workflow
state. Successful verification/review/delivery, live supervision and normal
native startup remain unfinished. Production continues to use SQLite.

### Native admission capacity previews — 2026-09-09

Native service admission now observes capacity using the same checkout binding,
protected-path, repository and engine checks as atomic claims. Observations
run in a read-only snapshot, require complete workspace visibility, include
the current workflow version and never reserve a Run or capacity. Uncertain
or incomplete occupancy refuses rather than returning a partial total.

The service uses its existing engine and repository policy resolution and
reports bound host occupancy. Runtime slot overrides update the preview.
Read-only cap resolution does not append policy-degradation facts or suppress
their later recording by commands. Missing configuration still blocks launch:
these observations do not declare eligible hosts or replace canary/platform
checks. Native capacity and service proofs cover preview/claim agreement,
cross-project occupancy, partial visibility, protected paths, policy overrides,
read-only views and cold restore; 110 focused local checks passed.

### Renewable native dispatch worker — 2026-09-09

An explicit trusted launch callback can now run under one renewable capacity
claim. It receives the guarded native graph and the existing reserved Run
identity. Success requires the exact service-registered Run and transfers
occupancy to that Mission. Callback failure, a missing Run, cancellation or
lease loss retains uncertain occupancy and revokes the dispatch token when
the interruption can be recorded. No callback is automatically retried.

Dispatch and planning reuse one lease-thread lifecycle. A concurrent renewal
can invalidate a snapshot before its writer lock is acquired; guarded
transactions retry that setup race once, only before caller code starts.
They never replay a transaction body. Disposable capacity and service proofs
cover real service registration of fake handles, renewal beyond the initial
lease, concurrent dispatch, response loss before and after registration,
heartbeat failure, cancellation, setup retry, body rollback and cold restore.
The callback proof starts no process or provider. Service policy and host
selection still need adoption before native public launch can be enabled.

### Reconcile claims against recorded stopped Runs — 2026-09-09

An uncertain native capacity claim can now be released against its exact
recorded stopped or finished Run. Reconciliation checks claim version,
principal, host, current epoch, workflow Run binding, process registry state,
Mission provenance and the asserted execution edge. It resolves the launch,
releases the claim and appends a receipt in one transaction. Concurrent
attempts have one winner, and journal failure rolls the entire change back.

The disposable proof refuses running, missing, lost, orphaned, foreign and
restored evidence. A Mission still marked RUNNING cannot release its claim
merely because the process finished. After it enters verification, the claim
can release while the Mission retains repository occupancy. The proof also
checks stale dispatcher refusal and cold restore. This is reconciliation of
recorded native outcomes in the current epoch; unrecorded external outcomes,
restored host re-observation and imported admission holds remain open.

### Native queued-dispatch observations — 2026-09-09

The public queued-dispatch pass now reads bounded, project-scoped native
candidates and preserves the existing repository ordering. Read-only callers
refuse before dispatch. An individual failure records its bounded error code
and a native counter increment without stranding subsequent candidates. For
an approved Mission, the waiting reason and counter fact commit together.
An existing recovery state retains its recorded launch cause; a concurrent
state winner is neither rewritten nor counted as a dispatch failure.

Native operational counter increments are immutable Event facts and can be
read by project members. The disposable service proof covers actual queueing
with unavailable engines, stable waiting intervals, failure isolation,
rollback, concurrent counters and cold restore. No executor or provider starts.
Legacy global counter baselines still require explicit import, and native
capacity policy/host adoption still blocks actual service launch.

### Native co-occurrence settlement — 2026-09-09

The existing settlement scorer now runs inside a scoped PostgreSQL writer
transaction. It uses the existing 500-Mission candidate window, shared-token
rules and eight-edge cap on both endpoints. The native path warms its bounded
index within the transaction and retains no cross-request candidate cache.
Concurrent settlement cannot duplicate pairs or exceed the cap, and a failed
insertion rolls back the whole pass. Derived edges remain outside asserted
authority and produce no immutable journal facts.

Public pre-run cancellation now completes its co-occurrence effect instead of
recording the missing SQLite-lock failure below. Native service and capacity
proofs cover that effect, concurrent settlement, project isolation, reader
denial, role changes, rollback, repeated settlement, linked Idea evidence and
cold restore. Startup full-cache rebuild and actual-data verification
remain open; the bounded warm-up is not a durable incremental token index.

### Native cancellation revokes dispatch claims — 2026-09-09

Cancellation now changes workflow state and retires its native capacity claim
in one transaction. An unused reservation releases capacity. A consumed
dispatch right loses its token but retains occupancy for reconciliation;
cancellation never assumes an external process stopped. The workspace writer
lock serializes cancellation against dispatch. Journal failure rolls both
changes back, and stale guarded graph writes refuse after cancellation.

The disposable proof covers public pre-run cancellation, reader denial,
rollback, repeated command replay, concurrent dispatch/cancel, retained
uncertain occupancy and cold restore. The public effect loop exposes a pending
port: co-occurrence settlement still requires SQLite's graph lock and records
an ambiguous effect receipt. That consumer and external-outcome reconciliation
remain unfinished; this change does not enable native service dispatch.

### Native mission collection pages — 2026-09-09

Summary and execution pages now use scoped native counts, keyset selection and
bounded closure-receipt reads. Repository filtering happens before selection.
The page is materialized between journal-token reads; a changed commit retries
the entire page once, and continuing churn refuses instead of returning mixed
ownership evidence. Execution snapshot tokens bind the project, principal and
commit position. A project-only reader receives no whole-workspace integrity
claim or private-project diagnostics.

The disposable service proof covers public collection methods, next-page
cursors, read-only access, private-project exclusion, stable and changed
snapshot tokens, malformed cursors, concurrent mutation, exact closure
relationships, and the configured 1,000-row maximum with its extra next-page
probe. Native collection reads create no journal facts. Full service/API
activation and other consumers remain open.

### Read-only native mission views — 2026-09-09

Opening an approved Mission now uses a native admission preview instead of
attempting to record new evidence. Both owners and read-only project members
can view it without advancing the journal. Preview preserves recorded ready
time, project isolation and imported-assessment holds. Start commands still
record durable assessments, and readers still cannot write them. The native
service and admission proofs cover these behaviors. SQLite's existing durable
assessment behavior is unchanged.

### Native start queue and Run registration — 2026-09-09

The public `start_run` method can now keep a native Mission queued while
dispatch adoption remains unfinished. It no longer assumes a SQLite lock when
passing the queue notification to the configured notifier. Repeated requests
preserve the existing queue interval and do not start a process. SQLite retains
its existing notification lock. The service proof checks this through actual
public approval and start calls with empty notification channels.

The native capacity proof also exercises the real service's local Run
registration method with a recorded fixture handle and dispatch-bound graph.
It checks the Run relationship, registry record, workflow cursor and capacity
transfer, then refuses a stale registration. The fixture never starts or probes
the recorded PID. Provider launch, notification-channel adoption and the
complete service dispatch path remain unfinished.

### Capacity transfer and dispatch write fencing — 2026-09-09

A consumed capacity claim can now transfer to its exact recorded RUNNING
Mission, Run relationship and host process record. Resolving the launch identity
and releasing the extra claim happen in one transaction. The running Mission
still occupies the engine slot and repository; verification releases the engine
slot while retaining repository occupancy. Missing Run relationships, registry
records, wrong state and interrupted journal writes cannot free capacity.

The dispatcher can obtain a graph whose transactions check its live claim
before work and before commit. Graph, workflow and process-registry writes then
refuse after expiry, transfer or restore. A lease expiring during a write rolls
the transaction back. Planning workers reuse the same transaction wrapper with
their existing planning-attempt checks. The disposable native capacity proof
exercises these paths without starting or probing a process. Full service
dispatch adoption and uncertain external-outcome reconciliation remain open.

### Native capacity reservation — 2026-09-09

Schema 17 adds a native capacity claim bound to an approved workflow version,
its durable launch reservation, principal, registered host and mapped checkout.
The claim transaction checks repository capacity, protected-path overlap and
the engine's host capacity across projects under the workspace writer lock.
Incomplete project visibility and unknown active Run placement refuse a grant.
The current trusted dispatcher supplies the policy caps; policy configuration
and the service launch caller still need adoption.

A claim's token can consume its dispatch right once. Renewal uses database
time. Expiry and restore retain uncertain occupancy for reconciliation, and an
expired or restored token cannot begin, renew or release work. Only an unused
live claim can release directly. Dispatched completion/reconciliation and
service integration remain open; the service still refuses native execution.
No worker, process or provider is started by this store or its proof.

`tools/postgres_capacity_proof.py` covers competing claims and dispatchers,
repository and cross-project host caps, protected paths, scope and host denial,
checkout binding, stale workflow versions, renewal, expiry, journal rollback,
row drift and two-cluster restore fencing. The schema proof upgrades from
version 1 through 17 under the migration role and rolls back an injected failed
version-17 installation. All fixtures are disposable.

### Atomic public approval — 2026-09-09

The approval Answer, its Decision relationship, any automatic-policy Receipt,
workflow transition, and effect intents now share one transaction in both
backends. Digest, base, preflight and delegation checks remain at the service
boundary. Concurrent approvals commit once; losing or failed transactions leave
no stray approval facts. Post-commit decision memory and mission receipt reads
use scoped native queries. Queue previews filter approved missions before their
native bound and refuse overflow instead of inventing a complete queue.

The disposable PostgreSQL service proof exercises actual public approval on a
local Git fixture, wrong digest/base, blocking preflight, read-only denial,
injected journal failure, concurrent approval and cold restore. SQLite also
proves rollback after the transition, including its Answer, Receipt and outbox.
Native execution remains queued because capacity claim adoption is unfinished;
approval does not activate a server backend or invoke a provider.

### Public planning service methods — 2026-09-09

`MissionService.new_idea` and `reply` now use native engine-health and
review-recovery evidence. PostgreSQL no longer falls through the service's
graph-less test-double behavior. Canary reads are bounded by project and Event
kind; learned schema failures retain their planning exclusion. Review-blocked
mission selection uses the same authoritative state filter in both backends.
The scripted native proof exercises both public service methods, including
carrying retained review findings into a reply. No provider or server backend
switch is enabled by this change.

### Renewable planning worker — 2026-09-09

The native worker now claims an accepted job, calls its explicitly registered
handler with an attempt-bound graph, renews the lease, and retains changing
transcript snapshots and the final result. Concurrent claims dispatch once.
Failed or uncertain calls retain their cause and require reconciliation before
retry. Expired workers cannot overwrite a settled result. Transcripts over
64 MiB are refused and the host file remains available for recovery.

The disposable service proof covers a turn longer than its initial lease,
competing workers, transcript and result restoration, handler failure, missing
handlers, and renewal failure. No real provider runs. Server endpoint adoption,
job discovery, existing retry policy and managed-checkout integration remain open.

### Attempt-bound planning writes — 2026-09-09

Native jobs can renew a current lease using database time, with the renewal
recorded in the same journal transaction. A trusted planning worker can bind its
ProjectGraph and service persistence to that exact job token. Each transaction
checks the claim before work and again before commit. Expiry, completion and
restore fencing therefore close graph, conversation and workflow writes as well
as job completion. Already-started external calls still require reconciliation.

Planner recovery reservations now use this bound attempt and the existing native
budget ledger. Duplicate recovery cannot grant another slot; a new attempt
retains the job's consumed budget. Without a bound native attempt, recovery is
not authorized. SQLite retains its existing reservation behavior.

The disposable service proof covers lease renewal rollback, reader and wrong-token
denial, expiry during an open graph write, stale service transitions and adoption,
reconciliation before retry, and unchanged recovery budgets. Its cold restore
includes request, result and recovery artifacts. Automatic worker renewal and
server dispatch wiring are not yet installed.

### Scoped planner reads and schema observations — 2026-09-09

Planner memory selection, job-result recovery, competing-work context, and
mission outcome reads use named persistence operations. Repository, job, project,
and mission-ID filters run before record transfer. Job history refuses oversized
results; memory selection retains its trusted-creator and supersession checks.
Response-schema observations stream only their Event kind and compute the
failure streak within the same write transaction as the new observation.

The private PostgreSQL service proof uses scripted responses and a temporary Git
repository to exercise Planner start, reply, result recovery and service adoption.
It checks private-memory exclusion, repeated job recovery without another turn,
repository-local competing work, concurrent schema streaks and failed-write
rollback. These checks invoke no real model and leave production on SQLite.
The planning-job worker's native lease and retry wiring remains separate work.

### Native planner result adoption — 2026-09-09

The real service now adopts the Planner's recorded Conversation, Mission and
Decision into native conversation navigation and workflow authority in one
transaction. It validates project-local proposal and decision edges, preserves
an existing mission's version and state, and makes concurrent duplicate results
idempotent. Older or branching conversation results cannot replace a newer
binding. An imported binding with unknown revision requires reconciliation.
Notification construction with explicitly empty channels performs no receipt
scan. The SQLite service uses its existing adoption transaction through the same
named graph operation.

The disposable native service proof exercises actual Planner proposal creation,
service adoption, supersession and decision withdrawal. It covers concurrent
retries, approved-state preservation, reader and foreign-project refusal, missing
decision edges, journal rollback, and cold restore with equal graph and domain
history. No provider or production database is used. Full planning-job runner,
API, approval, capacity admission and notification delivery adoption remain open.

### Native planning integrity and impact reads — 2026-09-09

- Schema 16 adds an authenticated boolean coverage check. It grants no
  project access. Native whole-workspace verification runs through the normal
  runtime role only when every project is visible; partial visibility reports
  unavailable rather than claiming that a filtered chain is complete.
- Project-facing reports contain verdicts, observed positions and timestamps,
  not other projects' record IDs or payloads. Cached last-completed proofs
  expose staleness and recheck membership and principal access. Explicit
  verification scans all three original integrity dimensions.
- The real Planner proposal-finalization method now produces approval
  Decisions with native integrity claims. Repository impact lookups filter
  before transfer; a request exceeding the native history bound becomes an
  explicit advisory failure rather than a silently incomplete result.
- Disposable integrity/proposal, schema-upgrade, service and cold-recovery
  proofs pass, including tampering, revocation, cross-project isolation and
  1,001-record overflow. Focused graph/storage/planner tests and the existing
  structure/architecture gates pass. This covers proposal finalization, not
  provider planning, service adoption of its view, or approval/execution.

### Native service queue bookkeeping — 2026-09-09

- Queue lifecycle helpers now call named graph operations. SQLite retains
  its existing history implementation; PostgreSQL uses the same native
  queue reducer for service bookkeeping and version-checked commands.
- The existing service's queue entry/exit methods preserve interval numbers
  and entry times across repeated and racing calls. Entry requires current
  APPROVED authority. Failed journal writes roll back both queue state and
  graph Events, and read-only callers cannot open or close intervals.
- Admission and watchdog queue-row reads use a scoped lookup. Notification
  delivery and the remaining admission/watchdog queries still need native
  adoption; the service proof exercises queue bookkeeping with notifications
  explicitly disabled and does not claim complete dispatch integration.
- The native service, core (22 checks) and cold-recovery proofs pass, as do
  153 queue/admission/notification/graph tests and the structure/architecture
  gates. No provider call, production database change or process launch occurs.

### Native admission assessment evidence — 2026-09-09

- The existing admission controller now records native assessment state,
  immutable Evidence and its journal fact in one transaction. It reuses the
  existing canonical fingerprint and unknown-value rules. Repeated or racing
  assessments create one fact; changed assessments preserve the first ready
  time across restart and cold restore.
- Schema 15 binds the current state to same-project Mission and Evidence
  nodes. Read-only and foreign-project writes fail. Imported assessment holds
  require reconciliation before native evidence can replace their state.
  Cold comparison verifies current rows, journal versions and Evidence bindings.
- Disposable admission, real-service, schema-upgrade and combined migration
  proofs pass. Existing storage/admission checks and the structure/architecture
  gates pass. Service persistence arguments are grouped to keep the constructor
  within the existing complexity limit. Capacity claims and normal execution
  remain closed pending their native implementation.

### Durable native launch reservations — 2026-09-09

- Schema 14 and the existing service's reservation methods now preserve one
  Run identity per approved workflow version. Concurrent callers receive one
  reservation; another host, stale version or unreconciled imported hold
  cannot replace it. An unresolved earlier reservation also prevents a new
  workflow version from creating another launch identity.
- Resolution requires the exact reserved Run, its Mission provenance and an
  asserted executed_as edge. Reservation/resolution/fencing and their journal
  records commit together. Cold replay compares all current rows.
- Restore holds existing reservations and fences old workers. Advancing the
  workflow version does not clear a reconciliation hold. This reserves identity
  only; native capacity claims remain closed and no process is launched.
- Disposable launch and service proofs pass, including racing writers, scope
  denials, rollback, drift, cold restore and no SQLite creation. Schema upgrades
  through 14, combined legacy import/restore, process registry recovery, and
  59 storage/admission/structure/architecture tests pass.

### Native service construction and transitions — 2026-09-09

- The existing MissionService accepts an explicit PostgreSQL composition for
  its graph, process registry, reducer and effect queue. Notification channels
  are explicit; this adds no server/CLI backend switch or production activation.
- Actual service commands, cursors and public mission status use native
  authority. Transition timestamps and operator labels survive in Events;
  authenticated principals remain their provenance. Run bindings require an
  existing Run in the same project. Stale/read-only commands and failed journal
  writes leave the state, cursor and graph unchanged.
- Native admission refuses the old non-Graph compatibility grants. Admission
  persistence and full planning/approval/run/delivery integration remain open.
- The disposable service proof constructs real MissionService instances with
  no SQLite files or provider calls. The core native proof passes 22 checks;
  existing workflow/effect/structure/architecture checks pass, with focused
  admission regression coverage. Reproduce with tools/postgres_service_proof.py.

### Native process registry — 2026-09-09

- Schema 13 adds project- and host-bound process records with journaled
  status and idle samples. The native store reuses the existing idle rule.
- Registration requires an exact native Run/PID/path binding. Imported
  observations cannot activate handles. Restore fencing holds every existing
  process record for reconciliation and rejects old registry workers and Runs
  created before the fence. No process is probed or signalled by these stores.
- Disposable proofs cover racing registration, host/project isolation,
  append failures, fence rollback, write restrictions, exact cold replay and
  two-cluster restore. Schema upgrades, combined import and recovery proofs
  pass; 104 focused supervisor/storage/structure/architecture/checkpoint tests
  pass. Service construction and remaining command paths still need adoption.

### Startup quota hydration — 2026-09-09

- Engine-capacity hydration now streams only matching Events in bounded
  batches on both stores. It retains the existing newest-observation rule
  and ignores malformed historical observations.
- PostgreSQL cache identity includes its pool, workspace, principal and
  project, with membership checks even when returning cached data. A revoked
  principal cannot reuse a previously hydrated quota view.
- Quota Events and optional Run edges commit together. Hydration preserves
  a newer observation recorded while its snapshot was being read.
- Engine-health/graph tests pass (178 tests). The disposable service-read
  proof now also covers native hydration, scope separation, revocation and
  atomic Run binding. This removes one startup dependency; process registry,
  workflow startup and remaining service SQL still require adoption.

### Service mission reads — 2026-09-09

- The existing canonical mission-row helper now uses a named persistence
  operation. SQLite keeps its current state precedence and paging behavior;
  PostgreSQL supplies bounded project-scoped rows in a single snapshot.
- Native creation records explicit conversation/decision bindings and their
  graph edges atomically. Import retains the exact original bindings in its
  immutable baseline. Cold archive verification checks those fields; older
  records without them refuse service reads rather than infer authority.
- Added a project-bound graph interface used by the native effect queue and
  existing MissionQueries story/subgraph code. Project boundaries also apply
  inside its write transactions. Oversized traversals refuse explicitly.
- The mission story's merge-receipt lookup filters by run and effect before
  its limit, replacing a full Receipt scan while preserving existing output.
- Disposable proof exercises real mission-story and subgraph consumers,
  timestamp ties across pages, current workflow versions, exact navigation,
  project denial, reader write denial, missing legacy navigation and traversal
  bounds. Combined import and cold restore verify all five fixture Missions'
  navigation. Existing graph/history/collection/reducer/storage tests pass
  (171 tests), as do the native core proof and structure/architecture checks.
- Service startup and the remaining command/operational domains still need
  adoption. No PostgreSQL service activation or production cutover occurred.

### Shared effect worker — 2026-09-09

- Extracted the existing service's effect driver without changing SQLite
  dispatch behavior. A PostgreSQL adapter uses the same intent validation,
  heartbeat and callback loop, with native scoped claims and receipts.
- PostgreSQL now blocks later effects in a transition while an earlier one
  is claimed or ambiguous. Other transitions can progress. Database time
  controls renewal; an expired claim cannot renew, deliver or record failure.
- Delivery receipts and interrupted-outcome receipts commit with effect state
  and journal facts. Interrupted callbacks leave an ambiguous hold and an
  in-app attention receipt. Receipt-write failure rolls back; neither a
  restart nor a lease expiry authorizes repeating an external action.
- Disposable proof covers two workers, restart after persisted delivery,
  heartbeat renewal, wrong tokens, expiry during an action, intent mismatch,
  project isolation, callback failure and receipt-write rollback. Existing
  SQLite reducer/outbox/queue and storage tests pass (107 tests); combined
  domain import and cold restore still pass.
- This is worker persistence integration, not a complete service workflow.
  MissionService startup, queries, approval, admission and execution still
  require native domain adoption. No production backend was switched.

### First tranche — 2026-09-07

- Reconciled AOSV1-035 and classified the tables above against current DDL.
  Read-only live inventories confirmed graph tables, operational.db's three
  principal/push tables, and the separate idempotency ledger. This is a source
  and schema inventory, not proof that all these domains can be rebuilt.
- Added `python3 -m agentos.portfolio --database <graph.sqlite3> --days 7`.
  It uses one read transaction, current workflow state precedence, SQL-bounded
  active/attention detail pages, recorded merge receipts, and the existing
  usage normalizer. It neither opens a Graph writer nor intervenes in jobs.
  Exact checkout-path filters are not shared-team project identity or access
  control. Existing server endpoints have not been switched to these reads.
- Captured a disposable live backup with 62,440 nodes and 50,165 edges.
  Five report runs took 71.704, 54.483, 54.166, 55.957, and 56.206 ms
  (median 55.957 ms). This is a local snapshot measurement, not a live HTTP
  SLO or million-node qualification. The snapshot included 971 operational
  missions, 23 missions with recent merge receipts, and 40 attention candidates.
- Cost coverage was 7/34 recent runs (20.6%); observed cost was $36.867074.
  Total cost remains null because 27 runs were unpriced. Current attention
  candidates are not all active jobs; no automatic recovery was attempted.
- Added optional pinned Psycopg dependencies and the isolated PostgreSQL
  transfer/rehearsal commands. PostgreSQL 18.6 was installed alongside the
  existing linked version 16; no Homebrew database service was started.
- The PostgreSQL rehearsal verified healthy source chains and identical
  ordered-row checksums for all nodes, edges, and metadata. It proved refusal
  of an existing schema and full transaction rollback after an injected
  mid-import failure. Verification and copying use the same private source
  copy, preventing later caller-file changes from changing the verified input.
- Graph transfer hashes: nodes
  `4e4e8841732e1e44bc8347574a3b9cfa3097917465143ea0f6237d57ecd08740`;
  edges `c30c680d8b41a0556d75b622be8585cf51f4dd5d2aa996342c44381a2bab02d3`.
- Focused portfolio/transfer-format checks and the structure ratchet: 32 tests
  passed. Real PostgreSQL integration was exercised separately with the
  rehearsal command, not claimed from the pure transfer-format tests.

Reproduce a disposable PostgreSQL proof after installing the postgres extra:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[postgres]'
.venv/bin/python tools/postgres_rehearsal.py \
  --snapshot /absolute/path/to/closed-graph.sqlite3 \
  --postgres-bin /opt/homebrew/opt/postgresql@18/bin
```

The supplied snapshot must be closed, not the active WAL-backed database.
The runner creates a private socket-only cluster and removes it after stopping
it. An unsuccessful stop retains the directory rather than deleting live data.
The importer refuses existing schemas, unexpected graph columns, unhealthy
source chains, and PostgreSQL versions below 18. It copies no credentials and
does not produce a runnable service database.

**Still unfinished:** server/API adoption, stable identity and memberships,
commit journal, online projection rebuild, operational PostgreSQL stores,
incremental Graphmart/Parquet exports, artifact-store migration,
recovery qualification, and approved production cutover. No shared-team
readiness or full-plan completion is claimed by this tranche.

### Native PostgreSQL foundation — 2026-09-07

The opt-in `agentos.storage` package now provides explicit identity/catalog
bindings, a scoped connection pool, commit-ordered journal, immutable graph
appends, workflow transactions, fenced effects, durable job attempts, private
content-addressed bodies, and online mission-view generations.

The runtime role cannot own the schema, bypass RLS, change memberships, or
update/delete graph history. Scope is transaction-local. The trusted server
must resolve it from authenticated identity; custom PostgreSQL settings do
not protect against a compromised server with arbitrary SQL access. The
workflow store is not an approval endpoint and does not replace existing
Mission digest/base authorization. Catalog administration is still a separate
connection; its complete lifecycle/audit integration remains unfinished.

Commands serialize on the workspace journal head before taking domain row
locks. This establishes commit order and avoids mixed graph/workflow/job
lock-order deadlocks. The workspace head is a known throughput constraint,
not a claim of unlimited write scaling. Projection batches verify source
envelopes/hashes and commit data plus checkpoint together. Activation compares
the rebuilt view with current authority before its short writer barrier.
Readers get generation, applied/source positions, error, and minimum-position
satisfaction. Replay does not execute effects.

Native graph adoption preserves the original bytes and all hash dimensions.
It requires complete explicit node/edge project mappings, refuses an occupied
target, and records a content-addressed manifest and journal anchor. It does
not import the remaining operational ledgers or produce a runnable service.

Focused proofs on PostgreSQL 18.6:

- Thirteen core behavioral checks cover scoped/content-bound request retries,
  project/workspace denial, pool scope reset, atomic workflow/outbox rollback,
  concurrent commit order, rollback without position gaps, online rebuild,
  projector crash recovery, stale effects, durable job attempts, expired jobs,
  revocation, and complete journal/graph-chain verification.
- A separate logical backup/restore drill uses two disposable clusters. It
  preserves imported history and later appends, checks referenced artifact
  bytes, rejects missing artifacts, invalidates restored worker tokens, and
  refuses uncertain retries without recorded reconciliation.
- Five pure artifact/scope tests exercise corruption, missing bytes, symlinks,
  special files, private permissions, and strict identity/reference inputs.

Reproduce the real database proofs with the optional dependencies installed:

```sh
.venv/bin/python -B tools/postgres_core_proof.py \
  --postgres-bin /opt/homebrew/opt/postgresql@18/bin
.venv/bin/python -B tools/postgres_recovery_proof.py \
  --postgres-bin /opt/homebrew/opt/postgresql@18/bin
```

These are fixture-based local proofs. Off-host/PITR recovery was not exercised.
The running service at that checkpoint still used SQLite. No production
restart, admissions change, grant change, paid host, or cutover occurred.
Service/API adoption, all remaining operational stores and their import,
analytics exports, off-host/PITR recovery, and approved
cutover remain open. Stage C/D/F checkboxes remain partial.

### Incremental analytical exports — 2026-09-07

`agentos.storage.exports.export_project` now emits immutable per-project
Parquet deltas and linked manifests. Export uses its own one-connection
PostgreSQL pool and a bounded repeatable-read snapshot. It releases that
transaction before file conversion. Publishing a failed export does not
advance a checkpoint. Scope changes, changed permissions, divergent journal
history, damaged files, and parent-manifest mismatches refuse incremental use.
An explicit new full export starts a new chain after a permission change.

Only IDs and allowlisted analytical facts leave the source. Prompts, request
bodies, raw transcripts, principal credentials, and arbitrary payloads are not
part of this analytical format. This is a private export, not a public-sharing
or full evidence-pack API. Revocation cannot recall files already exported.

`agentos.storage.analytics.run_report` uses a separate process with no inherited
source credentials. Named DuckDB queries read only the verified Parquet files,
with one thread, a 256-MB engine memory limit, no spill space, disabled
extension autoload/install, and locked configuration. These are resource
controls and defense in depth, not an OS sandbox. Queries report current
states, Missions with linked merge receipts, evidence IDs, observed cost,
pricing coverage, and missing Run IDs. Missing pricing leaves total cost null.
Graphmart's usage normalizer and receipt/relationship definitions are reused.
The historical Graphmart builder and Pulse refresh are not switched yet.

The disposable PostgreSQL/DuckDB proof passed incremental and empty exports,
late linked usage, receipt evidence, reproducible historical reports,
conversion-crash cleanup, project denial, permission-change refusal, raw-body
exclusion, and file-corruption detection:

```sh
.venv/bin/python -m pip install -e '.[postgres,analytics]'
.venv/bin/python -B tools/postgres_analytics_proof.py \
  --postgres-bin /opt/homebrew/opt/postgresql@18/bin
```

Implementation references:
[DuckDB Parquet](https://duckdb.org/docs/current/data/parquet/overview) and
[DuckDB security controls](https://duckdb.org/docs/current/operations_manual/securing_duckdb/overview).
This implements the new export/report path, not full Graphmart/Pulse adoption
or production analytics qualification.

### API adoption, schema upgrade, and local load — 2026-09-07

The existing read-only portfolio now has the same resource envelope on
`/api/v1/portfolio` and `/api/agent/v1/portfolio`. Both retain their existing
identity checks. The bearer path accepts read-only principals. Invalid query
bounds return 400; failed source reads return 503/unavailable, not empty work.
The handler does not acquire a Graph write transaction or expose the database
path. Three disposable HTTP tests cover both paths, authentication, bounds,
read-only behavior, and unavailable recovery. Existing portfolio tests pass.
There is no consumer layout, Build-state mapping, or push change to render.
This remains the existing personal/private API boundary, not shared-team auth.

Schema version 2 adds exact verified provider/subject lookup, project-order
indexes, runtime schema checks, and an explicit schema-owner RLS policy.
The catalog can now run under a normal schema-owner role without superuser or
cluster-wide BYPASSRLS. The runtime still cannot inherit that role or change
memberships. A separate upgrade proof installs version 1, injects a version-2
failure, verifies complete rollback, retries successfully, and repeats the
installation. The core proof now has fourteen checks, including exact identity
binding and refusal of aliases that were never explicitly linked. Existing
bearer credentials and browser identities have not been moved to this store.

The current version-2 local storage probe used this Mac (10 logical CPUs,
32 GiB RAM), PostgreSQL 18.6, a private socket-only cluster, one million
synthetic historical nodes, 1,000 projects, 80% project skew, payloads up to
64 KiB, and a 1,000-edge hub. The database occupied 881,317,567 bytes after
the run. This is a synthetic storage fixture, not a runnable migrated service.

| Measured workload, 60 seconds | Result |
| --- | --- |
| Bounded graph reads | 6,000; 100.005/sec; no errors |
| Workflow-create transactions | 1,500; 25.001/sec; no errors |
| Read latency, p95 / p99 | 11.781 / 12.727 ms |
| Command latency, p95 / p99 | 5.449 / 6.519 ms |
| Separate simultaneous-call burst | 100 calls; no errors; slowest 145.725 ms |
| Pool bound | 20 PostgreSQL connections |
| Post-load graph integrity | Healthy |

The scheduled phase allowed 100 client workers; that alone does not prove 100
simultaneous sessions. The separate barrier-start burst checks 100 simultaneous
storage calls. None of this is the specified separate-host 30-minute run,
10-million-node qualification, production latency, or model/autonomy trial.
The probe refuses insufficient disk headroom and removes only its own stopped
fixture cluster. No paid resources or live database were used.

Reproduce:

```sh
.venv/bin/python -B tools/postgres_schema_proof.py \
  --postgres-bin /opt/homebrew/opt/postgresql@18/bin
.venv/bin/python -B tools/postgres_load_proof.py \
  --postgres-bin /opt/homebrew/opt/postgresql@18/bin --nodes 1000000 --seconds 60
```

Remaining migration work is still material: service-wide domain-store adoption
(including planning metadata, queue/admission, process, security, notification,
and provider ledgers), explicit operational/identity import and comparison,
complete catalog/lifecycle audit facts, Graphmart/Pulse adoption, off-host/PITR
recovery and the separately approved cutover.

### Queue lifecycle preparation — 2026-09-07

The running-code path for queue entry/exit now commits its operational row
and an immutable lifecycle Event together. Duplicate entry/exit calls add no
events. Re-entry preserves the interval count; departure preserves the prior
entry time in history. Notifications retain their existing interval keys and
behavior. No admission rule, launch permission, or retry policy changes.

`agentos.queue_history.replay` reconstructs recorded queue rows. `comparison`
separates uncovered legacy rows from projection drift. The explicit `baseline`
migration action verifies graph integrity and records only uncovered rows;
it refuses to bless a mismatch against already-recorded history. The baseline
was tested only on disposable fixtures, not invoked against production.
The queue table remains retained authority until all legacy rows are covered
and compared. It was not added prematurely to the live replacement-table set.

Seven queue-history checks plus the existing admission/controller checks
passed (76 tests). They cover atomic rollback, repeat calls, two concurrent
SQLite connections, legacy waiting-time preservation, drift refusal, malformed
history, and unchanged one-notification-per-interval behavior.

Schema version 3 adds the native `QueueStore`. It commits typed queue rows,
graph facts, journal positions, and content-bound request results together.
Entry requires a current approved Mission and an expected queue version;
stale departures fail. Retrying an acknowledged entry after departure returns
the old acknowledgment without opening another interval. Cold recovery now
compares queue replay as well as graph/journal integrity and artifact bytes.
The real PostgreSQL proof covers failed-write rollback, repeat requests, stale
versions, reader denial, exact interval replay, and deliberate row drift.
The schema proof covers atomic upgrades from versions 1 and 2 to 3, failed
upgrade rollback, and a normal schema-owner role without superuser/BYPASSRLS.
Native service adoption and final operational import remain open. No live
queue baseline, production restart, or database switch was performed.

### Catalog lifecycle history — 2026-09-07

Schema version 4 permits administration-only catalog facts in the same
commit-ordered workspace journal. They have no invented project or end-user
principal. Each records the actual database session role, exact catalog key,
and prior/current row. Workspace, person, verified subject, project, host,
checkout, membership changes, removal, and revocation through `IdentityAdmin`
commit their facts with their mutations. Failure to write the fact rolls back
the grant or revocation. Repeat identical changes add no new facts.

Runtime RLS denies reading or inserting these null-project facts. They do not
appear in project analytics exports. No credentials are stored in the catalog
history. The database role identifies administration, not the human behind
it; migration SQL remains trusted and can still tamper with stored data.
Cold recovery compares catalog history with current rows. An explicit
baseline covers untouched pre-history rows without changing their identities,
memberships, or revocations, and refuses drift against recorded history.

The disposable catalog proof covers atomic grant/revocation rollback, runtime
read/forgery denial, membership removal, cold replay, drift refusal and legacy
baseline preservation. Schema upgrade, graph import/restore, and analytical
exports are rechecked with catalog entries in the shared journal. This does
not migrate existing browser/bearer credentials or activate multi-user service
identity. Those remain part of service adoption and approved cutover.

### Planning ledger and evidence — 2026-09-07

Schema version 5 fills out native job metadata: acceptance time, explicit
association, dismissal time, observed checkout revisions, per-attempt effort,
retry kind/reason, result/error bodies and transcript snapshots. New bodies
use private content-addressed storage. A transcript pointer is a durable byte
snapshot, not a path that assumes a particular host still exists.

The selected attempt is now the single status authority. The migration checks
the old redundant status before removing it; disagreement refuses the upgrade.
A deferred foreign key prevents a job from committing a nonexistent selected
attempt. Composite keys prevent an attempt from belonging to another project.
The current-job view invokes the caller's underlying RLS permissions.

Native job changes record exact job/selected-attempt facts with their journal
position. Cold recovery compares current jobs and all attempts, including
timestamps and retained metadata, and verifies historical artifact references.
Replacing a transcript snapshot does not remove the old evidence requirement.
Rows predating complete job history remain explicitly uncovered, not silently
declared rebuildable. Their verified import/baseline is still required.

`JobDetails` records snapshots and already-observed Git refreshes only under a
live worker token. It never runs Git or launches providers. Dismissal retains
the existing permanent-invalid-failure rule. Command retries return the prior
acknowledgment; stale/cross-project workers cannot change a new attempt.
The disposable proof covers journal-write rollback, metadata preservation,
stale tokens, content-bound retries, missing replaced evidence, drift, and
selected-attempt constraints. Service runner adoption, the legacy retry ledger
and host stream import, and runnable operational migration remain unfinished.

### Conversation navigation and exact roots — 2026-09-07

The SQLite planner-adoption path now commits the conversation association,
Mission adoption, and a linked lifecycle Event in one graph transaction. It
requires an asserted proposal link for a Mission binding. Cold comparison and
an explicit legacy baseline preserve existing navigation rows; a legacy
baseline reports an unknown revision as null instead of inventing one.
Neither conversation nor queue tables are silently discarded as projections.

Root lookup no longer returns an intermediate node after 256 revisions. It
reads scalar IDs/types, ignores derived supersession links, rejects ambiguous
or cyclic lineage, and returns an explicit limit error beyond its bound.
SQLite and native PostgreSQL proofs cover a 300-revision conversation.

Schema version 6 adds the native versioned conversation store, using a bounded
recursive query rather than a database round trip for every revision. Scoped
graph foreign keys and same-project Conversation lineage keep a root from
changing when a reader's memberships change. Graph import refuses a mapping
that would split one Conversation lineage across projects. Native binding is
navigation only; it does not approve or adopt a Mission into execution.
Its facts, row, and request acknowledgment commit together. Cold recovery
compares these bindings alongside the other native stores. Existing reply
fixtures pass; no real provider, production baseline or restart was used.

### Principal-scoped request replay — 2026-09-07

The current Agent API still used one global idempotency-key namespace. It now
binds each new reservation to the authenticated principal before dispatch,
including push registration. The caller's `actor` field cannot choose that
namespace. Completion must match principal, key, route, body and server
instance. Different principals can use the same key independently; one cannot
complete or replay another principal's reservation.

Existing unscoped rows are preserved unchanged. They do not contain enough
evidence to assign a principal, so an old key returns an explicit ambiguous
result without disclosing its response or executing it again. This is a
source-preparation change, not a PostgreSQL credential migration or a claim
that all HTTP mutations now share one database transaction. The crash window
between an external mutation and response recording remains honest ambiguity.

### Native HTTP replay and ledger migration — 2026-09-07

Schema version 7 adds a principal/workspace-scoped PostgreSQL replay ledger.
The existing HTTP handler accepts this store through explicit construction;
normal service startup remains SQLite. A disposable handler proof exercises
real authentication and request handling with mocked domain mutations. It
proves two authenticated principals get separate responses under the same key,
body-supplied actors cannot select identity, and revoked credentials cannot
replay. This is not a live HTTP or complete native-service qualification.

The importer copies a closed SQLite ledger into a private snapshot, requires
exact pre-enrolled subject mappings, and preserves every original row in an
administration-only archive. Completed response text is unchanged. Pending
records become ambiguous, retaining the original evidence. Unowned legacy
keys cannot disclose their responses or execute again. Unknown tables/columns,
missing or aliased identities, and occupied targets refuse; an interrupted
comparison rolls back the whole import. There is no inferred account linking.

Real PostgreSQL proofs cover eight concurrent server-instance contenders with
one reservation, waiting followers, stale-instance completion denial, scoped
RLS, archive read/delete denial, source/target drift, and version 7 upgrade
rollback. A two-cluster logical restore retains imported exact responses and
does not reexecute an interrupted request. Request response data is not copied
into graph facts or analytical exports. This ledger is protected operational
authority, not a rebuildable graph projection.

Remaining: migrate credential/device authority and the other operational
domains, wire the full service, verify recovery, and
perform the separately approved cutover. No production restart or database
switch was performed.

### Native in-attempt recovery ledger — 2026-09-07

Schema version 8 records consumed planning-recovery slots separately from new
job attempts. Each reservation keeps its original attempt, retry class,
trigger artifact, time, and source position. The same transaction records the
job-version change and full recovery fact. Runtime roles cannot update or
delete these slots. Cold comparison detects missing or changed records and
restore verifies the trigger bytes.

Reservations require the current worker's live token. The trusted runner
supplies its existing per-class limit; storage does not invent recovery policy
or perform the recovery. A repeated key returns false, not another permission
to run. Lost responses consume a slot. Changed request content conflicts.
Limits apply across attempts, so retrying the job cannot reset the budget.
Concurrent contenders serialize on the existing journal head, not a new lock
service. Job-attempt and recovery reads now have bounded continuation pages.

Disposable proofs cover concurrent budget contention, journal rollback, stale
workers, cross-project denial, immutable runtime rows, cold-replay drift,
paging, and retention across a two-cluster logical restore followed by a new
attempt. No recovery command, Git operation, model, or live worker was run.
Importing the existing SQLite planning-job/attempt/retry ledgers and adopting
the native store in the service runner remain unfinished.

### Planning-ledger import and real-data rehearsal — 2026-09-07

The planning importer now adopts closed SQLite jobs, attempts, and in-attempt
retry records into an empty native job domain. It requires complete explicit
job-to-project mappings and an inventory of current transcript pointers. It
preserves original row values, including original JSON text, in private
content-addressed archives. Separate import facts establish the new journal
baseline; they do not pretend historical execution happened at import time.
Legacy retry IDs remain in the archive and map deterministically to native
IDs. Their consumed budgets survive subsequent native attempts.

Running source attempts become `worker_outcome_unknown` errors with their
original status retained in the archive. They require reconciliation, not
automatic restart. Missing mappings, unrecognized schemas, orphan retries,
invalid attempt history, unaccounted current streams, and occupied targets
refuse. A failed comparison rolls back all database writes. Transcript paths
are never followed by the importer: callers supply bytes or explicit inventory
evidence of unavailable bytes.

This distinction matters on the actual host. Jobs allocate transcript paths
before execution. Of 699 current pointers, 16 lacked a regular file; the
affected jobs included pre-dispatch failures and completed jobs. That does
not establish whether each file never existed or was later lost. Missingness
is retained explicitly, not replaced with an empty transcript. Restore
reports database/history consistency separately from known unavailable
legacy streams; it does not claim complete historical transcript coverage.

A closed, read-only backup of the live graph contained 699 jobs, 755 attempts,
and 2 retry records. The disposable rehearsal staged 738 available transcripts
and recorded 17 unavailable transcripts across all attempts. It imported and
verified rows, archives, available bytes, and cold history in 3.968 seconds.
The rehearsal used one explicitly synthetic project partition, so it does not
qualify production project mappings or multi-project migration. No live jobs,
credentials, policies, or database rows were changed. The PostgreSQL fixture
and staged bodies were stopped/removed after proof. The private SQLite copy
was also removed; the source database and transcript files were left intact.

Reproduce against a closed snapshot with `tools/postgres_job_snapshot_proof.py`
using `--snapshot`, `--artifact-root`, and `--postgres-bin`. The runner accepts
only conventional job transcript names under the approved artifact root,
stages bounded regular files, and rejects bytes that change during capture.
It never opens an existing PostgreSQL cluster or starts providers.

Still unfinished: actual production identity/project mappings, remaining
operational domains and full service adoption, historical analytics adoption,
off-host/PITR qualification and the approved production cutover.

### Queue-ledger import — 2026-09-08

`agentos.storage.queue_import.import_queue` now adopts a closed SQLite queue
ledger into an empty PostgreSQL queue domain. It requires an administration
connection, explicit project mappings, project write access, and existing
native Missions whose graph digests match the source. It changes no Mission
state and creates no admission, launch, notification, or effect intent.

The importer preserves each interval count and waiting instant, including
departed rows. Private content-addressed archives retain the original row and
timestamp spelling. Native timestamps use UTC without losing microseconds;
ambiguous or higher-precision timestamps refuse rather than silently changing
the wait. Journal baselines identify adoption now, not a historical re-entry.
Uncovered legacy history stays explicit. Source lifecycle drift, unknown
columns, missing/extra mappings, mismatched Missions, and occupied targets
refuse. The source snapshot is unchanged. Database rows and journal baselines
commit together; failed imports can leave only unreferenced staged blobs,
subject to the existing delayed-cleanup rule.

The disposable PostgreSQL proof covers two projects, reader/runtime-role
denials, concurrent import with one winner, rollback after failed comparison,
unchanged workflow/effects, and native re-entry continuing interval 9 as 10.
A second fresh cluster restores the logical backup and source archives; cold
comparison matches, and missing or corrupt archives refuse recovery. Existing
queue lifecycle tests and focused timestamp checks also pass. No new test
module was added; both changed/used test modules are already in the gate map.

Reproduce with the optional PostgreSQL dependencies installed:

```sh
.venv/bin/python -B tools/postgres_queue_import_proof.py \
  --postgres-bin /opt/homebrew/opt/postgresql@18/bin
```

This completes the queue-import slice, not runnable service migration. It
assumes Mission/workflow adoption has already established the target rows.
Full operational import, service adoption, production project mappings,
off-host/PITR qualification, and the separately approved cutover remain open.
No live baseline, production database import, or database switch was performed.

### Mission/workflow and effect-ledger import — 2026-09-08

`agentos.storage.workflow_import.import_workflows` now imports the three linked
legacy ledgers: Missions, versioned workflow state, and workflow effect rows.
It requires an administration connection, explicit project mappings, empty
native Mission/effect domains, and a graph already imported from the same
closed snapshot. Existing graph replay rules must agree with source workflow
and receipt facts. Unknown columns, missing history, source drift, changed
graph snapshots, and project mismatches refuse instead of inventing initial
states or accepting altered authority.

Mission state, version, run binding, blocked reason, and update time survive.
Private content-addressed archives preserve exact source rows, including
navigation bindings, original timestamps, effect IDs, claim generations,
retry/backoff metadata, and receipt references. Adoption creates explicit
baselines at the existing workflow version; subsequent commands continue at
the next version. Portfolio rebuild and analytical exports recognize those
baselines without treating adoption as historical execution.

Delivered and failed effects retain their outcomes and receipt references.
Every unfinished effect, including an unclaimed pending intent, becomes
`ambiguous`. Old claims and leases grant no native authority; no imported
effect is dispatchable. Retry scheduling remains retained evidence until a
separate reconciliation/service-adoption path can honor it. Import does not
stop or fence a running SQLite worker: actual cutover still requires stopping
old writers and reconciling external outcomes in the approved window.

The disposable PostgreSQL proof covers five Mission states across two projects,
four delivered/failed/claimed/pending effects, exact archives, scope and
schema denials, history and target drift, concurrent import with one winner,
transaction rollback, queue import using the adopted Missions, projection
rebuild, a later versioned command, and two-cluster logical restore. Missing
or corrupt source archives refuse recovery. Existing core, recovery, and
analytics proofs plus focused unit/structure checks pass. No new unittest
module was added; affected tests remain in their existing gate registrations.

Reproduce with the optional PostgreSQL dependencies installed:

```sh
.venv/bin/python -B tools/postgres_workflow_import_proof.py \
  --postgres-bin /opt/homebrew/opt/postgresql@18/bin
```

This completes workflow-ledger adoption, not a runnable migrated service or a
real-data migration qualification. Full service integration, remaining domain
imports, production identity/project mappings, external-effect reconciliation,
off-host/PITR qualification and approved cutover remain open.
Production continues to use SQLite; no live import or restart was performed.

### Protected credential preservation — 2026-09-09

Schema version 21 retains exact `agent_principals` rows in an administration-only
PostgreSQL table. Hashes, scopes, expiry, rotation, revocation, and historical
owner markers survive; an absent old owner column stays absent. Complete explicit
mappings must point to pre-enrolled `legacy-agent-api` identities with matching
subjects. Import changes no catalog identity, membership, or authentication state.
The history table prohibits credential activation.

Credential rows and journal digest attestations commit in the same transaction.
Credential values never enter the general blob store or journal bodies. Runtime
roles cannot read the table or its journal events. Analytics explicitly excludes
credential events, in addition to its existing role and field restrictions.
This addresses Claude's bounded review of archive access and rollback residue.

The domain joins the combined frozen-source import and administrative recovery.
Disposable proofs cover missing and conflicting mappings, access denial, exact
historical values, empty and old schemas, concurrent adoption, rollback, absence
of credential values in blobs and exports, modified or missing protected rows,
and cold restore. Schema upgrades include atomic version-20-to-21 rollback.
Reproduce with `tools/postgres_credential_proof.py`,
`tools/postgres_migration_proof.py`, and `tools/postgres_schema_proof.py`.

This completes credential-history preservation. Native authentication, device
authority, remaining service paths, full-data and recovery qualification, and
separately approved cutover remain open. Production remains SQLite.

### Protected device and notification history — 2026-09-09

Schema version 22 retains `notification_action_capabilities`, `connector_devices`,
`connector_pairing_challenges`, `push_devices`, and `push_send_state` in protected
PostgreSQL history. Exact fields retain expiry, consumption, revocation, pairing
results, and raw delivery summaries. Absent tables remain distinguishable from
empty tables. Legacy references remain historical references; this import does
not validate or infer a current device, person, project membership, or grant.

Like credential preservation, rows commit atomically with digest attestations.
Tokens and pairing challenges stay out of blobs, journal bodies and analytics.
Runtime roles have no table access, and activation is prohibited. History is
never a source for re-registration, pairing, notification sends or action replay.
Before any cutover, still-valid legacy capabilities and device registrations
require explicit reconciliation, with revocation/rotation or re-registration
where needed. Preservation itself performs none of those operations.

The combined import includes this domain only when explicitly selected. Proofs
cover exact source values, both credential/security import orders, one concurrent
winner, partial-scope and runtime denial, rollback, absent/empty inventories,
same-source graph binding, unsupported values/schema refusal and cold restore.
Reproduce with `tools/postgres_security_proof.py`, the combined migration proof,
and the version-1-to-22 schema proof. Claude reviewed the safety boundary; the
shared private-import check uses exact journal kinds to avoid order coupling.

A read-only temporary copy of local `operational.db` passed source-type validation
on 2026-09-09: one push registration and one push summary, with text values only.
The other three tables were absent. No values were logged; the copy was deleted.
This check does not qualify unseen schemas or BLOB-valued historical fields;
unsupported values refuse import without dropping or rewriting them.

Native device/action runtime paths, remaining service adoption, external-outcome
reconciliation and full rehearsal remain unfinished. No live import, credential
activation, notification, service restart or cutover occurred.

### Native overdue and Decision reminder warnings — 2026-09-09

The native service warning path now writes one digest member per current
warning episode. Advisory display states such as `OVERDUE_VERIFYING` retain a
separate `warning_binding` to the actual mission state and run, queue interval,
or open Decision. The existing digest selector checks that binding before a
native warning can be delivered. Leaving/reentering the queue, changing run or
state, answering or superseding a Decision, and recovery fencing all remove
stale eligibility without deleting history or changing workflow state.

Warning receipt and target edge commit atomically under the existing workspace
lock. Concurrent repeats do not enqueue duplicates. Ordinary terminal
notifications still require their workflow-effect claim; this advisory path
accepts only the named overdue/reminder states and revalidates their source.
State notification payload construction is shared, preserving ordinary and
legacy notification fields. The SQLite warning selector remains unchanged.

Disposable proof covers concurrent enqueue, reader denial, queue-interval
replacement, running-to-verifying changes, Decision answers, one actual mock
digest delivery, no repeat delivery and stale-worker refusal. Native warning
eligibility now follows the underlying source state rather than comparing a
synthetic display label to `missions.state`. This does not complete the full
watchdog loop: its collection reads, learned planning-schema recovery and
startup reconciliation still need native integration and qualification.

### Native engine-health and immediate notifications — 2026-09-09

Native non-Decision `Notifier.notify` now claims one immediate notification per
target and channel. Its receipt and target edge commit together, and shared
dispatch/outcome checks bind the immutable target digest and recovery epoch.
Concurrent calls, service reconstruction, delayed worker fencing and an
uncertain prior attempt cannot produce another automatic send.

The service's native canary-episode selector uses scoped queries for the latest
observation, last pass and first subsequent failure. It preserves the existing
policy: first-observed authentication failures page immediately; other initial
failures do not page until a healthy-to-unhealthy episode exists. Alert creation
revalidates that episode under the commit lock and retains one `engine.unhealthy`
Event. A recovered or replaced episode cannot create a stale alert. The same
sanitized copy and remediation builder serves both backends.

The disposable notification proof covers concurrent episode alerts, healthy
recovery, first-observed auth failures, redacted errors, reader denial, generic
attempt/edge rollback, reconstruction and delayed-send recovery fencing. It
invokes no real canary or notification provider. Engine-health and notification
regressions pass; the structure gate passes after moving native completion
binding into the storage helper without raising a ceiling. Terminal workflow
effect results now report the actual existing `single_attempt` provider policy.

Native overdue/reminder warnings and the complete watchdog loop remain
unfinished, along with planning-schema recovery, restart reconciliation,
device/security runtime and full migration qualification. Inspection also found
that legacy warning receipts use synthetic states such as `OVERDUE_VERIFYING`
while the digest selector compares them to actual mission states; the existing
tests assert warning enqueue, not delivery. That adjacent legacy behavior has
not been changed by this component.

### Native scheduled Decision delivery — 2026-09-09

Native `flush_due_digests` now handles due Decision schedules before routine
digests. Scoped SQL excludes historical single and batch resolutions before
the 1000-schedule bound. A transaction revalidates each due Decision, suppresses
answered/superseded or missing targets, and uses the existing mission-approval
classifier to group open approvals by their recorded creator and channel.
The classifier reads one transaction through bounded project traversals. Shared
batch builders preserve stable episode/member identities and Review-only
notification controls; batching grants no action authority.

Only the next provider effort is claimed before synchronous I/O. A failed or
interrupted call cannot consume the next unattempted schedule. Concurrent ticks
cannot claim the same single or group twice. Native single and grouped sends
use the same epoch-fenced dispatch boundary as routine digests; outcomes bind
the exact channel, Decision/schedule or batch members and immutable attempt.
Background provider work remains outside transactions. Fire-time eligibility
is checked when the attempt is claimed; recovery fencing prevents delayed
background calls from using an old epoch.

The disposable digest proof covers public hold-down scheduling and firing,
answer suppression, grouping, concurrent flushes, attempt/edge rollback,
ambiguous batch completion, duplicate outcomes, interrupted singles leaving
later work unclaimed, delayed worker fencing, and cold restore without repeat
delivery. All sends are mock calls. The 186 focused notification, storage,
structure and architecture checks pass. This removes the temporary refusal for
unresolved native schedules. Real device/channel configuration and security
runtime, generic/warning enqueue, watchdog/startup reconciliation and broader
migration qualification remain unfinished. Production still uses SQLite.

### Native Decision notification enqueue — 2026-09-09

`Notifier.notify(Decision)` now routes a native Decision into the existing
hold-down schedule or routine digest. Shared builders preserve receipt fields,
semantic payloads and configured channel preference. A scoped transaction
checks the Decision binding, existing receipt edges, recovery epoch, recent
acknowledgments and rolling push budget, then commits the receipt and its edge
together. Concurrent enqueues of one Decision create one receipt; concurrent
distinct Decisions cannot each observe and spend the same last budget slot.

Targeted queries retain the existing distinct-Decision budget accounting across
schedules, single attempts/results, suppression and approval batches. Old
attempts expire from the budget by their recorded times. Recent matching-title
acknowledgments route to the digest without losing the Decision in-product.
FYI count-triggered digest flushing uses the native durable send path.

The disposable digest proof now includes concurrent Decision routing, reader
denial, receipt/edge rollback, hold-down timestamps, budget overflow and expiry,
acknowledgment routing, FYI mock delivery and stale-worker refusal. Its cold
restore includes the retained schedules. The 186 focused checks pass. Actual
scheduled single and grouped approval delivery remains unported; native flush
still reports unresolved schedules explicitly. No production activation.

### Native routine digest delivery — 2026-09-09

`Notifier.flush_due_digests` can deliver routine digests from a native project.
Scoped SQL applies historical attempt/backoff exclusions, current mission and
decision checks, and latest-per-mission selection before returning members.
More than 1000 active members refuses explicitly; unrelated receipts cannot
truncate pending work or hide evidence that a member was already attempted.
This is a bounded-result query, not large-data latency qualification.

The workspace commit lock makes selection and attempt creation atomic across
notifiers. Shared rendering and provider code retain existing digest content,
channel selection, thresholds and single-attempt semantics. A separate atomic
dispatch fact precedes I/O. Duplicate dispatches refuse; provider calls run
outside database transactions. Outcomes are bound to their attempt and channel,
and concurrent callbacks retain one result, including `ok: null`. A 429 records
its observed retry header without scheduling another send.

Notifier construction binds the current recovery epoch. Recovery fencing stops
old notifiers, delayed sends and stale outcome writes. Old workers must still
be stopped before recovery fencing; a database check cannot revoke an external
call that already started. An attempt abandoned before I/O stays unresolved
and is not automatically retried after restart or cold restore.

The disposable `tools/postgres_digest_proof.py` exercises the public workflow
enqueue/flush path, concurrent flushes and outcomes, permission and project
boundaries, attempt rollback, ambiguous/429/interrupted delivery, background
completion, stale epochs, legacy pending selection beyond 1000 unrelated
receipts, overflow refusal, and cold restore without replay. All provider calls
are mocks. No production database, token, provider, restart or cutover is used.
The 186 focused notification/storage/structure/architecture checks pass.

Scheduled Decision pushes remain unported: the native flush explicitly refuses
unresolved schedules instead of silently skipping them. Real channel/device
runtime adoption, warning enqueue, watchdog/startup reconciliation and the
remaining service/API and migration qualification work remain incomplete.

### Native workflow notification enqueue — 2026-09-09

Terminal workflow callbacks can now enqueue per-channel notifications on
PostgreSQL. The source workflow effect supplies the stable transition identity
and live claim. The enqueue validates the Mission, effect, state, token and claim
version before appending the Receipt and `receipt_of` edge in one transaction.
The existing workspace commit lock serializes duplicate checks with writes.
Repeated callbacks create no duplicate receipt, including after local effect
completion. Expired, fenced and mismatched claims cannot add new notifications.

The shared notification payload and SQLite behavior stay unchanged. The native
callback bypasses SQLite transition-token counting and the global Receipt ledger.
The receipt states that it is queued; enqueue performs no provider I/O. Calls
without a workflow claim still refuse on the native backend. Native watchdog
warnings, scheduled decision pushes, digest claims and provider-outcome recording
remain separate unfinished work; native channels are not enabled in production.

`tools/postgres_notification_proof.py` covers the real notifier and terminal
callback, concurrent enqueue, reader/private-project denial, wrong state/token/
version, expired and recovery-fenced claims, receipt-edge rollback and cold
restore. It forbids provider calls. The 186 focused notification, workflow-effect,
storage and structure checks passed without changing a complexity ceiling.

### Admission and launch ledger preservation — 2026-09-08

Schema version 12 adds inactive admission holds for launch reservations, launch
claims, readiness state and claim-evidence links. The combined importer adopts
all four SQLite tables in the same transaction as the other supported domains.
Every source row survives in a private content-addressed archive, including
owner strings, reservation versions, reserved Run IDs, original timestamps,
placement, path JSON, fingerprints and resolved/released markers.

Admission evidence is checked with the existing canonical fingerprint function.
The latest recorded assessment must agree with its readiness row. Slot evidence
must match its claim ID, Mission, engine, host, repository and stored fingerprint.
Recorded evidence without its ledger link, orphan links and contradictory
bindings refuse import. A claim that never recorded evidence remains explicitly
uncovered. Reserved Runs not yet in the graph remain missing; existing Runs must
belong to the same Mission and project. Best-of-N claim tokens retain their exact
source identity while using the existing parent-Mission mapping rule. Reservation
versions cannot exceed the adopted workflow version.

Runtime reads are project-scoped and bounded. They expose retained IDs and
evidence pointers, not old owner tokens or executable claims. Every row remains
`reconciliation_required`, enforced by the schema and read-only grants. Import
neither grants a launch slot nor fences a still-running SQLite worker. Live
reconciliation and admission-store adoption remain unfinished at this import boundary.

Admission reconciliation (2026-09-12) is an explicit administrator operation in
`agentos.storage.admission_reconciliation`. It takes `--config`,
`--admin-dsn-file`, and `--observation`; the default plans decisions and `--apply`
commits them. It never runs at startup and creates no automatic backup.
The content-addressed observation records proof that legacy writers are fenced
and lists separately observed stopped Runs. Terminal Mission state alone cannot
retire a hold for an unconfirmed Run. Missing Missions are integrity errors.
Live Missions require a current native process/Run binding; adoption creates one
non-executable capacity claim per Mission, with no dispatch token. Unbound live
work stays held. Every retired or adopted hold retains its source archive and
gets a journal decision, replayed by recovery verification. Repeated application
does not repeat decisions. The readiness response separately reports
`missions_dispatchable` and its storage refusal reason; service activation health
remains separate so the repaired service can start before operator reconciliation.

The generated combined fixture covers ten rows across two projects, resolved
and unresolved reservations, a released claim, a Best-of-N claim without evidence,
and reserved Runs with and without graph records. It proves exact archives,
fingerprint/readiness/placement/schema/version denials, scope isolation, bounded
pages, runtime write denial, inactive-state enforcement, atomic rollback,
concurrent import exclusion, cold drift detection and equal two-cluster restore.
Missing or corrupt archives and a repeated empty import refuse. Schema-upgrade
proof reaches version 12 and confirms a failed upgrade leaves version 11 intact.

Reproduce with the existing disposable `tools/postgres_migration_proof.py` and
`tools/postgres_schema_proof.py` runners. Security/device domains, cached external
observations and bookkeeping, service adoption and reconciliation, production
mappings and full-data rehearsal, artifact capture, and off-host/PITR
qualification, and separately approved cutover remain open. SQLite remains live
authority; no production import, launch, restart or database switch occurred.

### Conversation navigation import — 2026-09-08

`agentos.storage.conversation_import.import_conversations` now adopts the
closed SQLite conversation ledger after graph import from the same snapshot.
It requires an administration connection, complete explicit root-to-project
mappings, project write access, and an empty native conversation domain.
Root lineage, proposal links, and the latest recorded binding's causal link
must agree with the imported graph and its project mappings. Schema drift,
source/history disagreement, and a different graph snapshot refuse.

Each source row and its latest recorded binding evidence are retained in a
private content-addressed archive. Original timestamp text survives there;
native rows preserve the same instant and microseconds. A recorded revision
is kept even when the graph contains newer revisions. Legacy rows without a
recorded revision remain null; a proposal link proves the Mission association
but is not treated as proof of which revision was current. Previously cleared
Mission links remain cleared. Reports distinguish uncovered legacy rows from
covered baselines whose revision is still unknown.

The new journal entries are adoption baselines, with the known legacy revision
recorded separately from the act of adoption. Native binding versions begin
at zero because the source ledger has no version field. Later bindings and
request retries use the existing versioned store. No Mission/workflow row,
approval, queue entry, or effect is created by conversation import.

The disposable PostgreSQL proof imports four conversations across two projects,
including 301 revisions, a legacy association, a covered unknown revision, and
a cleared Mission link. It proves exact archives, unchanged source bytes,
schema/history/scope denials, concurrent import with one winner, atomic
rollback, later binding and retry, row-drift detection, and two-cluster logical
restore. Missing or corrupt archives still refuse recovery after a newer
binding replaces the imported one. Forty focused unit/structure checks and
the existing native conversation, workflow-import, and recovery proofs pass.
No new unittest module was added.

Reproduce with:

```sh
.venv/bin/python -B tools/postgres_conversation_import_proof.py \
  --postgres-bin /opt/homebrew/opt/postgresql@18/bin
```

The running service remains on SQLite. Full service adoption, the remaining
operational/security/provider domains, production identity/project mappings,
real-data verification, off-host/PITR recovery, and the separately
approved cutover remain unfinished. No live import or restart was performed.

### Combined atomic migration rehearsal — 2026-09-08

`agentos.storage.migration.import_snapshot` now composes the graph, workflow,
conversation, queue, and planning-job importers in one transaction. It freezes
one closed SQLite source before copying any domain. Existing per-domain schema,
history, mapping, and scope checks remain authoritative. A final recovery check
runs before commit; failure at any stage rolls back all native rows, journal
entries, and heads together. Content-addressed evidence staged before failure
may remain unreferenced, following the existing blob retention contract.

The coordinator requires an idle administration connection, a prepared identity
catalog, and explicit mappings for every supported domain. It reports the frozen
snapshot digest, each domain's preservation and missingness results, and every
unimported table name without reading those tables' values. Unsupported domains
are not adopted, and the result always says that migration and service cutover
are incomplete. Old writers are not fenced and external outcomes are not
reconciled by importing data.

The combined disposable fixture contains five Missions, four workflow effects,
two conversation bindings, one queue interval, and two planning jobs with three
attempts and one consumed recovery budget. Across two projects it proves scope
and mapping denials, rollback after each domain and the final comparison, no
committed references after failure, source mutation isolation, one concurrent
import winner, inert imported effects, honest missing transcript coverage,
scoped portfolio rebuild, and equal two-cluster logical restore. Missing or
corrupt source archives from each operational domain refuse recovery. Existing
fixture builders supply the source semantics; no provider or live database is
connected.

Reproduce with the optional PostgreSQL dependencies installed:

```sh
.venv/bin/python -B tools/postgres_migration_proof.py \
  --postgres-bin /opt/homebrew/opt/postgresql@18/bin
```

This qualifies composition of the implemented importers on generated data.
Remaining operational/security/provider domains, service integration, real-data
verification, production identity/project mappings, off-host/PITR
recovery, and approved cutover remain open. The running service stays on SQLite.

### GitHub deferral preservation — 2026-09-08

Schema version 9 adds a project-scoped retained-hold table. The administration
importer requires explicit mappings for each Run/stage pair, a graph imported
from the same closed snapshot, and adopted Missions. Run provenance must name
the mapped Mission. Wrong project or Mission bindings, unknown columns, invalid
rows, occupied targets, and missing graph prerequisites refuse. A completion
receipt also prevents repeating an empty import.

Retry epochs, stage text (including unsupported stages), and delegation text
remain exact. Every source row is archived, including its old claim timestamp.
The native row has no claim or lease field and must remain in
`reconciliation_required` status. Runtime grants allow only scoped reads through
bounded pagination; no claim, update, delete, notification, or GitHub dispatch
path is added. This preserves durable intent without carrying an old worker's
authority across migration. Reconciliation and service adoption remain separate
unfinished work.

The combined importer now adopts deferrals in the same transaction as graph,
workflow, conversations, queue, and planning jobs. Cold recovery compares the
retained rows against journal baselines, source archives, and the import receipt.
The combined proof now includes three deferrals across two projects, an old
claimed row, an unsupported future stage, and a historical Run. It verifies
exact archives, schema and binding denials, transaction rollback, runtime write
denial, scoped pagination, row-drift detection, concurrent import exclusion,
logical restore, and rejection of missing or corrupt deferral archives.

The upgrade proof covers rollback from a failed version-9 installation and
preserves existing job metadata while upgrading from version 1 through 9 under
a migration role without superuser or RLS bypass. Reproduce with the existing
`tools/postgres_migration_proof.py` and `tools/postgres_schema_proof.py` runners,
using only their disposable PostgreSQL fixtures.

GitHub repository bindings and webhook deduplication, other operational/security
domains, service integration, production mappings, real-data checks,
off-host/PITR recovery, and separately approved cutover remain open. SQLite is
still the running authority; no live import, GitHub request, or restart occurred.

### GitHub repository and webhook ledger preservation — 2026-09-08

Schema version 10 preserves repository links and webhook delivery IDs together.
The importer validates delivery metadata against the original payload and graph
audit, then replays the existing local link reducer in graph insertion order.
The resulting links must exactly match the source ledger. Every recorded webhook
audit must have a delivery row, including events that do not change repository
links. Missing deduplication rows therefore refuse rather than silently reopening
an already-handled delivery ID.

Both domains require complete explicit project mappings and a same-source graph
import. A delivery's audit node must share its project; repository-specific
deliveries must also agree with the mapped repository. Installation events can
span projects, so complete raw payloads remain in private content-addressed
archives rather than runtime tables. Runtime reads expose scoped delivery
pointers and bounded repository pages. Exact payload bytes, source rows, receipt
IDs, names, installation IDs, and original receive timestamps survive adoption.

Repository active flags are retained as `recorded_active`, with every native
link requiring reconciliation. Runtime roles have only SELECT grants on both
tables. No token minting, credential activation, new webhook handling, or GitHub
request path is added. Import checks stored evidence; it does not revalidate old
HMAC signatures or establish current installation access.

The combined transaction now includes these provider ledgers. Its generated
fixture covers five deliveries and three repositories across two projects:
installation, removal, rename/installation transfer, suspension, and a private
pull-request event, with equal receive timestamps to exercise insertion order.
The proof checks exact raw bodies, missing-delivery and altered-link refusal,
conflicting project mappings, runtime payload isolation and write denial,
pagination, atomic rollback, concurrent adoption exclusion, native row-drift
detection, and equal logical restore. Missing or corrupt row archives and raw
payload blobs refuse recovery.

The schema proof upgrades through version 10 under a migration role without
superuser or RLS bypass and proves failed creation of either provider domain
rolls back with the schema version unchanged. Combined migration, core, and
recovery proofs plus 28 focused unit/structure checks pass. Reproduce with
`tools/postgres_migration_proof.py` and `tools/postgres_schema_proof.py`, using
their disposable PostgreSQL fixtures and the optional storage dependencies.

Other operational/security/device domains, service adoption and external-outcome
reconciliation, production mappings, real-data verification,
off-host/PITR recovery, and the separately approved cutover remain unfinished.
The running service remains on SQLite. No live import or restart was performed.

### Historical process observations — 2026-09-08

Schema version 11 adds a read-only historical observation domain for `processes`
and `wedged_idle_samples`. Both join the combined atomic import. Exact source
rows, including old PIDs, paths, timestamps, nullable measurements and raw idle
window text, remain in private content-addressed archives. Runtime reads expose
bounded project-scoped metadata with an enforced `evidence_only` flag. A source
`running` status is named `recorded_status`; it cannot create a process handle,
resume idle detection, authorize a signal, or establish current liveness.

The importer requires complete explicit project mappings and the same-source
graph. Existing graph references must be Runs in the mapped project. A missing
Run or missing registry row remains explicit: launches can precede final Run
recording, and idle samples can outlive registry compaction. No replacement
graph records are fabricated. Historical timestamp and window text is retained
without interpretation. Paths are never followed and PIDs are never probed.
Import does not establish the original host identity or back up run directories;
those remain separate mapping and artifact-inventory work.

The combined disposable proof includes three process rows and three idle samples
across two projects, duplicate historical PIDs, a running observation, a missing
Run, an orphan sample, null measurements and unknown window encoding. It proves
exact archives, missingness, source-schema and mapping denials, scoped pages,
runtime write denial, the evidence-only constraint, atomic rollback, concurrent
adoption exclusion, empty-import replay refusal, cold drift detection and equal
two-cluster restore. Missing or corrupt archives refuse recovery. The schema
proof upgrades from version 1 through 11 under a non-superuser migration role
and proves a failed version-11 installation leaves version 10 intact.

Reproduce with `tools/postgres_migration_proof.py` and
`tools/postgres_schema_proof.py`, using their disposable PostgreSQL fixtures.
This completes process-history preservation, not service adoption or cutover.
Admission/security/device domains, remaining observations and bookkeeping,
production mappings, artifact capture, full rehearsal and service integration,
off-host/PITR qualification and approved cutover remain unfinished.
Production continues to use SQLite; no live import or restart was performed.
