---
name: agentos-fly-gate
description: Operate the Fly Machines deploy-gate offload — arm/disarm, read remote-shard evidence, diagnose infrastructure deferrals, and keep the fail-closed contract intact. Use when a gate cycle should have used Fly but ran local, when Machines misbehave, or when rotating the token.
---

# Agent OS — Fly gate offload

Explicit full-suite checks can run Linux-clean shards on Fly Machines; the Mac
keeps the mac-pinned parity lanes. Routine release proof also uses Fly when its
focused selection has at least `FLY_OFFLOAD_MODULES` whole test modules.
Product smoke and explicitly Mac-pinned checks retain their qualified host.
The original offload landed 2026-08-29
(runner d096e36d, auto-build ASQK5QS4 lineage, armed in
`tools/deploy_posture.env`). Design authority:
`corpus/research/2026-08-27-fly-stage1-falsification-workbook.md`.

## The arming contract (remote required when configured)

For an owner-requested full-suite run, call
`Deployer(config).evaluate_candidate_gate(candidate, full_suite=True)` from
the trusted checkout with the intended repository, Python and state root in
`DeployConfig`. This stages and inspects a clean detached candidate, prepares
its image, runs `tools/test_gate.py`, and records a receipt. It does not activate
the candidate. A full-suite receipt cannot replace routine release proof.

For a full or wide focused selection, configured offload requires ALL of:

1. `AGENTOS_FLY_GATE_IMAGE` = `registry.fly.io/<app>` exactly,
2. `AGENTOS_FLY_GATE_APP` (currently `agentos-stage1-probe`),
3. `AGENTOS_FLY_GATE_REGION` (currently `lax`),
4. a readable nonempty token at `<state-root>/fly-api-token`.

Defaults live in `tools/deploy_posture.env`; the installer allowlist is
`POSTURE_ENV` in `tools/install-continuous-deploy.py`, and
`tests/test_deploy_env.py` pins both readers. An unconfigured environment runs
locally. Disarm deliberately by exporting any registry/app/region variable
empty (env wins over the file). A missing token is an infrastructure blocker.
The checked-in `AGENTOS_FLY_GATE_ALLOW_LOCAL_FALLBACK=0` requires Fly. Only an
explicit owner setting of `1` permits local fallback; standalone gate commands
use `--fly-allow-local-fallback`. Failed remote checks keep these same options
on any allowed rerun. Never delete the token to disarm a cycle in flight.

## Per-candidate image (no stale pixels, no stale trees)

The deploy driver builds `registry.fly.io/<app>:gate-<candidate12>` from the
DETACHED candidate worktree via `tools/fly-gate/Dockerfile`
(`--platform linux/amd64`, `CANDIDATE_COMMIT` build-arg), pushes with the
token via stdin `docker login`, and passes the exact ref. The runner verifies
`AGENTOS_CANDIDATE_COMMIT` inside the Machine; a mismatched or unpushable
image blocks that cycle. Apple-silicon images are rejected by Fly —
the driver always cross-builds.

## Transport facts (learned 2026-08-29, first live cycles)

- Machine create/status/destroy go through the Machines REST API
  (`api.machines.dev`), not flyctl: `flyctl machine run` rejects
  `repo@sha256:` digest references (it appends a second digest) and has no
  machine-readable output. Only `fly logs --machine <id> --no-tail` remains
  on the CLI. Do not "simplify" the transport back to flyctl subcommands.
- The gate image ENTRYPOINT is `python3 -B -P tools/test_gate.py`; Fly
  appends `init.cmd` to the entrypoint, so the dispatch command carries
  worker ARGUMENTS only (`--fly-worker ...`), never the interpreter.
- `-P` is load-bearing: without it the script directory leads `sys.path`
  and `tools/operator.py` shadows the stdlib `operator` module, killing the
  interpreter during bootstrap.
- The image base must ship git >= 2.40 (`git check-attr --source` in
  `agentos/manifest.py`) — Debian 13. Runtime deps (`httpx[http2]`,
  `cryptography`) install in a pre-COPY layer so they cache per candidate.
- Image layers are already content-addressed. The apt and pip layers key on
  the pinned base digest plus the Dockerfile instruction text (the dependency
  pins are literal in `tools/fly-gate/Dockerfile`, not read from
  `pyproject.toml`), so BuildKit reuses them for every candidate until the
  Dockerfile or base digest changes or the Docker daemon's cache is pruned.
  Only the `COPY . /candidate` and synthetic-commit layers change per
  candidate. Measured 2026-10-03..07 (`phases_seconds.image_build_push` in
  `<state-root>/verification-evidence/deploy/*.timing.json`): 110-175 s per
  candidate, against 1,100-3,600 s of `gate_execution`. After a daemon cache
  prune the first build also redoes apt/pip (expect several extra minutes).

## Reading a verdict

`shard_status[]` in the gate verdict records each shard's modules, backend,
and exit. Remote shards name a Fly backend; mac-pinned lanes always say
local. Zero remote shards on a configured full or wide focused cycle can mean preparation failed —
in order of likelihood: docker daemon down (colima), registry auth expired,
image build failure, no Machine capacity in region, token unreadable. The
driver records a named `fly_gate_unavailable` deferral. Preparation failures
retry the unchanged candidate after infrastructure recovers. Remote failures
retain `infrastructure_blockers` in gate evidence and never become a pass.
They retry only after terminal cleanup of every known Machine. Unknown create
outcomes or failed cleanup park deployment as `fly_reconciliation_required`,
including for later candidates. The next cycle reads the exact recorded
app/Machine ID and releases the infrastructure hold only after a 404 or
`destroyed` response (or, for a pool member, a `stopped` response). Public
direct, prospective, and deployment gate calls share a candidate-gate lock
and `<state-root>/fly-gate-reconciliation.json`. That file records in-flight
intent (`written_at`) before dispatch, and the gate process appends every
Machine id to `pending.machine_ids` the moment create returns
(`--fly-hold-path`), so a gate killed mid-run leaves exact ids. Each recorded
id must settle before the hold clears. A blocker with no id (the gate died
before any create, or its post-run census was unreadable) clears only when a
census of the app finds no gate Machine created after `written_at`, none
running, and none carrying the blocker's Machine name; that census is kept
in `terminal_cleanup_observed` as the evidence (rule changed 2026-10-07; the
earlier "an empty census cannot clear it" rule left every later candidate
parked until an operator edited the file). Since 2026-11-16 the census
ignores gate Machines whose `candidate` metadata names another candidate
(operator landings share the app), and the driver destroys the blocker's
own shard when exactly one Machine carries its name and rests stopped or
failed; a running one still blocks. A legacy hold without `written_at`
still needs an operator. Test assertion failures remain red
after infrastructure reconciliation.

## Machine pool and sweep (policy `fly_gate.*`)

- `fly_gate.pool_size` (default 0 = create and destroy a Machine per shard)
  bounds a pool of STOPPED gate Machines (`agentos-gate-pool-*`, metadata
  `gate_pool=1`). The gate reuses the newest resting member by updating its
  config to the candidate's exact image, command, and env (the update
  launches it), lets it stop, and leaves it for the next cycle; when no
  member is idle and the pool is below its bound it creates one; further
  shards stay ephemeral. A member that fails health (update refused, state
  unobservable, never stops after its report) is destroyed; one whose
  identity changed is retained for an operator. The pool never exceeds its
  bound. Pool members cost storage while stopped and skip image pull and
  create latency.
- Every offloaded run ends with a census (`census_after_run`): any gate
  Machine still running fails the gate with a non-retryable
  `fly_running_machine_after_gate` blocker naming its id, and an unreadable
  census parks the candidate (`fly_census_unavailable`). The same census
  sweeps at most 16 stopped gate Machines older than
  `fly_gate.sweep_stale_hours` (default 24) beyond the pool bound, oldest
  first, and records the destroyed ids in the verdict's timing sidecar
  (`census.swept`) and the gate log line `gate: fly census ...`.
- Operator sweep (one-off, from the trusted checkout with the posture env
  loaded): `python3 -c 'import json; from pathlib import Path;
  from agentos.deploy import Deployer, DeployConfig;
  print(json.dumps(Deployer(DeployConfig(Path("<repo>"), Path("<python>"),
  Path("<state-root>"))).sweep_fly_machines(), indent=2))'`. It uses the
  same bounded rules and only ever destroys stopped gate Machines.

## Token and cost hygiene

- The token never appears in argv, image config, verdict, receipt, or diff;
  it rides only `FLY_API_TOKEN` in the transport env and docker login stdin.
  Rotation: owner regenerates into `<state-root>/fly-api-token` (0600).
- Machines use explicit terminal cleanup; the post-run census must find no
  RUNNING gate Machines (stopped pool members are expected).
  `flyctl machines list -a <app>` after anomalies; a leaked Machine is a
  defect to file, not just delete.
- Measured basis (PoC 2026-08-28): 16-module shard = 502 tests in ~103s on
  performance-8x, ≈ $0.01; full-gate target < 600s wall.

## Mac-pinned lanes

Modules with Darwin-only behavior (sandbox-exec containment spawns,
simulator proof freshness, date-window locale cases — the 17 parity
failures recorded in the workbook) stay on the Mac lane. Moving one to Fly
requires porting the test, not relaxing it.

## 2026-09-01 operational addenda

Facts learned operating the *other* Fly Machines subsystem
(`tools/software_eval_fly.py`, the bench-cell tool — a sibling of this
skill's deploy-gate offload runner, not the same code) that apply to any
Fly Machine exec call and are easy to rediscover the hard way:

- **The exec API caps one command at 600 seconds**
  (`EXEC_TIMEOUT_CAP_SECONDS` in `tools/software_eval_fly.py`) and
  truncates long argv. Long work runs detached behind a done-file
  (`run_detached()` launches `nohup ... & echo $? > done`; `poll_done()`
  polls the done-file on a yielded `time.monotonic()`-deadline interval,
  never a blocking wait) — never route work past the cap through a single
  exec call.
- **`HOME=/root` must be spelled explicitly on every Machine exec.** The
  image has no login-shell HOME by default; omit it and anything reading
  `$HOME` (git, package caches) misbehaves silently.
- **Machine-config file-literal credentials land 0644 and must be chmod'd
  0600 on first exec** — readers (the review-scorer token loader, engine
  CLIs) refuse anything else. See `CREDENTIAL_CHMOD_COMMAND` in
  `tools/software_eval_fly.py`, run once at `provision()`. Same contract,
  same reason, as this skill's own offload token hygiene above
  (`<state-root>/fly-api-token`, 0600).
