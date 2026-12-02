# Core autonomy workstream (2026-10-12)

Objective: the Fly core carries missions end to end without an operator in
the loop. PR #1235 merged from the core on 2026-10-12 (commit 8d23d59e), but
the merge was triggered by hand and three red modules on main went unseen by
narrow landing gates for two days. This workstream closes those gaps.

Owner: Brian. Coordinator: the Claude session that ran the cutover. Workers:
one agent per item, each in its own worktree, landing through
`tools/operator.py land`. Core releases, credentials, hosts.json and data
deletion stay with the coordinator.

## Items

| # | Item | Worker | Status |
|---|------|--------|--------|
| 1 | Core merges a DRAFT_READY mission on its own (automerge under the standing grant), zero touches | agent automerge | PROVEN 2026-10-12: mission 01M4RHY6ASZFMTKFRY3YN8JKDH, PR #1237, merged 17:39 UTC as 5b1e97ef, zero touches after `run`. No code change. PR #1235's automatic attempt had fired and was blocked by a red gate; the automatic path is one-shot per reviewed head by design (delivery_recovery_cards.py:72-87, delivery_request.py:142-151). Owner ruling wanted: re-arm a blocked automatic merge when main moves? |
| 2 | Full gate on current main, every red read and fixed or parked with evidence | agent full-gate | GREEN on 199d72b3 (387 modules, 944 s; verdict under verification-evidence/deploy/diagnostics/). 11 reds in 8 modules on c61c4df6, all test hygiene or stale fixtures, fixed in 8 commits (aea35f55..26b7a1c9), nothing parked. Note: the "green" 5001a8ae verdict was a focused 11-check run, not a full suite; Fly shard logs keep only the first traceback per Machine. |
| 3a | `fly_exec.enabled` on the core | coordinator | already true in the core's policy.json (verified 2026-10-12) |
| 3b | Writer fence: core only | coordinator | already in effect: jammy holds `writer-handover.json`, nothing listens on its 4747 (verified 2026-10-12) |
| 3c | Client defaults off jammy | agent client-defaults | landed 42e75017: `AGENTOS_PUBLIC_URL` fallback, TUI base, iOS `defaultBaseURL`, docs; iOS proof `source_digest` advanced, Settings-screen captures still show the old URL and need a recapture (coordinator, simulator rig) |
| 3d | Checkpoints strip token files; restore re-seeds | agent checkpoint-tokens | landed c8191a46, awaiting core release. Export withholds agent-token, claude-oauth-token, fly-api-token, grok-api-key, secrets/ (`EXCLUDED_CREDENTIALS`), records them in the manifest; restore prints a re-seed row per entry; docs/OPERATIONS.md "Credential files a checkpoint withholds". DSN files were never packed. |
| 3e | Fly engine revocation tests | coordinator (touches live Fly logins) | not started |
| 3f | Automatic core deploy and worker image rebuild | unassigned (needs a design: the core cannot safely redeploy itself) | not started |
| 4 | Readiness relay answers from a cached status; watchdog front_door 403 on the core | agent core-health | landed fe9a2292, awaiting core release. Real cause of the flaps: serve's own readiness route answers 503 for ~15 s each minute because it takes 0.3-4 s on the core against a 100 ms latency SLO (`readiness_projection`, agentos/server.py); the relay now answers from probes at most 45 s old. The 403 was the watchdog sending no credential; it now uses the host's agent token as a bearer. Open question: is a 0.3-4 s readiness route on the core acceptable? |
| 5a | retry-run / retry-pipeline refuse Fly runs; a full release wipes uncollected candidates | agent mission-gaps-a | landed bf3e7212, awaiting core release. A: the native retry path only accepted local runs (`local_handle` refused any placed run) and `supervisor_lost` did not count as infrastructure; placed runs now bind through the process registry and re-observe over the host lane. B: Fly workers keep candidates on the root filesystem (fresh every start); the core now fetches the candidate bundle to `refs/agentos/incoming/<run>` the moment a poll sees success. Follow-up: move the worker repository under /data (hosts.json + provisioning, 5 GB volume check). |
| 5b | Lock/statement timeouts after a core restart; planner `correction_not_preserved` failures | agent mission-gaps-b | landed 483166bc, awaiting core release. A: the worker's startup phases hold the workspace commit-order lock per project; outside writers wait 15 s then fail; the merge path now waits on the worker's startup barrier (120 s) and retries. B: deterministic: readiness asked the model to move a proof row, then `correction_findings` refused the move (`_stage_repair_criteria` honoured only `proof_stage_missing`) and any risk change; corrections may now move the flagged row and grow risks. Follow-ups: other callers in the startup window; durable `commit_order_hold` evidence (Fly logs keep 100 lines). |
| 7 | Optimistic landing: gate off the lock, hold the lock only to push, re-gate only the delta's impacted lanes when main moved; `--serial` keeps today's path (owner approved 2026-10-12). Follow-up: a landing queue with one drainer | agent optimistic-landing | landed 50210027: gate off the lock; under the lock only fetch+push when main is unchanged, else recompose and re-gate the lanes common to the delta and the candidate (floor 34 s: ratchet + mission contract) instead of the 5-15 min gate; `basis` record on the release; `--serial` keeps the old path; mergepr/mergetrain unchanged. Landed with the old lander. |
| 6 | Delete `/data/seed` on the core; sweep old gate images | coordinator | `/data/seed` (16 GB) deleted 2026-10-12, volume 58% used; registry images have no deletion API (the deployer already sweeps local build images), so the sweep is a no-op |

## Decisions recorded

- 2026-10-11: verification runs in a disposable Fly check cell; core is
  performance-4x / 12 GB; Fly daily Machine minutes 600.
- 2026-10-12: the core sends macOS-only gate groups to jammy over SSH.
- 2026-10-12 owner rulings: flip execution to the core now (`fly_exec.enabled`
  on, client defaults off jammy); the core is the only graph writer after
  cutover and jammy goes read-only, retired after a quiet week; checkpoints
  strip token files and a restore re-seeds them from the operator; delete
  `/data/seed` and sweep gate images older than a week.
- 2026-10-12 owner ruling: a blocked automatic merge re-arms when main moves,
  once per new base, capped (3 per mission); landed 1d4fa49b
  (`github.automerge_rearm_limit`, default 3; a red lane the candidate's own
  files impact stays one-shot).

## Facts the workers rely on

- Core: Fly app `agentos-core`, Machine 00000000000001, state root
  `/data/agentos`, service user home `/data/home`, live commit c61c4df6.
- Core merge gate: see `docs/OPERATIONS.md` "Merge gate from the core".
- Coordinator scripts (read-only for workers unless the brief says
  otherwise): `/private/tmp/claude-501/cloud-core/` (`fly_core_exec.py
  '<cmd>'` runs a command on the core as root; `core_api.py GET <path>`;
  `run_on_core.py <script.sh>`).

## Results

(filled in as items land)
