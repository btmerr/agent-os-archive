---
title: Architecture changes for speed, reliability and real autonomy
source: Brian's 2026-10-09 request, two days of operating jammy (2026-10-07 to 2026-10-09), current Agent OS code
fetched: 2026-10-09
reverify: 30
topics: architecture, database, locking, projections, scheduler, Brain, deploy gate, review loop, Linux core
kind: research
corpus_status: current
applies: planning
---

# Architecture changes for speed, reliability and real autonomy

Status: reviewed 2026-10-09 by Claude Fable 5.1 and Codex gpt-6.1-sol
(`corpus/reviews/2026-10-09-architecture-plan-fable-review.md`,
`corpus/reviews/2026-10-09-architecture-plan-codex-review.md`). Nothing here
is approved or queued. Section 0 records what the reviews changed; it
overrides any conflicting text in sections 1 to 11, which are kept as written
so the reasoning stays visible.

## 0. Review outcome (2026-10-09)

### Claims the reviews corrected

Both reviews checked every code citation. The locations are accurate. These
readings were wrong or overstated:

- **Not every planning path holds the lock.** Only the amendment path
  (`planning_amendments.reply`/`amend`) and `brain_planning.retry` keep a
  write transaction open across planning work. Plain `reply`, `new_idea` and
  `plan_queued_idea` open short transactions per write. No model call happens
  inside the lock. The 312 s hold is git work, graph reads and Python time.
- **The "received 2 results" cause is unproven.** Each thread already gets
  its own pooled connection. The sharing path must be captured before any
  remedy.
- **The Brain already has a backlog scope.** Repository autopilot
  (`/autopilot`, `agentos/brain_autopilot.py`) adopts every owner-queued Idea,
  capped at 60. The overnight goal named two IDs and so was an exact-scope
  goal, which behaved as designed. The "cap of two" came from the goal text,
  not from code. Codex adds a second possible cause of idling: the driver
  suppresses a turn while its progress digest is unchanged, including after
  an exception (`agentos/brain_driver.py:259`, `:282`).
- **There is no second full gate.** The landing gate writes a receipt bound
  to commit and tree, and the deploy gate runs only what landing deferred:
  smoke checks, `tools/*` proofs and hazardous modules. A recorded failure is
  parked; only one bounded flake rerun is allowed.
- **Read-model machinery exists.** `missions` is a live current-state table.
  `mission_views` with `projection_generations` is a versioned, rebuildable
  projection. `job_current` is a view. The deploy drain already reads the
  `missions` table.
- **The in-mission fix loop was retired on purpose** on 2026-08-02
  (`fa1985ef`). A test enforces that failed efforts stop once, and a sunset
  removes the replay transition on 2026-11-01. The binding reviewer also
  already sees the executor's decision ledger and prior findings.
- **The service is already partly split.** The worker and the Brain run as
  child processes, and the Linux supervisor already separates PostgreSQL,
  serve, worker, deploy and watchdog.

### Causes the plan missed

- Planning lease renewals are writes, so lock contention can turn slow work
  into lost claims (Codex).
- Progress-digest suppression can make a transient failure persistent
  (Codex).
- The Fly gate image and the production core image use different recipes, so
  a passing gate does not prove the deployed artifact (Codex).
- Spec staleness comes from base freshness blocking on writable-path overlap.
  A disjoint base move is only a warning and could pass at approval, with the
  rebase done at execution (Fable).

### Revised changes

1. **Writes.** Measure first: a lock-hold budget with stack capture. Then fix
   the two known holders by moving git and readiness work before the lock and
   rechecking exact preconditions inside a short commit. Each converted path
   needs a written precondition list. The journal head is not a usable
   universal precondition, because unrelated heartbeats advance it. Paths
   where a lost update is unacceptable (approval answers, effect claims,
   workflow transitions, reconciliation) keep the lock or reject and retry.
2. **Read models.** Build on `agentos/storage/projections.py`. Start with two
   tables that serve the Brain board: Idea heads and goal targets. Do not ban
   history reads globally; audit routes read history by design.
3. **Scheduler.** First run repository autopilot for a day as a cheaper
   test. Then add a fixed-list progress pass that runs before the model turn
   and calls the existing authority gates (`classify_action`, delegation
   grants, admission). It never infers approval from a slot count or a read
   model. A mechanical rebase must rerun base freshness and refuse on overlap.
4. **Release.** Keep the receipt reuse. Move smoke checks and deferred proofs
   into the landing shards. Keep deployment-transition checks after merge.
   Promote only an artifact with an immutable release record: commit, tree,
   artifact digest, required and executed checks, gate-contract identity and
   eligibility. Fail-then-pass is not proof of a harmless flake.
5. **Corrections.** Do not revive the retired fix loop. The cheaper step is
   for the scheduler to write the corrective reply itself from the review
   findings. One authorized repair iteration on the retained candidate may
   follow later, only with an explicit retry-authority design, cumulative
   limits and a written answer to why the old loop was retired.
6. **Service split.** Finish the existing separation by moving planning
   execution behind the durable job ledger. First decide whether the writer
   fence is per Machine with sub-holders or per role.

### Revised order of work

| Step | Work |
| --- | --- |
| 1 | Lock-hold budget with stack capture in production and tests |
| 2 | Amendment and planning-retry paths: work before the lock, exact preconditions in a short commit |
| 3 | One-day repository autopilot trial |
| 4 | Brain read models: Idea heads and goal targets |
| 5 | Fixed-list progress pass through existing authority, including mechanical corrective replies |
| 6 | Deferred checks into the landing shards; artifact-bound release record |
| 7 | Writer-fence decision, then planning execution out of serve |

### Where the reviewers differ

- Codex would allow one repair iteration only when the approval grants it
  explicitly. Fable would not start the fix loop until the retirement is
  explained. Both reject reviving it as proposed.
- Codex wants query-scoped goals to begin as explicit owner-approved lists
  under a typed grant. Fable treats repository autopilot as the existing
  query scope and wants only an ordered, editable list added.

### Biggest risk, agreed

Prepared work acting on authority that changed during preparation: a newer
goal, a revoked grant, an answered approval, an expired claim or a restored
database. Every prepare-then-commit path must recheck those inside the commit.

## 1. Summary

Most failures seen on 2026-10-07 to 2026-10-09 came from five design choices,
not from separate bugs. Each fix in those days patched a symptom. This plan
proposes five structural changes, in priority order:

1. **Small, instant writes.** No slow work inside a database transaction.
2. **Read models for current state.** Hot paths read small current-state
   tables, never history.
3. **A deterministic scheduler runs the queue.** The model gives judgment;
   plain code keeps work moving.
4. **Verify once, promote what was verified.** The merge gate produces the
   artifact that deploys; no second full gate on main.
5. **A cheap fix loop inside a mission.** Review findings go back to the
   executor in the same mission, not through a full replan.

The Linux core move (`corpus/plans/2026-09-24-persistent-linux-core.md`) is
the natural point to also split the single service process into separate
roles (section 8).

## 2. Evidence from operating jammy

All numbers were measured on jammy, the production Mac, unless noted.

| Observation | Measure |
| --- | --- |
| Journal-lock timeouts in the serve log | 4,521 in total |
| Longest observed lock hold by a planning job | 312 s, "idle in transaction" |
| Other planning jobs holding the lock | 98 s to 191 s |
| Writers waiting behind the lock (10-minute sample) | 568 of 698 samples, waits up to 29 s |
| Database execution time before and after the read sweep | 527 to 202 s per hour |
| Rows read per hour before and after the sweep | 19.2 M to 3.2 M |
| Brain board read (`sense.read_board`) per turn | 7 s to 25 s |
| One planner reply turn | about 18 minutes |
| Deploy gate on main | 45 to 60 minutes |
| Corrective cycles for one 5-file repair (remote sync) | 3 replans, about 4 hours |
| Brain idle with 87 queued Ideas | about 10 hours overnight |

Specific events behind these numbers:

- **Lock stalls.** Every write transaction takes `journal_heads ... FOR UPDATE`
  in `require_project` (`agentos/storage/database.py:257`) through
  `ProjectGraph.transaction()` (`agentos/storage/project_graph.py:118`). The
  lock is held until commit. `planning_amendments.amend`
  (`agentos/planning_amendments.py:195`) opens that transaction and then
  calls the planner's `_advance`, which runs readiness checks, git work and
  full-graph reads. A `pg_blocking_pids` sample caught the job session
  `native-planning-705e6270` idle in transaction for 312 s while every other
  writer timed out. Three planning jobs ended `worker_outcome_unknown` and
  needed manual reconciliation.
- **Shared-connection crash.** `psycopg.InternalError: received 2 results from
  command 'FETCH FORWARD ...'` appeared 17 times. It means two threads used one
  connection with an open server cursor (`complete_rows`,
  `agentos/storage/query_pages.py:13`). Idea 01M4BQ1A27CFPW6P9B82RZTA8G.
- **History-walking reads.** Screens and the Brain rebuilt current state from
  the append-only graph: neighbor walks through `complete_*` cursors, a
  planning-results stream re-read once per engine per tick, and report
  cursors that read 582 M rows in 43 hours. Batching (03a6fac5, 2951a237,
  9977ae4a, d71e7151, f42d4b7a) cut the cost but kept the shape.
- **A watching Brain, not a working one.** The Brain reported "under the cap of
  two" each turn and started nothing. It reported "waiting on the corrective
  reply" and did not send one. Its scope comes only from IDs named in the goal
  or from work it created itself (`_goal_target_nodes`, `agentos/brain.py:1433`;
  `_record_goal_target` callers at `agentos/brain.py:1354` and
  `agentos/brain_delegation.py:2105`). A "drain the backlog" goal naming two
  IDs therefore drained exactly two. An operator did the scheduling by hand.
- **Brittle spec binding.** The base-freshness retry moved a spec onto the new
  main but kept an obligation contract that named the old base, so approval
  refused every refreshed spec (fixed in 598517ed). Every landing on main
  made pending specs stale.
- **Two gates.** A change passes a landing gate on the exact composed tree,
  then the deploy driver runs a second 45-to-60-minute gate on main. That
  second gate failed on timing flakes (fb6d6ada), a too-tight budget
  (6dca32be) and stub drift (c6f03baa, a99bc688), and kept restarting
  candidates that were already known to fail.
- **Costly corrections.** Reviews caught three real defects in one repair.
  Each correction cost a planner turn, a fresh run, verification and review.

## 3. Change 1: small, instant writes

**Problem.** A write transaction can contain arbitrary work. Any slow step
inside it blocks every writer in the workspace.

**Change.** Split every write path into two phases.

1. *Prepare*, outside any transaction: read what is needed from a snapshot,
   call models, run git, evaluate readiness, build the complete list of new
   records.
2. *Commit*, one short transaction: check preconditions ("the head I read is
   still the head", "this conversation is still at version N"), append the
   prepared records, update read models (section 4), commit.

If a precondition fails, discard the prepared work or recompute, then try
again. This is optimistic concurrency. The commit-order lock is held only
for the append itself.

**Design sketch.**

- A `commit(prepared, expect=...)` storage call that accepts finished records
  and preconditions, and nothing callable. Code cannot reach a model, a
  subprocess or a slow read while holding the lock, because the API offers
  no place to do so.
- Keep `ProjectGraph.transaction()` for a migration period, with a hard budget
  (for example 500 ms) measured from lock acquisition. Exceeding it records
  the caller's stack once and fails in tests. Production logs it.
- Each thread or task gets its own connection from the pool for the life of a
  server cursor. Server cursors never cross a thread boundary.
- Convert the known long holders first: planning publication (`amend`,
  `reply`, `plan_queued_idea`), readiness retries, and housekeeping sweeps
  that read before writing.

**Acceptance.** Over 24 hours of normal load: no transaction holds the
commit-order lock for more than 1 s at p99. Zero `while locking tuple ...
journal_heads` timeouts. Zero "received 2 results" errors. Planning jobs no
longer end `worker_outcome_unknown` from lock waits.

**Risks.** Precondition design is subtle. A check that is too loose loses an
update; one that is too strict causes retry storms. Every converted path
needs a concurrency test with two writers. Idea 01M4F0N4YA3R00G8Z0C0FEF036
covers the planning half and is the right first slice.

## 4. Change 2: read models for current state

**Problem.** Current state is rebuilt from history on hot paths, so cost
grows with history. Batching helps, but the next feature reintroduces walks.

**Change.** Keep one small table per kind of current state, updated in the
same commit as the event that changes it: missions, Ideas, decisions, jobs,
runs, engine health, the deploy drain, and the Brain board. Some exist
already (`job_current`, mission rows). This change makes the pattern
universal and forbids history walks on hot paths.

**Design sketch.**

- Each read model has one writer function called from `commit()`, and a
  rebuild-from-history function used only for migrations and audits.
- A startup check compares a sample of rows against a rebuild and refuses to
  serve on mismatch.
- Hot paths are declared: every app route, the Brain board read, the deploy
  drain observation and the watchdog tick. A test fails if any of them opens a
  `complete_*` cursor or reads more than a fixed number of statements.
  `tests/test_route_statement_budget.py` is the start of this.

**Acceptance.** Every app route answers in under 200 ms at p95 on production
data. The Brain board read takes under 1 s. Route statement budgets hold
without headroom tricks, and stay flat as history doubles in a fixture.

**Risks.** Two sources of truth can drift. The rebuild function and the
startup check exist to catch that. Migration must backfill from history once,
using the existing epoch mechanism.

## 5. Change 3: a deterministic scheduler runs the queue

**Problem.** Throughput depends on whether a language model decides to act.
Mechanical steps are left to judgment, and the scope rule makes a backlog
goal drain only what it names.

**Change.** A plain-code scheduler, a state machine run every minute, owns
the mechanical steps:

| Trigger | Action |
| --- | --- |
| A mission slot is free | Plan the next Idea in the goal's ordered list |
| Main moved under a SPEC_READY spec | Rebase the spec mechanically; recompile its contract |
| A spec is inside the owner's approval envelope | Approve it |
| The binding review blocked on findings | Start a fix iteration with the findings (section 7) |
| A planning job ended with an unknown outcome | Reconcile it |
| A gate failure was classified as infrastructure | Retry once, then park with a typed reason |

The Brain keeps the judgment work: writing and correcting specs, deciding
whether a review finding is right, wording owner questions, choosing among
Ideas when the goal leaves room. It advises the scheduler and can pause it.
It is not on the critical path for routine progress.

**Goal scope.** A goal may name IDs, or a query over the queue (for example
"all #1168 repairs by priority, excluding deferred"). The scheduler resolves
the query to an ordered list each tick. The owner sees and can edit that
list. This keeps the safety property behind today's named-only rule, which
is that the owner can see exactly what the Brain may touch, without making
backlog goals impossible.

**Acceptance.** With a goal naming 20 Ideas, two missions stay in flight
whenever two Ideas are ready, with no operator action, for 24 hours. A
blocked review starts a fix iteration within 2 minutes. A stale spec is
rebased within 2 minutes of main moving.

**Risks.** Auto-approval must stay inside the existing trust ledger and
envelope rules. The scheduler must never widen authority, only exercise
authority already granted. Its decisions must be recorded as graph events
with reasons, like Brain actions are today.

## 6. Change 4: verify once, promote what was verified

**Problem.** The same code is gated twice. The second gate is slower and
flakier, runs on the production host, and blocks every deploy behind one red
proof.

**Change.** The landing gate runs on the exact composed tree, as it does
now, and also builds the release artifact: the Fly core image, digest-pinned
and stamped with commit and tree (50b4e7f0 added the stamp). Deploying means
promoting that artifact after a short smoke check. The full suite runs on a
schedule, for example nightly, against main. Its failures open repair
Ideas. It does not block deploys of commits that already passed their own
gate.

**Design sketch.**

- Each landing records `(commit, tree, image digest, gate verdict)`. The
  deploy driver promotes the newest recorded artifact that descends from the
  live one.
- Flaky-proof handling: a proof that fails and then passes on an identical
  rerun is quarantined with an attribution record and a repair Idea. It
  never silently passes.
- The deploy-only native proofs that need real PostgreSQL move into the
  landing gate's Fly shards, so no proof runs only after merge.

**Acceptance.** Time from landing to live is under 10 minutes for a green
change. No deploy waits on a proof that the landing gate did not run. The
nightly full suite stays green, or its red is attributed within one cycle.

**Risks.** This narrows what blocks a deploy. Reviewers should check whether
any proof catches interaction effects between two separately landed commits.
If so, the landing gate must compose on the current main tip, which
`tools/operator.py land` already does.

## 7. Change 5: a cheap fix loop inside a mission

**Problem.** A blocked review costs a replan of about 18 minutes, a new
run, verification and review. One 5-file repair took 3 corrective cycles
and about 4 hours.

**Change.** When the binding review blocks on findings, the mission stays
open. Its findings go straight to the executor as a fix iteration on the
retained candidate, inside the same writable paths and limits. Verification
reruns. The binding review runs once more on the final candidate. A replan is
needed only when the fix needs new scope.

**Acceptance.** A review-blocked mission whose fix stays inside its scope
reaches a new review verdict within 30 minutes. The review remains
independent: the reviewer never sees the executor's argument, only the
candidate and the criteria.

**Risks.** Fix iterations could loop. Cap them, for example at two, then
park with the findings.

## 8. On the Linux core: split the service

Today one long-lived service process hosts the API, planning jobs as threads
(`agentos/storage/service_jobs.py:103`), the Brain child and housekeeping.
The deploy driver is its parent, so a deploy-driver restart restarts the API.

At cutover, run separate processes under the core supervisor:

- **API.** Serves requests and reads read models only. It never runs model
  calls or long jobs.
- **Workers.** Planning and mission work, with their own connection pools.
- **Scheduler.** Section 5.
- **Deploy promoter.** Section 6.

Each has its own readiness check. This removes the thread-shared connection
class of bugs and makes "the API is up" independent of background work.

## 9. Order of work

| Step | Change | Why first |
| --- | --- | --- |
| 1 | Planning publication on prepare-then-commit (change 1, first slice) | Removes the worst lock holder; unblocks reliable planning for everything else |
| 2 | Lock-hold budget with stack capture, tests failing over budget | Finds the remaining holders mechanically |
| 3 | Scheduler with fixed goal lists (change 3, without query scope) | Restores throughput without an operator |
| 4 | Fix loop inside a mission (change 5) | Cuts correction cost on the work the scheduler now drives |
| 5 | Read models for the hot paths (change 2) | Makes every screen and the Brain fast as history grows |
| 6 | Promote the verified artifact (change 4) | Lands with the Fly release path, Idea 01M4ERX031SMMFTRZZ1KMVBVQC |
| 7 | Service split at cutover (section 8) | Natural moment; needs steps 1 and 5 |

Each step should fit the mission envelope: one deliverable class, at most
six writable files, or a short sequence of missions. Steps 1 to 4 deliver
most of the gain.

## 10. Not in scope

- Replacing PostgreSQL or the append-only graph. Both stay. This plan changes
  how they are written and read.
- Changing approval authority, the trust ledger or owner rulings. The
  scheduler exercises only authority that already exists.
- New product surfaces. Screens get faster; they do not change shape.

## 11. Questions for reviewers

1. Is the lock diagnosis complete? Are there long holders that are not
   planning jobs? The day-long holder capture running on jammy since
   2026-10-09 10:05 PT should answer this.
2. Which preconditions does each write path need for optimistic commit to be
   safe? List any path where a lost update would be worse than a retry.
3. Is there a proof that only the post-merge gate can run, which would make
   "verify once" unsafe?
4. Should goal scope by query (section 5) be allowed at all, or should goals
   stay explicit lists that the owner edits?
5. What cap and stopping rule should fix iterations have?
6. Which read models already exist and are trustworthy, and which hot paths
   still walk history after the 2026-10-08 sweep?

Write findings as a comment on issue #1168, or as a review note in
`corpus/reviews/` that names the section and the evidence.
