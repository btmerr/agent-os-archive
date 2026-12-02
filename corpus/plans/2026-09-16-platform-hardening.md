---
title: Platform hardening plan (2026-09-16)
source: repo
fetched: 2026-09-16
topics: verification lanes, landing gate, lock contention, recovery, throughput, hosting, remote hosts, fly workers
---

# Platform hardening plan

**2026-09-24 hosting amendment:** The private Linux core move and complete
local-host recovery are now specified in
[Persistent Linux core](2026-09-24-persistent-linux-core.md) and
[Backup and local recovery](2026-09-24-agent-os-backup-and-local-recovery.md).
Those documents supersede section 5c's former snapshots-only backup direction.
The remaining sections retain their dated evidence; inspect current code and
the graph before treating any historical item as unfinished work.

Written for Brian on 2026-09-16 after the overnight drain. It answers two
requests: comprehensive solutions for the six weaknesses diagnosed that
morning, and the three infrastructure moves he named (parallelism across
both Macs, Fly hosts as workers, the core service off the laptop). Each
section says what the problem is, what to build, how it is proved, and the
order. Implementation status below describes the original writing date, not
current task status. Only the graph records queued work.

## The evidence behind the six weaknesses

| Weakness | Evidence from 2026-09-15/16 |
| --- | --- |
| Narrow mission verification | Missions 2, 3 failed review on unproven criteria; mission 4 passed review and failed the composition gate on three undeclared modules; the doctor mission failed on an unverifiable closure clause. |
| Landing runs no gate | `test_prospective_merge_gate` red on main for an hour after PR #1007; `test_corpus` red since PR #997; `test_invariants` red after PR #1017; `test_review_verdict` red since PR #998. All found only when a later commit happened to select the module. |
| One statement budget for everything | Under a full gate plus a composition, reply jobs died with `worker_outcome_unknown` (lock timeout on `journal_heads`), the delivery tick cancelled every cycle, the Brain's sense failed once. |
| Opaque, owner-hungry recovery | A merge in flight answered "already recorded"; a lost reply job cannot be retried; the Brain in monitor mode only reports; one Goal target cost four owner taps. |
| Serialized, slow end to end | Build 45 min, review 10, composition 10, deploy 10, all on one Mac; eleven hand PRs consumed two hours of gate. |
| Noisy detectors | Wedged-idle at 15 s fires on model latency; "silent park" fires in the landing-to-gate gap. |

## 1. Verification lanes from impact, not from names

Problem. `spec_gate` requires the plan to run every test module it *names*;
the planner names the modules it will edit. What the change can break is a
different set, and the composition gate computes that set at delivery, when
it is too late.

Build.
1. Add `spec_gate._impacted_lanes(mission, repo_root)`: from the writable
   paths, the same impact selection the release gate and `test_impact` use
   (registry `focused_test_modules` of every touched module plus the
   bounded-addition selector), minus containment hazards, which stay deferred
   to the deploy gate.
2. Closure appends the missing lanes as verification commands (the remedy is
   deterministic, like `criteria_test_coverage`), records them in
   `planning_readiness_repairs`, and the evaluate check `impact_lane_coverage`
   blocks readiness until they are present.
3. The planner preamble states the rule once (version bump, pin update).
4. The overseer's criteria-confirmation prompt receives the harness's
   verification observations for exactly those lanes, so "passes on the
   candidate" is confirmable from evidence, not prose.

Proof. `test_spec_gate`: a plan that writes `agentos/idea_queue.py` is
closed with `tests.test_queue_groom` and `tests.test_work_product_api`
added; a hazardous module is deferred, not demanded; closure is idempotent.
Replay mission 4's spec through closure and assert the three modules
appear.

Expected effect. Mission 4's failure class disappears at planning time; the
review's `criterion_unverified` on process clauses disappears with #1018.

## 2. A focused gate at landing

Problem. `tools/fastlane.py mergepr` serializes the push but runs no test.
The deploy gate runs only planner-selected modules per commit. A module a
change breaks but nobody selected stays red on main until chance selects it.

Build.
1. `mergepr` runs `tools/release_gate.py --focused` on the composed head
   (main plus the PR) with the impact selection from section 1 over the PR's
   changed paths, before pushing. Red refuses the landing with the module
   names. There is no bypass option: no other `mergepr` flag lands the same
   red candidate, and the proof asserts that. An emergency override, if
   ever wanted, is a separate owner-authorized policy change with its own
   limits, not a convenience flag in this plan.
2. A nightly full-suite run on the exact deployed commit (the existing
   `evaluate_candidate_gate(full_suite=True)` path, Fly shards armed) pages
   through `operator_attention` when any module is red, naming the module
   and the commit that introduced it (bisect over the day's landings).
3. The deploy driver pages once per red module per commit; today it pages
   once per commit and hides the second module.

Proof. Land a PR that edits `agentos/invariants.py` without re-rendering the
document: `mergepr` refuses with `test_invariants`. The nightly run on a
fixture tree with one red module raises exactly one card.

Expected effect. A red module pages within minutes of its landing, not
hours; the next morning's status shows a green nightly.

## 3. Separate statement budgets and lock scopes

Problem. Every native transaction gets a 5 s statement timeout and a 4.5 s
lock timeout; a full gate makes even trivial statements exceed 5 s, and every
writer queues behind the workspace `journal_heads` row.

Build.
1. Per-caller budgets: planning jobs and the Brain's turns run with a 30 s
   statement budget and a 20 s lock timeout; delivery ticks, readiness and
   projections keep 5 s but use snapshot reads (done for deferrals in #1015;
   extend to `delivery_recovery_cards.latest`, watchdog observations, and the
   Brain's `sense` projection).
2. Retry after reconciliation, never by exception class. A planning or
   reply job that dies on `LockNotAvailable` or `QueryCanceled` may already
   have committed its effects: `planning_worker.run_claimed` invokes the
   handler before the lease renewal and the `JobStore.finish` transaction,
   and either of those can time out afterwards. The queue therefore
   reconciles before any retry, automatic or manual. If the handler's
   result is durable (the corrected spec or conversation turn carries this
   job id), the job settles from it. If the job holds a durable no-effect
   marker, it retries once after 60 s under a fresh claim. Otherwise it stays
   `worker_outcome_unknown` with the reason. Handlers record the job id on
   the effect so the settle check is exact.
3. Gate load shaping: the deploy gate and the composition gate share the
   host-load ceiling from #1009; a composition does not start while a deploy
   gate runs (one lock file, already the landing lock's job), and the
   worker's job dispatcher pauses new planning turns while load is above the
   ceiling.
4. Measure: a native proof holds the writer lock for 8 s in one thread and
   runs a snapshot read, a planning transaction and a delivery tick in
   others; the read and the tick complete, the planning transaction waits and
   completes, nothing raises `QueryCanceled`. For item 2, three timeouts are
   proved: before any effect (retries, handler runs once), after the
   handler's effects (settles, handler never runs twice), and while
   recording completion (settles likewise).

Expected effect. No lost reply jobs and no dead ticks during a gate.

## 4. Recovery that reports and recovers itself

Problem. Recovery state was opaque and each step needed a tap.

Build.
1. Done in #1015: merge-in-progress reporting and re-offering the door after
   a dead holder.
2. Job retry after infrastructure loss (section 3.2) and a `POST
   /jobs/{id}/retry` that reconciles a lost outcome itself when the job's
   effects are already durable (the corrected spec existed; only the outcome
   record was lost).
3. Goal-delegated replans: when a mission fails inside a delegated Goal
   target on a review or gate finding, the Brain's corrective replan and its
   approval are covered by the same delegation, bounded to two replans per
   target; the third raises the owner card. Today every replan and approval
   is a tap.
4. RECOMPOSE_BLOCKED gets its legal door (Idea 01KZJ9NHS7): unchanged
   reviewed head may request one new composition check; changed head
   re-enters verification and review; cancel performs the close-out. Align
   transitions, service, API and the app.

Proof. `test_brain_delegation`: two replans inside a delegated target need no
authorization, the third does. `test_recovery_eligibility` and the native
delivery proofs for the RECOMPOSE_BLOCKED door.

Expected effect. A Goal target that fails at review recovers without taps
until it has failed three times.

## 5. Throughput: parallel hosts and a hosted core

This section is the three infrastructure moves.

### 5a. Parallelism across both Macs (jammy and jamburgr)

Today. `hosts.json` declares jamburgr with two slots per engine and the
Xcode capabilities; the SSH runner lane works and the placement scorer
load-balances by running/declared capacity. Zero placements have ever
happened: the native `placement_blocker` refuses darwin-required missions
("owner Mac setup required"), overflow placement "still requires its own
native store", and jamburgr sleeps off the tailnet.

Build (Idea 01M2KA1E6S, made concrete).
1. Native remote dispatch, not only placement scoring. `service_launch.start`
   today allocates locally and invokes the local executor; `capacity_rules`
   requires a host-bound checkout, and `CapacityStore.transfer` requires the
   reserved Run to have a running `ProcessRegistry` entry on the same host
   and epoch. The native path therefore needs, in order: host and checkout
   binding on the Run, reservation transfer to the chosen host, a remote
   supervisor identity the registry can observe, poll and cancel over the
   SSH lane, candidate return (bytes and receipts) into the authoritative
   store, and restart reconciliation for a placement in flight when serve
   restarts. Only then does `placement_blocker` consult the same scorer as
   the legacy path, with a darwin-required mission eligible for any host
   advertising `macos` plus the required capability, local included.
2. Keep jamburgr awake and reachable: a launchd job on jamburgr runs
   `caffeinate -s` while a placement is active and `tailscale status` is
   probed before each placement; a host that fails the probe parks for one
   cycle, not for the day.
3. Capacity: local slots come from `engine.slots` policy; set jamburgr's
   declared slots to what its login can carry (two per engine is fine) and
   raise `admission.max_concurrent_per_repo` from 3 to 5 so two Macs can
   both build.
4. Prove it with one real placement selected explicitly: a small docs
   mission whose spec names `execution_host: jamburgr` (a Darwin requirement
   alone cannot pin jamburgr when both Macs satisfy it), delivered end to
   end, with the executing host, a reconnect after a serve restart, and the
   capacity release in evidence.

Proof. `test_remote_lifecycle` plus the native `service_launch` and capacity
proofs: an explicitly placed mission binds, transfers, runs, returns its
candidate and releases capacity on the declared Mac; an auth-canary death
parks only that pair; a serve restart mid-placement reconciles to the same
Run and host.

### 5b. Fly hosts as workers

Today. Fly runs Linux-clean gate shards under an all-or-local contract with
an image, app and region in the posture file and a token in the state root.
Engines are subscription CLIs, never API keys (owner ruling), and their
logins live on the Macs.

Build.
1. A Fly worker image: the gate image plus the engine CLIs (codex, claude,
   kimi, opencode) and the sandbox profile; no credentials baked in.
2. Credentials: an owner decision before any Fly execution. Fly app
   secrets are injected into every Machine of the app, so they are not a
   per-Machine lease, and stopping a Machine does not revoke the provider
   credential behind the secret. Device login and `setup-token` are not
   proven lease primitives either. A supported design must name an
   isolation unit that really is one worker (one Fly app per worker, since
   secrets are app-scoped), a provider-side credential lifecycle (expiry
   set at issuance, refresh owned by the Mac's keepalive job, explicit
   provider-side revocation when the worker stops), and two tests: a
   sibling worker cannot obtain the credential, and a revoked credential
   fails on reuse. Until the owner decides this, 5b stops after step 1 and
   steps 3 to 5 land behind a disabled host kind. The auth canary runs
   before any placement, exactly as on jamburgr.
3. `hosts.json` gains a host kind `fly` with `os: linux`, an app name and a
   Machine size; the SSH runner lane is replaced for that kind by the Fly
   Machines API (start, exec, copy candidate bytes, stop), behind the same
   `RemoteHost` protocol.
4. Placement: Linux-clean missions (no `macos` capability required) are
   eligible for Fly; darwin-required missions never are. Fly capacity is
   declared per engine in `hosts.json`.
5. Cost guard: a per-day Machine-minutes ceiling in policy; at the ceiling
   placement falls back to local and the watchdog raises one card.

Proof. A disposable proof against a stub Machines API for start, exec, copy
and stop; one real end-to-end mission on a Fly worker, delivered and
merged, with its host facts and cost in the receipt.

### 5c. The core service off the laptop

Today. serve, worker, PostgreSQL 18, the deploy driver and the watchdog run
on jammy under launchd; the phone reaches it over the tailnet; state root
is a local directory.

Target. A persistent host runs PostgreSQL, serve, worker, the deploy
driver and the watchdog; the Macs become execution hosts (5a) and Fly
becomes Linux capacity (5b). The phone keeps talking to the same tailnet
name.

Build, in order.
1. Choose the host: a Fly Machine with a volume in `lax` (same region as
   the gate app) running the core as one image, joined to the tailnet with
   the Tailscale sidecar, or a small always-on Mac at home. The Fly route
   keeps everything in one provider and gives a real volume snapshot; the
   home Mac keeps darwin proofs local. Recommendation: Fly for the core,
   both Macs as execution hosts.
2. PostgreSQL rehearsal, read-only: dump the local PG18 store, restore it on
   the host, and run the native restore verification plus the product
   projections against the copy. No production process switches its DSN in
   this step: the laptop's PostgreSQL stays the only authority and the only
   rollback source until the fenced handover in step 6, so a write that
   lands after the rehearsal dump is never lost. The rehearsal copy is
   discarded afterwards; step 6 takes a fresh capture under the fence.
3. State root split: the graph is already in PostgreSQL; blobs
   (`postgres/bodies`), the deploy checkout, retained run directories and
   required repository data move to the host's volume. Before cutover,
   implement coordinated database/artifact/configuration recovery points,
   encrypted independent storage, and complete local copies on jammy and
   jamburgr. Provider snapshots supplement these backups; they do not replace
   them. Restore all protected data on each Mac with the primary and volume
   unavailable. The historical legacy-backup cleanup does not remove this
   new recovery requirement.
4. One core Machine, one volume. PostgreSQL 18, serve (on 4747 behind the
   tailnet name), worker, the deploy driver and the watchdog run under one
   supervisor inside one Fly Machine that owns the single volume, with the
   PostgreSQL data directory on that volume. Fly process groups are not used
   for the core: each group runs in its own Machine and a volume attaches to
   one Machine only, so blob bodies, run directories and worktrees could not
   be shared. The deploy driver keeps its exact-main gate; gate shards run on
   the separate gate app as today; the mac-pinned parity lanes run on jammy
   through 5a. Splitting into a database service plus a shared-artifact
   service is a later, explicit decision if one Machine runs out of room.
   Proof: a body the worker writes is readable by serve, and a Machine
   restart returns the same authority (same database, bodies and deployed
   commit).
5. Push, tokens and secrets: keep server credentials out of the image and
   protect their recoverable versions in independent encrypted escrow.
   Provider secrets must not exist only in Fly secrets. Model subscription
   logins remain on owned execution hosts. Configure primary and local
   recovery endpoints before switching clients; do not clone a live tailnet
   identity across hosts.
6. Cutover as a single-writer handover. A landing freeze alone leaves
   serve, the Brain, planning jobs and the worker able to commit, so every
   producer on the laptop is fenced first (serve, worker, deploy driver,
   watchdog and any planning job stopped). Then the database and the
   immutable bodies are captured together, restored on the host, and the
   destination is verified (row counts, journal head, body digests; the
   native restore command is the recovery-set check, not activation).
   Only then do the hosted processes start under independent writer fencing
   and clients switch to the configured hosted endpoint, followed by doctor,
   readiness and one authorized task delivered end to end. Disable the old
   local primary's automatic writers last; retain local execution, the
   standby core runtime, complete backups, and recovery commands.
   Rollback is explicit about direction: before the host accepts its first
   write, rollback restarts the laptop processes on their untouched state;
   after the host has accepted a write, failback uses its latest qualified
   state by a fenced transfer or complete independent recovery set. It never
   restores the pre-cutover dump as current authority. If the old host cannot
   be positively stopped or fenced by the qualified lease protocol, local
   restore remains read-only until authority is resolved.

Proof. Each step has its own drill: the restore drill for 2, the
body-visibility and restart drill for 4, and for 6 one write issued at the
freeze boundary and one write after cutover that both survive the
applicable recovery path, plus one end-to-end mission.

Constraints to respect. Subscription CLI logins remain the only engine
auth. Darwin proofs (iOS, simulator, Xcode) stay on the Macs. The
production graph is append-only; the move is a restore, not a rewrite.

## 6. Quiet the two noisy detectors

1. Wedged-idle: sample stdout size and CPU across 60 s, not 15 s, and
   require the engine's own stream to be silent (no model turn in flight);
   a run that has an open provider request is never wedged-idle.
2. Silent park: the watchdog's `silent_park` waits one full gate cycle
   (two ticks after a landing) before it fires, and clears itself when the
   gate starts.

Proof. `test_infra_watchdog` and the supervisor liveness tests with the
new windows.

## Order and sizing

| Step | Size | Blocks |
| --- | --- | --- |
| 1 impact lanes | 1 PR | mission failures at review and gate |
| 2 landing gate | 1 PR + nightly job | red main |
| 3 budgets and lock scopes | 2 PRs + native proof | lost jobs, dead ticks |
| 6 detectors | 1 PR | noise |
| 4 recovery | 2 PRs (delegated replans, RECOMPOSE door) | owner taps |
| 5a two Macs | 1 mission + host setup | idle capacity |
| 5b Fly workers | image + 2 PRs + one real run | Linux capacity |
| 5c hosted core | 6 steps over a week | laptop dependency |

Steps 1 to 3 and 6 are the health work and fit in one day of hand PRs.
Steps 4 and 5a need the Brain and jamburgr awake. Step 5b needs a
decision on credential leasing. Step 5c needs the owner's choice of host
and a freeze window.

## Revision history

- 2026-09-16, after the owner's review of PR #1023: removed the landing-gate
  bypass; job retry now follows effect reconciliation; 5a covers native
  dispatch, transfer, return and restart reconciliation with explicit host
  selection; 5b's credential lease is an open owner decision that blocks Fly
  execution; 5c uses one core Machine with one volume and a fenced
  single-writer cutover with direction-aware rollback.
- 2026-09-16, after the owner's re-review on PR #1025: 5c step 2 is a
  read-only rehearsal with no production DSN switch; the laptop store stays
  the sole authority and rollback source until the fenced handover.

## Owner decisions (2026-09-16)

- 5b credentials: one Fly app per worker, so the app-scoped secret reaches
  exactly one Machine. The provider-side expiry, refresh ownership and
  revocation tests in 5b.2 still apply; Fly execution unblocks once they
  pass.
- 5c host: the core runs on Fly (one Machine, one volume, in lax). The
  freeze window is agreed when step 6 is ready.
- Legacy backups: delete everything except the SQLite pre-cutover set.
- The Tailscale split-DNS attribute is dropped; phone and iPad push work
  after the native APNs cutover.

## Recovery requirement added by Brian (2026-09-24)

Local hosts must be able to restore Agent OS and all protected data after
loss of the Linux container and its volume. Keep all data categories,
independent local payload copies, required recovery keys/software, and
single-writer activation. The proposed five-minute RPO and 60-minute RTO are
targets pending qualification and the stated data-loss preference. The new
plan does not silently re-enable the old automatic backup scheduler.
