---
title: "Claude Fable 5.1 review of the 2026-10-09 architecture plan"
source: read-only Claude Fable 5.1 review agent against origin/main 72e07715, 2026-10-09
fetched: 2026-10-09
topics: architecture, review, database, locking, scheduler, release gate, read models
kind: historical
corpus_status: current
applies: planning
---

# Claude Fable 5.1 review: architecture changes for speed, reliability and real autonomy

Reviewed plan: `corpus/plans/2026-10-09-architecture-for-speed-and-autonomy.md`. Verbatim review output follows.

**Summary.** The plan's code citations are accurate, but three of its central readings are wrong or overstated, and each one changes a remedy. First, the long lock holder is the amendment path only: `planning_amendments.amend` and `brain_planning.retry` hold the commit-order lock across git work, while plain `reply`, `new_idea` and `plan_queued_idea` do not. Second, the "two gates" picture is stale: the landing gate already writes a receipt and the deploy gate already reruns only what landing deferred, so Change 4 is mostly done and the real cost is the deferred set (smoke, `tools/*` proofs, hazardous modules). Third, the Brain already has a backlog-wide scope mode (repository autopilot), and the in-mission fix loop the plan proposes was deliberately retired on 2026-08-02 with a test that enforces "failed efforts stop once." The plan also does not notice that a versioned, incremental projection mechanism already exists for missions. The five root causes are mostly right; the remedies should be narrowed to the paths the code actually shows, and Change 5 needs a decision record before it is built. My ordering: lock-hold budget with stack capture first, then the amend/retry conversion, then the scheduler with fixed lists. Drop Change 4 as written and replace it with "move the deferred checks into landing." Biggest risk: optimistic commit on paths whose preconditions are not yet listed.

---

## 1. Factual claims, checked against the code

| Claim in plan | Verdict | Evidence |
| --- | --- | --- |
| Every write takes `journal_heads ... FOR UPDATE` in `require_project` (`database.py:257`) | Correct | `agentos/storage/database.py:249` (def), `:257` (FOR UPDATE), `:261` (remembered until commit). The wait is widened to `database.budget.commit_order_lock_ms` = 15 s (`database.py:294-320`, `agentos/policy.py:558`). |
| Through `ProjectGraph.transaction()` (`project_graph.py:118`) | Correct | `agentos/storage/project_graph.py:117-122`. |
| `amend` opens that transaction and then calls `_advance` (`planning_amendments.py:195`) | Correct | `agentos/planning_amendments.py:195` opens it, `:239` calls `planner._advance`. One level up, `planning_amendments.reply` opens the same transaction (`:113-118`), and `Service.reply` with amendments routes there (`agentos/service.py:4359-4362`). Nested calls share the outer connection (`database.py:181-197`). |
| `_advance` runs readiness checks, git work and full-graph reads inside it | Partly overstated | Git: `_readiness_verdict` (`agentos/oracle/planner.py:2669-2672`) calls `spec_gate.evaluate`, whose `_base_freshness` runs four git subprocesses (`agentos/spec_gate.py:102-117`). Full-graph reads: in fast mode (`policy.py:1329-1331`; production runs fast) `prior_art` and `verify_integrity` are skipped (`planner.py:2796-2822`). No model call happens inside the lock: `amend` passes `correction=None`, and the `prepared_mission` branch raises instead of retrying (`planner.py:2759-2762`). The 312 s hold is git plus graph reads plus Python time, not a model turn. |
| "Convert the known long holders first: `amend`, `reply`, `plan_queued_idea`" | Overstated | Only the amendment path and `brain_planning.retry` (`agentos/brain_planning.py:212`) wrap `_advance` or planning work in a write transaction. Plain `Planner.reply` (`planner.py:2266`), `Planner.start` (`planner.py:2026`), `Service.new_idea` (`service.py:4070-4092`) and `queued_planning.run` (`agentos/storage/queued_planning.py:36`) call the planner with no outer transaction; each `put_node` opens its own short one (`project_graph.py:149-151`). The planning worker does not wrap the handler (`agentos/storage/planning_worker.py:69-77`). The first slice should name `planning_amendments.amend/reply` and `brain_planning.retry`. |
| `received 2 results` means two threads used one connection with an open server cursor (`query_pages.py:13`) | Unverified | `complete_rows` is at `agentos/storage/query_pages.py:13-19`. The connection is thread-local (`database.py:102`, `:181`), so sharing needs a specific leak. I checked the lease thread (`planning_attempt.py:19-30`, separate transactions), the settlement queue (`ideas.py:159-166`, inside its transaction) and lock ordering (`service_jobs.py:61-85`, `browser_jobs.py:118`, all Python-lock-then-database). None shares a connection. No fix or test exists (`rg "2 results"` finds only `tests/test_db_cost_report.py:88`). The remedy the plan proposes ("each thread gets its own connection") describes today's design. Find the sharing path first. |
| Brain scope comes only from IDs named in the goal or work it created (`brain.py:1433`, `:1354`, `brain_delegation.py:2105`) | Incomplete | `_goal_target_nodes` is at `agentos/brain.py:1433`; `_record_goal_target` is defined at `:1324`, called at `:1357` and `agentos/brain_delegation.py:2105`. But `_goal_target_nodes` also calls `goal_cohort_targets` (`brain.py:1437`), which for a repository-scoped goal adopts every owner-queued Idea head (`agentos/brain_autopilot.py:62-66`, `:121-150`), capped at 60 (`:31`, `:68-69`; `brain.py:1571`). A "drain the backlog" goal already exists as `/autopilot`. The goal that drained two IDs was an exact-scope goal, which worked as designed. |
| The Brain reported "under the cap of two" | No such cap in code | No two-mission cap exists in `brain*.py`. The only twos are `engine.slots` defaults `claude=2,codex=2` (`policy.py:378-380`); the per-repo cap is 3 (`policy.py:376`). The Brain either read the engine slot count or invented the cap. Check the turn record before building a scheduler around it. |
| Planning jobs run as threads in the service (`service_jobs.py:103`) | Correct | `agentos/storage/service_jobs.py:103`. |
| A second 45-to-60-minute gate runs on main | Overstated in shape | The landing gate records a receipt bound to commit and tree (`tools/fastlane.py:951-985`; `agentos/release_checks.py:353-409`). The deploy gate narrows its selection to what the receipt did not cover (`agentos/deploy.py:620-625`, `:751-770`) and is focused, not full (`deploy.py:34`, `:597`; `.claude/skills/agentos-deploy/SKILL.md:150-151`). What only the deploy gate runs: `SMOKE_CHECKS` (`release_checks.py:26-31`; `tools/release_gate.py:507-509`) and everything landing deferred, which is every `tools/*` proof and every hazardous module (`release_gate.py:498-505`; `agentos/verification_preflight.py:1407-1421`, `:631`, `:648`). Those are the slow ones: postgres proofs get 600 s each, one serial (`release_gate.py:37-49`). |
| 50b4e7f0 added the image stamp | Correct | The commit adds `build-stamp.json` with commit and tree (`agentos/server.py` hunk, `IMAGE_BUILD_STAMP`). |
| 598517ed fixed the stale obligation contract | Correct | Commit body matches the plan's description. |
| fb6d6ada, 6dca32be, c6f03baa, a99bc688 were deploy-gate repairs | Correct | Subjects match: clock pins, extended budget, selector stub memo, read-sweep repair. |
| Batching commits 03a6fac5, 2951a237, 9977ae4a, d71e7151, f42d4b7a | Correct | All exist with matching subjects, dated 2026-10-08. |
| Read models: "some exist already (`job_current`, mission rows)" | Understated | `job_current` is a view over `jobs` and `job_attempts` (`agentos/storage/schema.py:270-272`). `missions` is a real current-state table (`schema.py:79-87`) written by the workflow reducer (`storage/workflow.py:35`, `:138`). `mission_views` plus `projection_generations` (`schema.py:123-137`) is a versioned, incremental, rebuildable projection with generation swap (`agentos/storage/projections.py:1`, `:12-17`, `:50-70`), driven today only by the CLI and restore (`agentos/projection_cli.py:49-54`; `storage/recovery_restore.py:318-319`). The plan proposes to build the pattern that already exists. |
| `tests/test_route_statement_budget.py` is the start of hot-path declaration | Correct, with a gap | It counts statements per route (`tests/test_route_statement_budget.py:10-13`, `:61-80`). It does not fail on a `complete_*` cursor. Budgets today: `brain_status` 200, `missions` 474 against a 120 target still pending (`:63`, `:76-80`), `backlog` 74, `decisions` 71. |
| The deploy drain observation walks history | Wrong | It reads the `missions` table (`agentos/storage/deploy_state.py:38-47`; `storage/worker_projects.py:73-81`). |

Two facts the plan omits:

- The in-mission fix loop was retired on 2026-08-02 (`fa1985ef Retire automatic corrective runs`). `tests/test_fix_budget_continuation.py:1` enforces "Failed efforts stop once; legacy budgets cannot start corrective work." The `(REVIEWING, RUNNING): {"fix_run"}` transition is replay-only (`agentos/transitions.py:81`, `:88`, `:188`) and `sunsets.py:55-67` drops it at the epoch-3 cut on 2026-11-01. Today a review block routes to `replan` with `retry_pipeline` ineligible (`agentos/recovery_policy.py:168-178`), and the replan is anchored to the retained candidate commit (`agentos/service.py:4608-4655`).
- The binding reviewer already receives the executor's decision ledger as untrusted rationale (`agentos/overseer.py:153-159`, `:1257`). The plan's acceptance line "the reviewer never sees the executor's argument" is stricter than the current reviewer.

## 2. Is the diagnosis right?

Mostly yes, with these corrections.

**Root cause 1 (slow work inside transactions) is real but narrower.** The code shows two holders, not a class: the amendment path and the planning retry. Both exist for a stated reason: "a concurrent approval cannot slip between the source check and supersession" (`planning_amendments.py:111-112`). That is a correctness need, which the prepare-then-commit design must preserve with an explicit precondition. There are 126 other `graph.transaction()` sites outside storage (`service.py` 18, `oracle/jobs.py` 8, `attention.py` 6, ...). The plan assumes planning jobs are the only long holders. It has not measured the rest. Step 2 (hold budget with stack capture) is the instrument that answers this; it should run before, not after, the conversion.

**Root cause 2 (history walks) is real.** Evidence in the Brain hot path: `_record_goal_target` and `_goal_target_nodes` each scan Events of a kind (`brain.py:1331-1341`, `:1440-1443`; `graph.py:801-803`; `node_scans.events`), `_idea_family_ids` walks `supersedes` neighbors per Idea (`brain.py:1461-1476`), and `owner_idea_heads` reads every Idea for the repo and calls `neighbors` per Idea (`brain_autopilot.py:138-150`). The board then does per-row summaries and neighbor walks (`service.py:12312-12366`). Statement counts confirm it (brain_status 145-200 per call).

**Root cause 3 (model on the critical path) is half right.** The Brain is on the critical path for planning and approvals by design (approval never graduates, `brain_trust.py:59-65`). But the "cap of two" and "waiting on the corrective reply" were not mechanical limits. There is a simpler explanation for both idle days: an exact-scope goal with two IDs behaved as specified, and the corrective reply is a graduating action (`brain_trust.py:203-204`) that the model declined to take. The scheduler is still worth building, but the plan should test the cheaper hypothesis first: switch the goal to repository autopilot and watch for a day.

**Root cause 4 (two gates) is stale.** The receipt and narrowing already exist. What remains is the deferred set.

**Root cause 5 (costly corrections) is real.** The cost is a planner turn plus a fresh run. But the plan should explain why the retired auto-fix loop failed before proposing a new one. The commit bodies are bare; the test docstring is the only recorded rationale.

**Missed causes.** The spec staleness problem (every landing makes pending specs stale) comes from `_base_freshness` blocking on writable-path overlap (`spec_gate.py:117-131`). A scheduler can rebase mechanically, but the cheaper fix is to let a disjoint-but-stale base pass at approval and rebase at execution, which the gate already classifies as a warning (`spec_gate.py:132-133`). The plan does not consider this.

## 3. The five changes and the split

### Change 1: small, instant writes

Right fix for the two holders. Wrong scope if applied to "every write path" before measuring.

- **What breaks.** The amendment path's reason to hold the lock is to make "source check then supersede" atomic against a concurrent approval. Under optimistic commit the precondition must be "conversation head is still `expected_conversation_id` and the mission row is still in the pre-approval state set" (`planning_amendments.py:199-203`), checked inside the short commit. If the precondition only checks the journal head, a Decision answered during prepare would be superseded silently. That is a lost update that matters.
- **Hardest part.** `_advance` publishes Mission and Decision nodes and edges in sequence (`planner.py:2787-2822`, `:2846-2866`). Prepare must build all of them as records and commit them in one append. The `_evidence_pack` and `_spec_shape_pack` reads can be stale by the time of commit; that is acceptable, but say so.
- **Cheaper change.** Move the git work out of the lock without redesigning the storage API: run `spec_gate.evaluate` before opening the transaction, pass its verdict in, and re-check only the base commit inside. That removes the 312 s class with a two-file change. Then measure the next holder with step 2.
- **Connection per thread.** Already true. Do not spend on it until the "2 results" path is found.

### Change 2: read models

Right direction, wrong starting point. Build on `projections.py`, not on a new `commit()` hook.

- **What breaks.** Two writers for the same fact. The `missions` table is already written live by the reducer; `mission_views` is rebuilt offline. If a new Ideas read model is written in `commit()` and also rebuilt by `catch_up`, the two can disagree. The plan's startup sample check is good; make it compare the live table against the generation, which the generation machinery already supports (`projections.py:12-17`).
- **Hardest part.** Ideas have no table; they live as graph nodes with `query_payload` (`summary_reads.py:87`). The Idea family (`supersedes` chains) is the walk that costs the most in the Brain. An `idea_heads(family_root, head_id, status, owner_root_creator, repo_root)` table removes `_idea_family_ids` and `owner_idea_heads` at once.
- **Cheaper change.** Add that one table, and a per-goal `goal_targets` table replacing the Event scans at `brain.py:1331` and `:1440`. Those two cover the Brain board. Leave app routes to the statement budget already in place.
- **Test gap.** Extend `test_route_statement_budget.py` to fail on any `DECLARE` (server cursor) in a declared hot path. It already counts them (`:10-13`).

### Change 3: deterministic scheduler

Right fix for throughput, but two rows in its table are not mechanical.

- **"Approve it"** is never-graduating (`brain_trust.py:59-60`). Approval needs an owner-answered delegation grant per goal (`brain_autopilot.py:93-104`). A scheduler may call the same grant path the Brain uses today and nothing wider. The plan says this; the design must cite `classify_action` as the gate.
- **"Rebase the spec mechanically; recompile its contract."** This is the 598517ed class. It is safe only if the rebase re-runs `_base_freshness` and refuses on writable-path overlap. Otherwise it approves a spec against files that moved.
- **Goal scope by query.** Repository autopilot already resolves scope "from the graph on every sense" (`brain_autopilot.py:6-9`). A query is a filter over that cohort. The owner-visible ordered list is the new part and is worth having.
- **Cheaper change.** Run the existing `/autopilot` with a 20-Idea queue for 24 hours. If two missions stay in flight, the scheduler's first row is already met and the remaining rows (reconcile, infra retry, rebase) can land as watchdog ticks, which exist (`agentos/storage/watchdog.py`).

### Change 4: verify once, promote the artifact

Rework. The dedup exists. The real work is to move the deferred checks into landing:

- `SMOKE_CHECKS` (product smoke, release mission, postgres CLI startup, wrong-digest refusal) run only in deploy context because they need a served process (`release_gate.py:2`, `:453`).
- `tools/*` proofs and hazardous modules are deferred because contained verification cannot run them (`verification_preflight.py:1408-1414`).

The landing gate on the Fly shards can run them if the shard image carries PostgreSQL 18 and the smoke's process group rules (`release_gate.py:182`). That is the whole change. "Promote the artifact" is then a small driver change: the receipt already binds commit and tree.

- **Interaction effects between two landed commits.** `landclean` composes on current `origin/main` (`fastlane.py:245`, `:1170-1185`), so the landing gate already runs on the merged tree. No proof depends on a second composition.
- **What breaks.** A landing receipt is keyed by commit and tree. A later merge changes the tree, so the receipt is void and the full focused set reruns (`release_checks.py:386-409`). That is correct behavior; the plan's "promote the newest artifact that descends from the live one" must keep the tree check or it promotes an image whose receipt no longer matches.
- **Flaky proof quarantine.** Good. `fb6d6ada` shows the class.

### Change 5: fix loop inside a mission

Do not build this until the 2026-08-02 retirement is answered. The system has a test that asserts the opposite behavior and a sunset that deletes the transition in three weeks.

- **What the plan must show.** Why the retired loop looped (the 2026-08-23 scorer saga ran eight rounds, `service.py:4617-4619`) and why a two-iteration cap on the retained candidate avoids that. The current replan path already anchors to the candidate commit; the saved cost is the planner turn, about 18 minutes.
- **Review independence.** The reviewer sees the candidate, the criteria and the executor's ledger. A fix iteration adds a second ledger. Keep the reviewer blind to the first review's text; a reviewer who reads its own prior findings tends to confirm them.
- **Cheaper change.** Keep the replan but make it mechanical: when the block is review-shaped and the findings fit inside writable paths, the scheduler creates the corrective reply itself (it is a graduating action, `brain_trust.py:203-204`) with the recorded context. No new state transition, no sunset reversal.

### Section 8: service split

Right, with one constraint the plan does not name. The writer fence is "one live holder" per workspace (`agentos/storage/writer_fence.py:1`), not yet wired in (`:4-7`). Four writing processes need the lease scoped to the core Machine, with each process a sub-holder, or the fence must become per-role. Decide this before the split. The core plan already assumes one supervisor and one accepted writer (`corpus/plans/2026-09-24-persistent-linux-core.md:60`, `:91`, `:111`).

## 4. Answers to the six questions

**Q1. Is the lock diagnosis complete?** No. Two holders are known from code: `planning_amendments.amend/reply` and `brain_planning.retry`. The other 126 sites are unmeasured. The day-long capture is the right tool; step 2 of the plan is the permanent version. Note that a reader can also hold the lock: `brain_planning.retry` opens a snapshot and a write transaction together (`brain_planning.py:212`).

**Q2. Which preconditions make optimistic commit safe?** Amendment: conversation head unchanged and mission state still in `{SPEC_READY, FAILED, RECOVERY_REQUIRED, RECOMPOSE_BLOCKED}` (`planning_amendments.py:199-203`). Planning retry: job version unchanged and attempt count as expected (`brain_planning.py:218-220`). Idea retirement: head unchanged, no active job, no live family mission (`ideas.py:123-133`). Paths where a lost update is worse than a retry: approval answers (a superseded Decision must not be answerable), effect claims (`effects` table, `schema.py:98-108`), and anything the writer fence protects. Those should keep the lock.

**Q3. Is there a proof only the post-merge gate can run?** Yes, today: `SMOKE_CHECKS` and every deferred `tools/*` proof and hazardous module (`release_gate.py:498-509`). None is impossible to run at landing; they need an uncontained host with PostgreSQL 18 and a process group. So "verify once" is safe once the Fly shards carry those, and unsafe before.

**Q4. Should goal scope by query be allowed?** Yes, because it already is, as repository autopilot with an owner grant (`brain_autopilot.py:1-13`). Add the ordered, editable list. Keep the exact-scope mode for goals that name IDs.

**Q5. Fix iteration cap and stopping rule.** If built: two iterations; stop when findings repeat, when the diff touches a path outside writable paths, or when verification adds a new red. Record each iteration as a graph Event. But first answer the retirement.

**Q6. Which read models exist and which hot paths still walk history?** Exist and trustworthy: `missions` (live, reducer-written), `jobs`/`job_current`, `effects`, `conversation_bindings` (`schema.py:277-281`), `mission_views` (rebuild-only). Still walking after the sweep: Brain goal scope (`brain.py:1331`, `:1440`, `:1461`), autopilot cohort (`brain_autopilot.py:138-150`), board per-row summaries (`service.py:12316`, `:12335`), `work_reads.py:46-57`, `summary_reads.py:33-77`, `brain_planning.py:21-33`, `brain_reads.py:135`, `idea_queue_reads.py:95`, and the missions route at 474 statements (`test_route_statement_budget.py:76`).

## 5. Order of work

Change it:

1. **Step 2 first** (hold budget with stack capture). It is small, it runs in production, and it tells you whether step 1 is one slice or ten.
2. **Step 1, narrowed** to `amend/reply` and `brain_planning.retry`, done as "git before the lock" rather than a new storage API.
3. **Step 3, fixed lists** as planned, after a one-day autopilot trial.
4. **Step 5 (read models)** before step 4 (fix loop), and scoped to two tables: Idea heads and goal targets. The Brain is slow because of these two walks; the fix loop does not help a Brain that takes 25 s to read its board.
5. **Step 6 reworked** to "move deferred checks into the landing shards."
6. **Step 4 (fix loop)** last, and only with a written answer to the 2026-08-02 retirement.
7. **Step 7** as planned, with the writer-fence decision first.

## 6. Verdict

**Do first:** the lock-hold budget with stack capture; git-before-the-lock in the amendment and retry paths; the two Brain read models (Idea heads, goal targets).

**Drop or rework:** Change 4 as written. The receipt and narrowing already exist; the work is to move smoke and the deferred proofs onto the landing shards. Change 5 should not start until the retired auto-fix loop's failure is explained in the plan.

**Biggest risk:** converting write paths to optimistic commit without a per-path list of preconditions. The amendment path holds the lock for a correctness reason. A loose precondition there silently supersedes an approval that was answered during prepare.
