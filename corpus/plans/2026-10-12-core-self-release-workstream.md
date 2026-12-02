# Core self-release workstream (2026-10-12, second round)

Objective: close the loop from "merged on main" to "live on the core" with
no operator step, keep main green by schedule, and make failures readable.
Follows `2026-10-12-core-autonomy-workstream.md` (zero-touch merge proven,
full gate green on 199d72b3, re-arm and optimistic landing landing).

Owner: Brian ("make it happen", 2026-10-12). Coordinator: the cutover
session. Workers in their own worktrees; releases, credentials, hosts.json
edits and Brain activation stay with the coordinator.

## Items

| # | Item | Worker | Status |
|---|------|--------|--------|
| 1 | Core self-release: a green main commit builds the core image and deploys the core app with rollback, from an ephemeral builder/deployer Machine, behind a policy key that defaults off | agent self-release | landed 8b9fbed4: `agentos/core_release.py` `CoreReleaser` in the core's deploy tick; remote image build; an ephemeral watcher Machine in the gate app updates the core Machine, waits for readiness, restores the previous digest on failure (exit 0/2/3/4, verdict in Machine metadata); attestation + `verification-evidence/deploy/<commit>.release.json`; key `deploy.core_auto_release` default off. Coordinator: manual core release (declare-first), then enable the key, then watch the first `releasing` tick. Gaps: unproven live; watcher needs an org-scoped Fly token; rollback does not revert schema migrations. |
| 2 | Nightly full gate on main from the core, raising an attention card on red | agent nightly-gate | landed 6bf40972: `agentos/nightly_gate.py` from the Driver's housekeeping tick; `deploy.nightly_full_gate_utc_hour` (default 09 UTC, -1 off); skips when a verdict exists or the Fly budget is short (200 min reserved); `deploy.nightly_full_gate` Event; one page per red commit. Needs the core release. Gate Machine minutes are not written to the exec ledger (follow-up). |
| 3 | Brain back on with the backlog-drain goal (monitor mode first) | coordinator | needs owner go, after 1 and 2 |
| 4 | Readable evidence: full Fly shard output in the core's evidence store; durable long-lock-hold log; `recent_long_holds` on the API | agent evidence | landed a15bf078 (shard output pushed to a receiver on the core's private IP, stored at `<candidate>.shards/<shard>.log`, every failure's evidence complete; `output_channel` on verdicts) and 0e67b3b4 (`database-performance/long-holds.jsonl`, rows over 5 s, `/api/v1/doctor` → `long_holds`). Needs the core release; verify `output_channel: shard_upload` on the first core gate. |
| 5 | Durability: worker repositories under /data; landing queue with one drainer; re-adopt a collected candidate instead of re-running | agent durability | landed 9ab46975 (A 8b1157a5 worker repository default /data/agentos/repository, 10 GB volumes for new workers, 1 GiB floor refusal; B a79ee114 `operator.py land --queue` + `operator.py drain`; C 9ab46975 retry-pipeline re-adopts `refs/agentos/incoming/<run>` without re-running the engine). Coordinator steps owed: core release; extend the three worker volumes to 10 GB; hosts.json `repository_path` → /data/agentos/repository on the core while no Fly run is in flight. |
| 6 | Hygiene: iOS Settings-screen proof recapture; Fly engine revocation tests | coordinator | not started. Owner 2026-10-12: jammy is NOT retired; it stays the core's Mac gate host (service fenced, Mac-only work only). |

## Facts the workers rely on

- Core: Fly app `agentos-core`, Machine 00000000000001, performance-4x 12 GB,
  volume /data (79 GB), state root /data/agentos, service user home
  /data/home, tailnet agentos-core.example.ts.net. Release today:
  `/private/tmp/claude-501/cloud-core/release_fly.py` (coordinator script;
  `touch release_core_only` for core-only) wraps the gated Fly core release
  in agentos/deploy.py (`deploy.target=fly-core`, PR #1234, rollback).
- Gate Machines: app `agentos-stage1-probe`, image built remotely from
  `fly.gate.toml` (tools/fly-gate/Dockerfile); workers `agentos-exec-<engine>`.
- Fly daily Machine minutes: 600 (policy `fly_exec.daily_machine_minutes`).
- Runbooks: docs/OPERATIONS.md "Linux core on Fly", "Merge gate from the core".

## Results

- 2026-10-12 20:35-20:52 UTC, first automatic core release (candidate
  6e50f9f1): the remotely built image lacked the `agentos` package
  (`No module named agentos.core_supervisor`), crash-looped five times; the
  watcher restored the previous digest and exited 2, but Fly left the
  Machine stopped ("non-started state prior to the update"). Coordinator
  started the Machine by hand (live again on 8b9fbed4 at 20:52) and set
  `deploy.core_auto_release=false`. Follow-up worker: fix the build context,
  add a pre-release import smoke on the built image, make the watcher start
  a stopped Machine after rollback and page when it cannot.
- Round-two core release done at ~20:00 UTC on 8b9fbed4 (evidence, nightly
  gate, durability, self-release code).
- Zero-touch scoreboard landed 34170501 (round three item 4).
- 2026-10-12 22:00-22:30 UTC, second attempt at automatic release: three
  more defects in sequence. (a) The deploy child imported `agentos` from the
  deploy checkout (its cwd) and the module-relative build-stamp path pointed
  there: fixed dfd4dfb0 (`AGENTOS_BUILD_STAMP`) and 71567f51 (children start
  with `-P`). (b) The child is long-lived, so an advanced checkout needs a
  child restart (coordinator killed the deploy child; supervisor respawned
  it). (c) A manual release at 21:00 interrupted the core's own deploy gate,
  leaving 10 recorded Machines and an unobserved outcome; the hold cleared
  once the coordinator destroyed the stopped gate Machines. (d) Open design
  gap: the driver judges a candidate with the release-check declarations of
  the code it runs, so a candidate that adds a declaration for a new file
  (ea71479b, rate_card.json) is blocked with `focused_proof_missing` until a
  manual release carries the new driver. The driver should read
  `release_checks` from the candidate (as the landing gate does).
  Recurred at 22:5x with 2eed482c (decisions_shape_broken.json); manual
  release again; fixed ba5a6188 (the driver runs the candidate's
  `tools/release_gate.py --plan` and records `declarations_commit`).
- 23:3x UTC, third attempt (candidate ba5a6188): gate and build passed; the
  pre-release smoke Machine could not pull the built image (`MANIFEST_UNKNOWN`
  for registry.fly.io/agentos-core@sha256:9d36...); parked before any core
  change (correct). Cause: registry propagation (1.2 s after push); fixed
  faaefbce (retry up to 180 s, bind the resolved digest).
- 2026-10-13 00:3x UTC, fourth attempt (831c1ed5): the core's deploy gate ran
  the PROTECTED Postgres proofs (deferred by every Mac landing gate; not run
  anywhere since jammy was fenced 10-09) and they failed: launch-time approval
  binding (proofs approve without a bound Answer), `No module named duckdb`
  in the core image, plus downstream assertions. Fixed d3a0805b (7 commits):
  bound approvals in the proof fixtures; two product regressions (empty
  bundle on a no-changes handoff, 2579fdfa; successor approval compare with
  binding stamps, 073ee1b2); `duckdb` via `.[postgres,analytics]` in the
  image (83c407f6); eight host-inapplicable proofs (contained verification,
  browser) recorded as `not_applicable` with a reason on the core (fd6cc95d),
  so they run nowhere automatically until a macOS deploy gate exists. Manual
  core release for the image; Brian: Brain waits for a clean automatic
  release. Also e54a5779: the driver sweeps its own interrupted gate Machines.
- 2026-10-13 02:3x UTC, fifth attempt (trigger commit 35cc94a9, docs only):
  the core's tick gated (protected proofs green with duckdb), built, passed
  the smoke, and reached `releasing` with watcher 00000000000007 in 186 s of
  driver time: the first automatic release to issue a Machine update.
  Completed: core up on sha256:589a8288 at 02:18 UTC, readiness passing,
  `fly_core.deployed_commit = 35cc94a9`. First fully automatic core release.
  Brain switch-on followed (brain.enabled=true, Goal + grant in the cockpit).
- 2026-10-13 04:00-05:30 UTC, core outage seen from the iOS app (Brain
  unresponsive, Work empty, Builds from September, backlog empty, goal Save
  did nothing). Five stacked defects, fixed server-side: (1) the base
  project in /data/agentos/postgres.json was Recall since the 10-10 restore
  (set to agent-os-v1, Machine restart; a live base-project switch is owed);
  (2) the scoreboard background walk over every agent-os-v1 mission bundle
  grew the serve process past 9 GB in four minutes and starved the HTTP
  threads (policy `scoreboard.background_refresh`, 17150ca0, set off on the
  core); (3) the serve process's Brain bound to the deploy checkout, which is
  not enrolled, so it never started (`brain_binding.resident_repo_root`,
  fc40e9fd/f38257bd); (4) `browser_login` was never linked on the core, so
  every Tailscale-identity request got identity_required (linked); (5) the
  Operator saw no queued Ideas (jammy checkout paths; repository alias map
  on the core plus the queued_ideas sense matching by identity, f38257bd)
  and called every Fly-hosted engine unhealthy (66109758). Goal set and
  delegation authorized through the cockpit route by the coordinator as the
  owner. Follow-up Idea queued: a log-signal monitor, since no process reads
  the core's own logs.
