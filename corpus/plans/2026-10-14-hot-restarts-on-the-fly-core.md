# Hot restarts on the Fly core (2026-10-14)

Brian asked for a plan, approved before code, so a core release or crash no
longer throws away work in flight. This supersedes the design in backlog Idea
`01M3T2H6A1ZRR7FGVR5SBG925F`. That Idea was written for the Mac service: detached
supervisors that outlive the service, `SO_REUSEPORT` handover, `tools/deploy.sh`.
None of that fits the core. A release replaces the Machine image, so every
process on the core stops.

## What a restart costs today (2026-10-14 evidence)

- Planning: 30 of the last 40 failed planning jobs were
  `planning.reconciled_without_proposal`. A restart cut off the turn on every
  attempt (4 of 4). Each attempt is a 10 to 15 minute model turn.
- Releases starve: the release driver defers while any planning job is active
  (`planning_jobs_active`, `agentos/deploy.py:2733`) or any mission is verifying
  or reviewing (`verifying_reviewing_active`, `agentos/deploy.py:253`). With the
  Brain on, that is almost always. Brian paused the Brain twice today to let a
  release through.
- Verification and review: an interrupted stage raises an owner card ("resume
  once, keep paused, or abandon", `agentos/storage/pipeline_choice_service.py`).
- Startup: the worker's startup barrier took 5 to 13 minutes after each
  release. Part of that was the settlement reconcile holding the commit-order
  lock 2 to 25 s per mission, fixed in `30dc3121`. The rest is not yet measured.

## The key fact: the work is not on the core

Executor runs and planning turns run on the Fly worker Machines. Verification
runs in check cells. A core release does not stop those Machines. The work
continues and often finishes. What is lost is the core's knowledge of where it
is. For planning turns that location exists only in memory: the remote working
directory `/var/tmp/agentos-oracle-<uuid>` is held in
`FlyOracleTransport._turn.root` (`agentos/oracle/remote_turn.py:113`). After a
restart, reconciliation cannot find the turn, records "fenced without proposal",
and a retry starts a new turn from scratch.

So the plan is **re-attach, not keep alive**: write each remote work item's
location down durably when it starts, and have the restarted core collect it.

## Steps

Each step is one bounded change with its own proof. The steps are ordered by
value; 1 removes most of today's loss.

### 1. Re-attach to remote planning turns

- When a turn launches (the existing `on_launch` callback), record its remote
  identity on the job attempt: host, Machine id, turn root, request digest and
  launch time. Use the existing job-details record, not a new store.
- On restart, planning reconciliation (`agentos/storage/planning_reconciliation.py`)
  first polls that root (the existing `_POLL` program):
  - finished: collect the transcript and continue publication exactly as a
    live turn would;
  - still running: resume polling under the new worker's claim;
  - root gone or unreadable: today's "fenced without proposal" path, unchanged.
- Idempotency: publication stays keyed by the job and attempt, so a collected
  turn can never publish twice.
- The idle stopper already keeps a Machine with an active or uncollected turn
  (`_IDLE_PROGRAM`). Keep that, and cap uncollected age as it does today.
- **Proof:** hermetic tests with a fake Fly transport cover finished, running
  and vanished turns across a simulated restart. A Postgres proof shows a
  restart between launch and finish publishes exactly one proposal.
- **Files:** `agentos/oracle/remote_turn.py`, `agentos/oracle/planner.py`,
  `agentos/storage/planning_reconciliation.py`, `agentos/storage/job_details.py`,
  and tests.

### 2. Confirm executor-run adoption on Fly, then stop deferring for it

`agentos/storage/launch_recovery.adopt_remote` already re-attaches a placed run
from the Run's recorded host facts. That code was written against the SSH lane.
Prove it on the Fly transport with a disposable proof: start a fake placed run,
restart the service, and confirm it is adopted and its pipeline continues. Fix
whatever the proof finds. No new mechanism is planned here.

### 3. Resume an interrupted verification or review without an owner card

A verification is deterministic: re-running the same commands on the same
candidate is safe. Change the interruption path so the first interruption of
a verification or review stage resumes automatically once, under the existing
resume code, recording the same `recovery.pipeline_resumed` event. Raise the
owner card only if a second interruption hits the same stage. A check cell
abandoned by the restart is destroyed by its existing auto-destroy and idle
stopper.

- **Proof:** tests with an interruption between verification commands show one
  automatic resume and no card, and a second interruption raises the card.
  The resume refuses if the candidate changed.

### 4. Release without waiting for adoptable work

Once steps 1 to 3 hold, remove `planning_jobs_active` and
`verifying_reviewing_active` from the release deferrals. Keep deferring for core-local work
whose interruption has an uncertain external effect: a landing push or a
GitHub delivery in progress. Those are short. Keep the host-load and disk-floor
deferrals.

- **Proof:** release-driver tests show a release proceeds with an active
  planning turn and an active verification, and still defers during a push.
- **As built:** a delivery in flight is an access-broker intent Receipt with
  no result yet, younger than 10 minutes (`delivery_deferral`,
  `agentos/storage/deploy_state.py:delivering`). It must hold the release
  because its access grant expires 5 minutes after issue, sooner than the
  core comes back. Landing pushes run on the landing Mac, not the core.
  The Mac service keeps both old deferrals.

### 5. Measure and shorten the startup barrier

Record the duration of each startup phase per release, using the existing
heartbeat `startup` phases. Set a target of under 2 minutes from the core
Machine starting to dispatch resuming. Fix the slowest phase found. Measure
first; nothing here is speculative work.

- **Measured (release of 5c5ffb09, 2026-10-15 00:13 UTC):** Machine start
  00:13:53, worker start 00:14:08, canaries done 00:14:11, startup barrier
  open about 00:24:00: about 10 minutes. The reconcile phase took about 9.5
  minutes. All of it was historical Idea settlement in the base project: about
  20 planning Ideas, each decided inside a writer transaction that held the
  commit-order lock 5 to 83 s (`database-performance/long-holds.jsonl`).
  The other seven project workers waited on that lock and retried
  (`journal_heads ... FOR UPDATE`: 851 calls, 30 lock timeouts). Every
  release since 2026-10-12 shows the same pattern.
- **As built:** settlement left `service.reconcile` and runs after the
  barrier, in the worker's background recovery thread after pipeline
  recovery. It decides each Idea in a read snapshot first and takes the
  writer lock only to settle. Each startup phase's duration stays in the
  worker heartbeat (`startup.durations`, `completed_at`, `total_seconds`,
  `machine_started_at`), and `/api/v1/readiness` reports it as
  `worker_startup`.

### Out of scope, recorded

- **API availability during a release.** The single core Machine is down for
  about 1 to 2 minutes per release, and clients (iOS app, MCP) see 502s. A
  standby core Machine with a takeover is a separate, larger decision.
  Clients already retry.
- **Fly worker restarts.** These are not caused by core releases, and an
  image rollout is an operator step done at an idle moment.

## Acceptance for the whole plan

On the live core, with the Brain on:
- a release during an active planning turn loses no turn: the job finishes
  on its first attempt;
- a release during verification raises no owner card;
- releases no longer wait on planning or verification;
- the planning-job failure rate from restarts drops from today's 30 of 40 to
  near zero over one day of normal work.

Report the before and after counts from graph Events.
