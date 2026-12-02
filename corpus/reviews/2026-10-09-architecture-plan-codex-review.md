---
title: "Codex gpt-6.1-sol review of the 2026-10-09 architecture plan"
source: codex exec -m gpt-6.1-sol, read-only sandbox, against origin/main 72e07715, 2026-10-09
fetched: 2026-10-09
topics: architecture, review, database, locking, scheduler, release gate
kind: historical
corpus_status: current
applies: planning
---

# Codex (gpt-6.1-sol) review: architecture changes for speed, reliability and real autonomy

Reviewed plan: `corpus/plans/2026-10-09-architecture-for-speed-and-autonomy.md`. Verbatim review output follows.

The plan identifies a real transaction problem and useful performance work, but I would not approve it unchanged. Its diagnosis overstates the absence of current-state reads, deterministic progress logic, and release-proof reuse. The scheduler and fix loop also change safety-sensitive behavior despite section 10 saying authority stays unchanged. I would first shorten planning transactions, improve lock evidence, and remove the largest remaining hot-path reads. Then I would add bounded scheduling through the existing authorization controls. I reviewed the full plan against checkout `72e077155574833b1a83613e2c82eb21b69e5b7b`, which matches local `origin/main`. I made no edits. This is a static review, not a reproduction of the jammy incidents.

## 1. Factual claim audit

### Locking and planning

| Plan claim | Finding and correct reading |
|---|---|
| Writes take `journal_heads … FOR UPDATE` through `require_project`. | **Correct for normal project writes.** `require_project(write=True)` takes the lock at `agentos/storage/database.py:253`. The cited SQL is at `agentos/storage/database.py:257`. Journal append also locks the head directly at `agentos/storage/journal.py:22`. |
| `ProjectGraph.transaction()` holds that lock until commit. | **Correct.** It opens a database transaction and calls `require_project(write=True)` before yielding. Nested database calls share the outer transaction through savepoints. See `agentos/storage/project_graph.py:118` and `agentos/storage/database.py:181`. |
| A slow transaction blocks every writer “in the workspace.” | **Correct and significant.** The lock key is `workspace_id`, not `project_id`. A slow project can therefore delay other projects in that workspace. See `agentos/storage/database.py:257`. |
| `amend()` calls `_advance()` while holding the lock. | **Correct.** The transaction starts at `agentos/planning_amendments.py:195`; `_advance()` runs at `agentos/planning_amendments.py:239`. The outer `reply()` transaction also includes workflow adoption at `agentos/planning_amendments.py:113`. |
| That work includes readiness, Git, and graph reads. | **Correct.** `_advance()` evaluates readiness at `agentos/oracle/planner.py:2750`. Base-freshness checks run Git commands at `agentos/spec_gate.py:102`. Non-fast publication calls full integrity verification at `agentos/oracle/planner.py:2824`; an active transaction causes a synchronous verification scan at `agentos/storage/integrity.py:61`. |
| Amendment publication can run arbitrary model work. | **Needs qualification.** This amendment path passes a prepared mission and no correction callback. It rejects failed readiness immediately at `agentos/oracle/planner.py:2762`. The amendment itself is explicitly model-free at `agentos/planning_amendments.py:1`. Other `_advance()` callers can invoke a model correction at `agentos/oracle/planner.py:2769`. |

The basic lock mechanism is proven. The measured 312-second incident is not proven by these source references.

### Connections and reads

| Plan claim | Finding and correct reading |
|---|---|
| “Received 2 results” means two threads shared one connection. | **Unsupported causal certainty.** `complete_rows()` creates and fetches a named cursor on the supplied connection. It does not reveal who owns that connection. See `agentos/storage/query_pages.py:13`. The error needs a captured connection identity, thread identities, and overlapping operations before assigning this cause. |
| Giving each thread its own pooled connection is a new architectural protection. | **Already substantially present.** Transaction state uses `threading.local()` at `agentos/storage/database.py:102`. An outer transaction checks out a pooled connection for its whole context at `agentos/storage/database.py:206`. A connection could still escape through a transaction-bound object, but the plan has not identified that escape. |
| Hot paths still reconstruct state from graph history. | **Correct, but not universal.** Goal targets and scope still traverse events and relationships at `agentos/brain.py:1440` and `agentos/brain.py:1498`. Work-state reads still transfer Idea, Conversation, Mission, and edge history at `agentos/storage/work_reads.py:46`. |
| Planning outcomes were reread once per engine per tick. | **Corroborated as historical behavior; already changed.** The comment records that pattern at `agentos/storage/planning_probes.py:23`. The current scheduler reads the outcome table once per tick at `agentos/storage/planning_probes.py:116` and reuses an event fold at `agentos/storage/planning_probes.py:27`. |
| The read sweep only batched reads. | **Overstated.** It also added cached folds that avoid recomputation until relevant history changes. Canary episodes use that approach at `agentos/storage/health_alerts.py:10`. Fold validity depends on the newest relevant event marker at `agentos/storage/graph.py:219`. |
| `job_current` is an existing current-state table. | **Incorrect terminology.** It is a security-invoker SQL view over jobs and the selected attempt. It does not replay journal history. See `agentos/storage/schema.py:270`. Mission current rows are real stored rows, written with the journal at `agentos/storage/workflow.py:33`. |
| Route-budget tests provide a starting point. | **Correct, with limits.** They cover eight named routes at `tests/test_route_statement_budget.py:51`. The missions target remains an expected failure at `tests/test_route_statement_budget.py:82`. They do not establish universal route latency or flat cost as history grows. |

### Brain scope and progress

| Plan claim | Finding and correct reading |
|---|---|
| Brain scope comes only from named IDs or work it created. | **Wrong as a general statement.** Repository autopilot includes current owner-queued Ideas. The cohort switches to `owner_idea_heads()` at `agentos/brain_autopilot.py:60`, through `goal_cohort_targets()` at `agentos/brain_delegation.py:1881`. |
| A goal containing two IDs remains limited to that cohort. | **Correct for an explicit goal.** Named IDs close the cohort at `agentos/brain_autopilot.py:53`. `_current_goal_target()` rejects dynamically recorded targets outside that cohort at `agentos/brain.py:1419`. Related Idea revisions and successor missions mean this is not literally limited to two immutable nodes. See `agentos/brain.py:1460` and `agentos/brain.py:1513`. |
| Plain code currently does not keep work moving. | **Overstated.** Brain deterministically settles answered authorizations and replays deferred proposals at `agentos/brain.py:4245` and `agentos/brain.py:4259`. The service starts eligible approved missions without model selection at `agentos/service.py:6518`. Routine planning and approval selection still reach a model turn at `agentos/brain.py:4305`. |
| The overnight idle episode proves the named-scope rule caused inactivity. | **Not established.** It could explain excluded Ideas. It does not explain failure to act on eligible included Ideas. The driver suppresses a turn when its progress digest stays unchanged at `agentos/brain_driver.py:259`. It also records the current digest after an exception at `agentos/brain_driver.py:282`. Those are alternative mechanisms worth investigating. |

### Specifications, release gates, and corrections

| Plan claim | Finding and correct reading |
|---|---|
| Refreshing the base retained an obsolete obligation contract; `598517ed` fixed it. | **Supported.** The current helper removes the old contract and documents that failure at `agentos/oracle/planner.py:3333`. |
| Every landing makes pending specs stale. | **Too broad if “stale” means blocked.** Readiness blocks writable-path overlap, but treats disjoint base movement as a warning. See `agentos/spec_gate.py:126` and `agentos/spec_gate.py:130`. Automatic approval separately requires a current base at `agentos/brain_delegation.py:384`. |
| Landing proves the exact composition on current main. | **Correct for the normal operator path.** It composes onto fetched main, gates the composed SHA, checks for mutation, and performs a non-forced push. A push race stops the landing. See `tools/fastlane.py:1138`, `tools/fastlane.py:1170`, and `tools/fastlane.py:1197`. |
| Deployment runs a second full gate on main. | **Incorrect for the normal current path.** It selects affected checks. The full suite requires `full_suite=True`. See `agentos/deploy.py:597` and `agentos/deploy.py:614`. |
| The same checks are always run twice. | **Incorrect.** Landing records exact commit/tree coverage at `tools/fastlane.py:979`. Deployment subtracts valid landing coverage at `agentos/deploy.py:751`. Remaining duplication and missing receipt transport need measurement. |
| Deployment keeps restarting known-red candidates. | **Incorrect as a general current behavior.** A recorded failure parks the candidate unless a bounded flake rerun qualifies. See `agentos/deploy.py:2180`. This code can have defects, but it explicitly prevents unlimited retries. |
| `50b4e7f0` added the core image stamp. | **Correct.** The Dockerfile writes commit and tree into the build stamp at `containers/core/Dockerfile:41`. A stamp identifies a build; it does not prove its gate passed. |
| Review corrections require replanning. | **Correct for the current substantive failure path.** `_fail_or_fix()` delegates to corrective replanning at `agentos/service.py:10353`. That policy explicitly forbids repairing the failed candidate under its original approval at `agentos/corrective_replan.py:40`. Only eligible catalog failures get an automatic successor at `agentos/corrective_replan.py:113`. |
| The reviewer currently sees only the candidate and criteria. | **False if intended as a current guarantee.** The review packet includes verification evidence, an executor decision ledger, and a choices audit. See `agentos/overseer.py:1598`. Repair reviews also receive prior findings at `agentos/overseer.py:1832`. |

The cited read-sweep and gate-repair commits resolve and match the described classes of changes. One qualification matters: `a99bc688` also increased the Brain-status statement budget, now visible at `tests/test_route_statement_budget.py:66`. It was not solely a stub repair.

### Service topology

Section 8 describes the current service too broadly.

Planning jobs do run as threads at `agentos/storage/service_jobs.py:103`. But mission-worker housekeeping and Brain turns already run in child processes. The server starts those processes at `agentos/server.py:4053`; their responsibilities are documented at `agentos/server.py:4159`.

The Linux supervisor already owns separate PostgreSQL, serve, worker, deploy, and watchdog processes at `agentos/core_supervisor.py:26`. Serve still owns the Brain child there at `agentos/core_supervisor.py:545`.

The deploy driver can launch serve, but a driver restart does not inherently require an API restart. Serve starts in its own session at `agentos/deploy.py:1399`. An unchanged deployment with an existing listener returns without respawning it at `agentos/deploy.py:2161`.

### Operational measurements

I cannot independently verify these from the supplied code:

- 4,521 lock timeouts; 312-second and 98–191-second holds.
- 568 of 698 waiting samples and the 29-second maximum.
- 527→202 seconds/hour and 19.2M→3.2M rows/hour.
- 7–25-second board reads and an 18-minute planner turn.
- 582M rows in 43 hours.
- 45–60-minute deployment gates.
- Three replans over four hours.
- Ten hours idle with 87 queued Ideas.
- Seventeen cursor errors and three manually reconciled jobs.

Some code comments corroborate the historical read problems. They are not independent incident evidence. Section 2 needs links to retained samples, logs, query definitions, and time windows. The statement that “most failures” share these five causes remains a hypothesis.

## 2. Is the diagnosis right?

**Root cause 1 is strong.** A workspace-wide lock surrounds work whose cost depends on Git, readiness, and graph history. The nested transaction behavior explains why a seemingly harmless helper can retain the outer lock. See `agentos/storage/database.py:181` and `agentos/planning_amendments.py:195`.

**Root cause 2 is partly right.** History growth matters. So do repeated connection setup, repeated authorization checks, and per-object queries. The database already documents transaction setup as a large statement cost at `agentos/storage/database.py:224`. A current-state table alone does not fix excessive round trips.

**Root cause 3 mixes a missing mechanism with intended scope enforcement.** Model-dependent action selection is real. Repository-wide authorized scope already exists. A narrowly scoped goal refusing unrelated backlog work is correct behavior, not a scheduler defect. See `agentos/brain_autopilot.py:53`.

**Root cause 4 is misdiagnosed.** The current problem is incomplete pre-merge coverage and imperfect reuse, not an unconditional second full suite. Focused landing deliberately defers some checks at `tools/release_gate.py:498`. Deployment already reuses valid coverage at `agentos/deploy.py:765`.

**Root cause 5 identifies a real cost but omits why it exists.** Corrective replanning is an explicit policy boundary. Replacing it requires a retry-authority design, not just a faster feedback channel. See `agentos/corrective_replan.py:40`.

The plan also misses three cross-cutting causes:

1. **Lease renewal competes with the work it protects.** Planning renewals are writes at `agentos/storage/jobs.py:118`. Long lock contention can turn slow work into lost claims. The worker preserves uncertain outcomes rather than assuming failure means no effect at `agentos/storage/planning_worker.py:83`.
2. **Progress suppression can make transient failures persistent.** An unchanged digest suppresses another turn, including after an exception records that digest. See `agentos/brain_driver.py:259` and `agentos/brain_driver.py:282`.
3. **Proof-environment differences matter.** The gate image and production core image use different recipes and dependency installation. Compare `tools/fly-gate/Dockerfile:29` with `containers/core/Dockerfile:33`. Testing the same source tree is not automatically testing the deployed artifact.

A simpler explanation fits several observations: a few expensive transaction bodies, repeated reads, and stalled progress triggers can produce cascading failures. The evidence does not yet require five broad architecture replacements.

## 3. Assessment of the proposed changes

### Change 1: prepare outside the transaction, commit briefly

**Do this first, but narrow the first implementation.**

The hardest part is preserving the atomic relationship between publication, supersession, navigation, and workflow adoption. That relationship is intentional at `agentos/planning_amendments.py:111`.

Do not use the workspace journal head as the universal optimistic precondition. Planning heartbeats advance the journal at `agentos/storage/jobs.py:128`. An unrelated heartbeat would invalidate expensive preparation. Use versions for the actual dependencies instead.

Also distinguish prepared domain records from final chain records. Journal position, timestamp, and predecessor hash come from the locked head at `agentos/storage/journal.py:22`. Graph chain hashes likewise depend on the current head at `agentos/storage/graph.py:272`. Those calculations must remain inside commit.

The “nothing callable” API does not by itself prohibit slow work. A caller could invoke it inside an existing outer transaction. Current nested calls share that transaction at `agentos/storage/database.py:181`. The new entry point should reject that use, or explicitly prove the outer context is safe.

**Cheaper first slice:** prepare amendment payloads, readiness evidence, and decision evidence outside the lock. Commit only after checking the exact conversation, source mission state, job fence, and authority. Keep publication and adoption atomic.

Add lock tracing with this slice. A p99 target permits rare disastrous holders. Record maximum hold time, waiting time, caller, and transaction size. Production logging alone does not stop a long holder.

### Change 2: current-state read models

**Use targeted read models, not a universal prohibition on history.**

The hardest part is defining current state correctly. Idea families can have forks. Goals can change. Health can expire without a new event. A rebuild must reproduce those semantics, not merely select the latest timestamp.

The existing projection implementation already has versioned generations, bounded catch-up, full comparison, and an atomic activation barrier. Reuse it. See `agentos/storage/projections.py:21` and `agentos/storage/projections.py:76`.

The proposed sample check is insufficient to prove absence of drift. It also creates a broad availability risk if any sampled display row prevents the whole service from starting. Fail closed when a corrupt model could authorize an action. Let an unrelated read surface report unavailable while repair proceeds.

“Every app route” is too broad. History and audit routes legitimately read history. A ban on `complete_*` is also a weak test: one unrestricted `fetchall()` could pass it while doing more work.

**Cheaper fix:** prioritize mission navigation, goal scope, trust-state reads, and work-state reconstruction. Measure rows, bytes, time, and statements. Update only affected models during commit. Keep scheduler command validation against authoritative state.

### Change 3: deterministic scheduler

**Good direction, but reuse the existing command and authority boundaries.**

The hardest part is deciding when an action is authorized now, after the scheduler selected it. Approval currently checks exact mission digest/base, readiness, and delegated authority at `agentos/brain_delegation.py:526`. Grant validation binds action class, repository, epoch, goal digest, and owner answer at `agentos/brain_delegation.py:1482`.

A scheduler must call those boundaries. It must not infer approval from a slot count or a read-model row.

Several proposed actions are not purely mechanical:

- Rebinding a specification after overlapping code changes can change its meaning.
- Classifying a gate failure as infrastructure requires evidence.
- Reconciling an unknown outcome must distinguish recovered publication from safe retry.
- Starting a fix iteration needs explicit retry authority.

Existing planning reconciliation already settles an exact version without launching or retrying work at `agentos/storage/planning_reconciliation.py:168`. Preserve that separation.

**Cheaper fix:** run a fixed-list progress pass before the model turn. It should claim eligible work, invoke existing controls, and record a typed reason for each skipped item. Existing approved-mission dispatch already handles concurrent admission races at `agentos/service.py:6518`.

The acceptance test must cover pause, revocation, duplicate ticks, crashes, and restart. Two missions running continuously is not sufficient safety evidence.

### Change 4: promote the verified artifact

**Rework this proposal substantially.**

The hardest part is proving complete release coverage for the exact artifact and deployment transition.

Current landing deliberately defers native and hazardous checks at `tools/release_gate.py:498`. Moving those checks before merge is reasonable. But calling the existing Fly gate image the release artifact would be wrong. It uses a separate recipe and synthetic Git repository at `tools/fly-gate/Dockerfile:44`; production uses `containers/core/Dockerfile:1`.

Require an immutable release record containing:

- Commit and tree.
- Artifact digest.
- Required and executed checks.
- Gate-contract identity.
- Runtime and schema compatibility.
- Final release eligibility.

An artifact built before a failed push must remain ineligible. The normal landing path already stops on a push race at `tools/fastlane.py:1197`.

A later merge does not invalidate an earlier immutable artifact. It creates a new tree. Earlier proof cannot certify that new tree. Likewise, ancestry alone does not prove that the selected artifact contains every intended landed change.

Composing on current main is necessary, but not sufficient. A later change can interact with earlier work without the later focused selection including the needed test. Selection depends on declared obligations at `agentos/test_impact.py:1135`. Track required coverage across the release range, especially when several landings happen between deployments.

Do not make a known nightly safety regression automatically non-blocking. Also do not classify fail-then-pass as proof of harmless flakiness. That pattern can expose a real race.

**Cheaper fix:** repair receipt transport, run the currently deferred checks before landing, and preserve environment-sensitive deployment smoke. Extend existing exact-tree reuse before replacing the release path.

### Change 5: retained-candidate fix loop

**Useful, provided retry authority is explicit.**

The hardest part is preserving approval limits across the whole mission. Two repair attempts must not silently multiply timeout, spend, writable-file, or diff limits.

Keep every attempt and verdict immutable. Bind each repair to its predecessor candidate and review. Reverify the complete final candidate. Never reuse a previous passing receipt after the candidate changes. Existing review records already bind head, manifest, mission digest, and authority envelope at `agentos/service.py:9610`.

Separate substantive findings from infrastructure failure and authority violations. Current code already excludes transport failures from executor repair at `agentos/service.py:9627` and routes hard violations to recovery at `agentos/service.py:9571`.

The proposed independence rule also needs revision. Do not share the executor’s repair conversation or persuasion with the reviewer. But keep trusted verification evidence and prior binding findings. Removing them would discard existing review safeguards at `agentos/overseer.py:1115`.

**Cheaper first slice:** allow one explicitly authorized repair iteration for a retained candidate with unchanged scope. Use a fresh review context. Stop if authority, scope, or cumulative budget changes.

### Service split

**Finish the existing separation; do not bundle a new topology into cutover.**

The existing supervisor already separates major roles at `agentos/core_supervisor.py:26`. Planning threads are a reasonable next extraction because they still run through `ServiceJobs` at `agentos/storage/service_jobs.py:103`.

The hardest part is durable job admission, claim ownership, draining, and version compatibility across independently restarted processes. Existing launch reservations bind workflow version and recovery epoch at `agentos/storage/launch_reservations.py:80`. Preserve those checks.

Separate processes do not remove the workspace lock or database resource contention. Separate pools can even increase total connection pressure. API reachability should be independent of workers, but execution readiness should still report worker failure.

**Cheaper fix:** move planning execution behind the existing durable job ledger. Keep API command admission and read serving in serve. Add independent worker health before adding another scheduler process.

## 4. Answers to section 11

### 1. Is the lock diagnosis complete?

No. Planning is a proven problematic shape, but it is not the only candidate.

Job completion writes blobs after acquiring the writer lock at `agentos/storage/jobs.py:82`. Blob writes perform file and directory synchronization at `agentos/storage/blobs.py:38`. Planning reconciliation reads retained publication and adopts it inside its command mutation at `agentos/storage/planning_reconciliation.py:175`. Integrity verification can scan while an outer transaction remains active at `agentos/storage/integrity.py:61`.

These are candidate long holders, not measured culprits. The jammy capture should identify actual holders and distinguish lock waiting, SQL execution, application work, and storage synchronization.

### 2. What optimistic preconditions are required?

| Write path | Preconditions that must hold at commit |
|---|---|
| Amendment and reply publication | Exact conversation head/version; source mission digest and eligible state; unchanged lineage; live worker claim; current scope authority. Existing checks are at `agentos/planning_amendments.py:199` and `agentos/storage/planning.py:33`. |
| Queued-Idea claim, revision, or retirement | Exact Idea head/digest; expected status; no competing live claim or unreconciled outcome; immutable repository association. See `agentos/storage/idea_planning_claims.py:32` and `agentos/storage/idea_planning_claims.py:79`. |
| Approval | Exact mission digest/base; current readiness; active goal and grant; permitted action class; current owner answer. See `agentos/brain_delegation.py:526` and `agentos/brain_delegation.py:1482`. |
| Workflow transition | Expected workflow version and source state; correct run; valid transition; unchanged effect identity. The current version check is at `agentos/storage/workflow.py:100`. |
| Queue entry | Expected queue version and approved mission version/state. See `agentos/storage/queue.py:97`. |
| Job finish, renewal, or retry | Current attempt/token; unexpired lease; appropriate status; expected retry version; reconciliation evidence for unknown outcomes. See `agentos/storage/jobs.py:98` and `agentos/storage/jobs.py:143`. |
| Capacity and launch admission | Current recovery epoch; approved workflow version; no admission hold; current occupants and overlapping paths; unique launch ownership. See `agentos/storage/launch_reservations.py:80` and `agentos/storage/capacity.py:22`. |
| External-effect settlement | Correct live claim and effect version; durable receipt; no replay of ambiguous delivery. Expired claims become ambiguous at `agentos/storage/effects.py:54`. |
| Projection activation | Exact compared source boundary; caught-up generation; matching version/hash; no source movement during activation. See `agentos/storage/projections.py:95`. |

Every path also needs current authenticated access and content-bound idempotency. Existing command handling rejects reuse of a key with a different payload at `agentos/storage/commands.py:22`.

Lost updates are unacceptable in approval, cancellation, workflow state, claims, effect settlement, and reconciliation. Prefer rejection and retry.

Retain the workspace lock for append ordering. Use narrow domain preconditions for decision validity. Include recovery identity where a restored database could otherwise resemble an earlier version.

### 3. Can a proof run only after merge?

I found checks that currently run only in deployment context. I did not find a reason their source-code assertions inherently require merge. Focused landing explicitly defers them at `tools/release_gate.py:498`.

Deployment-transition checks are different. Disposable pre-merge PostgreSQL cannot prove production volume access, actual schema compatibility, service draining, network routing, or rollback behavior. Those checks must remain attached to deployment.

Therefore, “verify source behavior once” can be safe. “Perform no meaningful checks after merge” cannot.

### 4. Should query-based goal scope be allowed?

Start with explicit owner-approved lists.

Later, allow a small typed query language through an explicit grant. Bind repository, eligible creator, statuses, exclusions, item limit, budget, and expiry. Record each resolved cohort. Decide whether the grant authorizes future matching Ideas or only the initial snapshot.

An editable displayed list is not an authorization boundary. Existing repository autopilot already provides a narrower dynamic scope based on owner-queued Ideas and their root provenance at `agentos/brain_autopilot.py:1`. Extend that contract instead of introducing arbitrary queries.

### 5. What fix cap and stopping rule?

Allow **one initial repair iteration**. Permit a second only when the approval explicitly grants it.

Count attempts across crashes and restarts. Apply cumulative mission limits. Stop immediately for changed scope or authority, lost candidate provenance, mechanical violations, unknown external effects, or unavailable independent review.

Stop after a repeated substantive finding or no candidate change. A review-infrastructure retry should use its own bounded recovery budget. It should not consume or replenish executor repair authority.

### 6. Which read models exist, and what still walks history?

Existing models with useful correctness machinery include:

- **Mission rows:** journal and row update share a transaction at `agentos/storage/workflow.py:33`.
- **Job current state:** selected-attempt view with database constraints at `agentos/storage/schema.py:264`; history comparison identifies drift and uncovered jobs at `agentos/storage/job_history.py:60`.
- **Conversation bindings:** versioned atomic writes at `agentos/storage/conversations.py:77`; replay comparison at `agentos/storage/conversations.py:106`.
- **Queue entries:** atomic history/current writes at `agentos/storage/queue.py:74`.
- **Mission projection generations:** full comparison and guarded activation at `agentos/storage/projections.py:76`.
- **Query documents:** trigger-maintained indexed fields at `agentos/storage/query_schema.py:22`. These accelerate history queries; they are not current-state tables.

I would call these **designed for consistency**, not verified healthy in production by this review.

Remaining history-dependent paths include goal targets and scope at `agentos/brain.py:1440`, standing-intent selection at `agentos/brain.py:1294`, trust judgment reconstruction at `agentos/storage/brain_reads.py:135`, and work-state reads at `agentos/storage/work_reads.py:46`.

Mission rows also fetch immutable navigation from the creation journal record at `agentos/storage/mission_rows.py:82`. That is a narrow origin lookup, not a full state replay. The plan should preserve that distinction.

## 5. Order of work

I would change section 9 to:

1. **Add lock ownership and hold-time evidence alongside the first planning repair.** Establish a baseline without delaying the known fix.
2. **Convert amendment/publication to prepare and bounded commit.** Prove concurrent amendment versus approval, lease expiry, revocation, and crash recovery.
3. **Remove the largest remaining hot-path reads.** Prioritize the scheduler’s inputs and mission navigation.
4. **Add a fixed-list deterministic progress pass.** Reuse grants, admission, dispatch, and reconciliation.
5. **Add one authorized retained-candidate repair iteration.**
6. **Complete pre-merge release coverage and artifact-bound promotion.** Resolve deferred checks and release eligibility first.
7. **Extract remaining planning execution from serve after cutover is stable.**

I would not assume steps 1–4 can all use ordinary small-fix mission envelopes. Storage commit semantics, approval scheduling, repair authority, and release controls affect protected boundaries. The repository explicitly excludes those changes from the default small-mission route at `AGENTS.md:23`.

## Verdict

Do these three first:

1. Shorten planning publication transactions and trace remaining lock holders.
2. Remove the largest remaining hot-path reads using existing consistency machinery.
3. Add fixed-list deterministic progress through existing authorization controls.

**Rework change 4.** Build on current receipt reuse. Preserve complete release coverage and deployment-transition checks.

**The single biggest risk is stale preparation exercising authority that has changed.** A newer goal, revoked grant, changed mission, expired claim, or restored database must invalidate the prepared action before it takes effect.
