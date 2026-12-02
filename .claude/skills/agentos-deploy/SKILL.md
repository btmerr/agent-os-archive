---
name: agentos-deploy
description: Deploy or restart Agent OS, or diagnose its release gate and live activation. Not needed for local-only edits.
---

# Agent OS v1 — deploy / restart the service

The service is `python3 -m agentos serve` from `~/agent-os-v1`, port 4747,
loopback-only (Tailscale serve in front for phone). State lives in
`~/.local/state/agent-os-v1/` — restarts never lose missions; detached
supervisor runs survive and reconcile.

## Continuous deploy (PR #24; LaunchAgent installed 2026-07-19)

Merges to main self-deploy ONLY while the per-user LaunchAgent
(com.brian.agentos.continuous-deploy, installed via
`python3 tools/install-continuous-deploy.py install`) is loaded — check
`launchctl list | grep deploy` before assuming it. Bootstrap records the
current commit and does NOT restart; the next minute-cycle deploys new
merges. The installed job records every nonempty variable named by
`PASSTHROUGH_ENV` in `tools/install-continuous-deploy.py`, plus
`PYTHONDONTWRITEBYTECODE`; do not summarize that evolving contract as a fixed
variable count. In particular, the applied posture is
`AGENTOS_DISABLED_ENGINES`, `AGENTOS_ENGINE_SLOTS`,
`AGENTOS_REPO_SLOTS`, and the three Fly offload variables
`AGENTOS_FLY_GATE_IMAGE` / `AGENTOS_FLY_GATE_APP` /
`AGENTOS_FLY_GATE_REGION` (see the agentos-fly-gate skill). Inspect the loaded job with
`launchctl print gui/$(id -u)/com.brian.agentos.continuous-deploy | grep -E
'AGENTOS_(DISABLED_ENGINES|ENGINE_SLOTS|REPO_SLOTS)'`, then inspect
the actual :4747 owner with
`ps eww -p "$(lsof -nP -t -iTCP:4747 -sTCP:LISTEN | head -1)" | tr ' ' '\n' |
grep -E '^AGENTOS_(DISABLED_ENGINES|ENGINE_SLOTS|REPO_SLOTS)='`; the
former proves configuration and the latter proves what the restarted serve received.
The manual wrapper (`tools/deploy.sh`) exports these three posture variables
before delegating to `agentos deploy-once`, which forwards them to the
restarted service the same way; the wrapper itself prints nothing, so use the
loaded-job / :4747-owner checks above to verify what actually applied.

The serve-hop environment follows one contract everywhere `service_environment`
spawns it: `Deployer.service_environment` (`agentos/deploy.py`) forwards every
`AGENTOS_*` variable present in the deploy process's own environment to the
spawned serve, except the named exceptions in `RECOMPUTED_SERVICE_ENV`
(`AGENTOS_STATE_ROOT`, `AGENTOS_BUILD_COMMIT`, `AGENTOS_AGENT_TOKEN` — always
recomputed fresh for this invocation, never carried over from whatever
launched the deploy) and `STRIPPED_SERVICE_ENV` (`AGENTOS_POLICY_DIGEST` —
describes the driver process, not the serve it spawns). Configured
`AGENTOS_TS_IDENTITY`, `AGENTOS_NTFY_TOPIC`, and `AGENTOS_GROK_BIN` win over
their module defaults (`setdefault`, never clobbered). `tests/test_deploy_env.py`
pins this contract.

**Recovery-bridge caveat:** the kill/start recovery bridge (used only when
serve is DEAD and the driver's own deferral blocks its respawn — see
"Multi-session coordination" in `AGENTS.md`) bypasses `service_environment`
entirely; the bare-spawned serve inherits whatever environment the
shepherd's own shell happens to have, so posture and identity variables can
be silently absent. Re-run the live-PID check above after any bridge use to
confirm what the restarted process actually received.

Consequences:
- expect brief COCKPIT_UNREACHABLE flaps right after merges — that's the
  restart window, not an outage; verify with the port-owner + doctor check
  below before reacting.
- the manual cycle below is for code you land OUTSIDE a merge (rare) or
  when the auto-deploy itself is broken.
- manual deployment is an alternative one-gate path, never an extra proof
  before or after continuous deployment.
- restarts still kill in-flight Oracle planning turns
  (planning.interrupted_restart) — check `list_planning_jobs` for running
  jobs before manual restarts; interrupted work remains visible for explicit
  owner disposition and is never replayed automatically.
- since 2026-10-12 the release plan is judged by the CANDIDATE's own
  declarations, not the deployed driver's: the driver runs the candidate's
  `tools/release_gate.py --plan --base <deployed>` as a subprocess inside the
  prepared candidate worktree and reads the plan it prints (schema
  `agentos.release-plan.v1`). A declaration for a new file
  (`agentos/architecture_modules.json`, `SUPPORT_CHECKS`, a test that names a
  fixture) may land in the same commit as the file. The gate receipt's
  `gate_scope.declarations_commit` names the commit whose declarations judged
  the candidate. A candidate whose `--plan` entry point is missing, exits
  non-zero, prints no JSON plan, or binds another commit is blocked with
  `candidate_release_plan_unreadable`; there is no driver-side fallback. A
  path declared nowhere still blocks with `focused_proof_missing`.
- a candidate parked by that block is re-gated only after a new commit lands,
  because `deploy-once` never re-gates a commit already recorded as failed.
  Land the declaration (or the plan fix) as the next commit.
- any manual `deploy-once` needs `DEVELOPER_DIR=/Library/Developer/CommandLineTools`
  exported, exactly as the LaunchAgent sets it. The smoke lane runs with the
  xcrun cache disabled, and without that variable every `otool -L` call in
  the sandbox-profile walk over `/opt/homebrew/bin` resolves through Xcode at
  about a second each, so the lane exceeds its 300 s budget and the candidate
  is recorded as wedged (2026-09-30, candidates 3ead681d and b14595b1).
  The same manual run must also unset every credential-looking variable the
  operator shell carries (names matching TOKEN, API_KEY, SECRET, PASSWORD,
  PRIVATE_KEY, ACCESS_KEY, CREDENTIAL, BEARER or COOKIE): the gate passes
  non-AGENTOS keys through, and the per-run credential transport refuses an
  undeclared one (`credentials.environment_undeclared` in test_adapters for
  the full-environment hermes adapter; candidates b95351df and 4244a598).

## Manual cycle: one command

```bash
cd ~/agent-os-v1
tools/deploy.sh
```

Run this command only inside the user login session's tmux session `agents`.
Launching serve from an agent, sandbox, LaunchAgent, or orphaned PPID-1 context
loses macOS Keychain access and makes Claude children fail OAuth. The script
refuses the wrong context before touching the live process.

Land the desired commit on `origin/main` FIRST — `tools/deploy.sh` is a thin
wrapper, not a release path of its own. After the login-session guard it
sources and exports the checked-in posture (below), enters the attested
deploy checkout so Python imports the landed release code, then makes exactly one
delegated call — `python3 -B -m agentos deploy-once --repo
<state-root>/deploy-checkout --python <python> --state-root <state-root>` —
and returns that call's exact output and exit status. It owns no lock,
checkout validation, gate, push, process kill/start, readiness/doctor
polling, graph write, or rollback of its own: `agentos deploy-once`
(`agentos/deploy.py`, `Deployer.observe`) is the SOLE authority for all of
that, identically for this manual invocation and the scheduled LaunchAgent
cycle below. It fetches and gates the exact `origin/main` candidate in a
detached worktree, activates only after a fresh port owner proves canonical
readiness, and on any activation or proof failure resets the dedicated
checkout and proves the prior service instead. `continuous-deploy.json` (the
attestation) and `verification-evidence/deploy/` (the gate receipt) are the
deployment evidence for this manual run, exactly as for the LaunchAgent path
— there is no separate `deploy.completed` graph Event.

For a manual restart, `tools/deploy_posture.env` is the checked-in source of
restart posture and the place to change it. It supplies the defaults for all
three posture variables: `AGENTOS_DISABLED_ENGINES=hermes`,
`AGENTOS_ENGINE_SLOTS=codex=1,claude=1,grok=1,kimi=1,opencode=1`, and
`AGENTOS_REPO_SLOTS=default=3`. An exported caller value wins over the
posture-file default for each variable; `tools/deploy.sh` exports the
resolved values before delegating, so `agentos deploy-once`'s
`service_environment` forwards them to the restarted service exactly as it
does for the LaunchAgent path. Verify the resulting process with the
:4747-owner `ps eww` check above — the wrapper prints nothing of its own
beyond `deploy-once`'s output.

Web HTML and JavaScript are served with revalidation/version stamps because
installed PWAs have retained stale assets before. A stamp mismatch is a real
failed observation; elapsed waiting is not. The startup watchdog keeps the
same deploy effort alive and reports the latest port/stamp observation until
the exact stamp appears or the service process actually exits. Ordinary mission verification uses the focused or
impacted command set bound into the approved mission. The release proof is
`python3 tools/release_gate.py`, with driver-selected focused checks and
product smoke against exact `main`. Full-suite runs are explicit only.

## Continuous deployment

GitHub hosts source and pull requests; it is not the release-verification
authority. On Brian's Mac, install the per-user worker:

Use a Python environment with this checkout installed with its `postgres` and
`analytics` extras (`python -m pip install '.[postgres,analytics]'`) and
PostgreSQL 18 binaries. The registered credential, security, and analytics
proofs require the pinned DuckDB dependency; keep those proofs enabled.
Invoke the installer with that environment's Python; it records the absolute
interpreter path for the driver. A bare Python without `psycopg`, or missing
PostgreSQL 18 tools, produces an infrastructure failure in required smoke.

```bash
python3 tools/install-continuous-deploy.py install
# Remove only this managed agent:
python3 tools/install-continuous-deploy.py uninstall
```

The generated LaunchAgent uses absolute repository and Python paths, runs once
per minute and at load, and writes durable logs beneath
`~/.local/state/agent-os-v1/logs/`. Bootstrap records the currently checked-out
commit as the initial proven revision; it does not restart the service.

Each `python3 -m agentos deploy-once --repo
~/.local/state/agent-os-v1/deploy-checkout` observation fetches exact
`origin/main` into the dedicated machine-owned checkout. Before spending time
on proof it checks the canonical graph and defers while planning or executing
work is active; an unreadable registry fails closed. Once the deferral clears,
it runs focused proof in a detached exact candidate worktree. The candidate's
own `tools/release_gate.py --plan`, run inside that worktree, supplies the
focused test modules from the candidate's architecture map and release-check
declarations (see "declarations_commit" above). Explicit unknown
coverage blocks even when a safety or conventionally named test exists.
Tools use declared checks or their test consumers; fixture/helper consumers
are followed transitively. Web changes include consumer checks and the Work
contract suite as well as smoke. Missing coverage names the
path and remedy in the existing failed-candidate attestation; later ticks
retain that blocker without rerunning or falling back to the full suite.
Review-required paths continue to govern approval and review only.

The receipt binds the driver's map, policy, and consumer-test sources as well
as the execution environment. Changes invalidate reuse. Matching tree hashes
alone do not promise reuse across different base commits or launch environments.
Ordinary test failures remain classified as unknown pending evidence; automatic
product/fixture/stale-pin classification is follow-up work.

The mandatory product smoke serves real pages and assets, checks native
collection API responses, and runs a disposable mission through local delivery
with deterministic provider stand-ins. It runs in the deploy driver's context,
outside nested Seatbelt. Worker HOME, state, and temporary files are disposable;
credentials and production overrides are not inherited. The smoke has a
five-minute budget. A timeout or skipped required check is incomplete proof.
The live checkout and server remain untouched on failed or incomplete proof.

Below 10 GiB free on the state root filesystem the driver defers with reason
`disk_space_below_floor` instead of gating; nothing is bound to the candidate
and the next tick retries once space returns. The infra watchdog sweeps stale
temp leftovers every tick (`xcrun_db-*` older than 30 min; `agentos-*`, `aos-*`,
`ag-*` older than 2 h under `/private/tmp` and the Darwin user temp dir) and
pages when a sweep reclaims more than 5 GiB, which means a live leak. Both came
from 2026-09-12, when killed proof workers and xcrun cache copies filled the
disk and crash-looped the live PostgreSQL.

A real red is bound to that candidate commit in `continuous-deploy.json`.
Later minute ticks report the recorded failure without rerunning the suite;
a new `origin/main` commit is the new-candidate signal. This prevents one unchanged
red candidate from pinning the machine indefinitely.

A green receipt is bound to the exact candidate under
`verification-evidence/deploy/`. If work becomes active during the proof and
deployment defers, later observations reuse that receipt instead of rerunning
the gate. Matching tree, base, check command, and environment evidence can also
be reused from composition after a merge changes the commit identity. Changed
environments require fresh proof; invalid receipts cannot be accepted as green.
Growth-only structure ceilings already allow shrink without baseline churn.

Only then does it fast-forward the dedicated checkout, stop the observed :4747
owner, start the service with the environment below, and require both a fresh
owning Python PID and exact readiness/`graph_db.canonical: true`. Startup has
no deadline: its watchdog reports observations without rollback or failure;
only an actual process exit fails the effort.
The commit is recorded in
`continuous-deploy.json` only after proof. Failed proof restores the previous
revision and makes a best-effort restart of that proven service. Inspect
`continuous-deploy.log`, `continuous-deploy.error.log`, and
`agentos-serve.log` for recovery details.

## Why step 4 exists (the failure this skill encodes)

2026-07-17: a stub dev cockpit (`tools/dev_cockpit.py`) survived a pkill and
held :4747. The real server crashed on "Address already in use" into a nohup
log nobody read; a naive `curl → 200` "verification" passed against the
impostor, and a real mission idea was typed into a canned stub
(`IndexError: pop from empty list`). **An HTTP 200 does not prove which
server answered.** Only the port-owner PID + the doctor `canonical: true`
flag do.

## Failure modes → fixes

- **`Address already in use` in /tmp/agentos-serve.log** → something holds
  :4747. `lsof -nP -iTCP:4747 -sTCP:LISTEN`, kill that PID (check it isn't a
  real server mid-mission first: `curl -s :4747/api/v1/missions` for RUNNING
  states), then restart.
- **`canonical: false` or temp-dir db path in doctor** → you're talking to a
  dev/stub instance. Kill `dev_cockpit.py` processes; restart the real one.
- **codex turns fail with `models cache` parse errors** → stale
  `~/.codex/models_cache.json` (half-written by another codex session).
  `mv ~/.codex/models_cache.json ~/.codex/models_cache.json.stale-bak` and
  let the next explicitly requested effort regenerate it.
- **codex turns fail `invalid_json_schema`** → `--output-schema` uses OpenAI
  STRICT rules: every object needs `additionalProperties: false` and ALL
  properties listed in `required` (optionality = nullable types). Fix the
  schema in `agentos/oracle/planner.py`, never loosen the transport.

## Rules

**The managed clone under `~/Agent OS Repositories/` is the submission base for every mission and is never a working tree.** Never edit, commit, or switch branches there; work in your own worktree. A dirty or off-branch clone refuses every submission (`repository.canonical_checkout_dirty` / `repository.canonical_checkout_off_branch`) until it is clean and on the default branch again (codex parked all missions for a day this way, 2026-09-13).


- Never deploy with failed or incomplete proof. Release smoke has five minutes.
  Whole registered test modules run through the sharded gate
  (`tools/test_gate.py --gate-module`) with its watchdog and no wall-clock
  deadline; a wide change that selects a hundred modules gets the old gate's
  shards, not a ceiling it cannot meet (measured 2026-09-12: `test_service_loop`
  alone takes 361 s). Single test methods, unregistered modules, and PostgreSQL
  proofs run in the four-worker pool: five minutes per item, registered native
  rehearsals (`EXTENDED_CHECKS` in `tools/release_gate.py`) ten minutes, and a
  fifteen-minute ceiling for that pool; an item that cannot fit its full budget
  before the ceiling is recorded as not started. Timeout stops the
  worker, cancels tracked mission providers, and records incomplete
  infrastructure evidence. It does not establish a product defect or a
  passing result. Measured 2026-09-12: `tools/postgres_service_proof.py`
  needs about 275 s because it drives the real candidate pipeline five times;
  a storage-core change legitimately selects every registered PostgreSQL
  proof, which is what the ceiling is for.
- Restarting mid-mission is SAFE by design (runs are detached; reconcile
  picks them up) — but say so to Brian before doing it casually.
- Dev/stub cockpits (`tools/dev_cockpit.py`) must be killed after use and
  must never run on :4747 alongside real work.
- Reasoning defaults live here: Oracle planning `high`
  (`AGENTOS_ORACLE_EFFORT` overrides), overseer review `medium`.

## Web-asset deploys require a stale-cache proof (2026-07-21)

The week of "horribly broken UI" was cached app.js on the owner's devices
running against newer APIs — invisible to fresh-browser verification. The
serve layer now sends Cache-Control: no-cache and version-stamps the app.js
URL in index.html, so this class is structurally closed FORWARD. Discipline
that keeps it closed: any deploy touching agentos/web/* is proofed by
simulating a stale client (load the page BEFORE restarting, restart, reload
WITHOUT clearing cache, confirm the new version stamp is fetched and no
console errors), not just by a fresh browser pane. A deploy carrying a
user-facing fix never waits for a "quiet window" — owner-visible breakage
outranks any running mission's continuity; interrupted work is reconciled and
left visible rather than automatically repeated.


## Fly gate offload (armed 2026-08-29)

Routine focused release proof builds a Fly image and offloads its sharded
module part only when the selection has at least `FLY_OFFLOAD_MODULES` (16)
whole test modules, the wide-change case; smaller selections stay local even
when the Fly posture variables are set. Configured preparation failures defer
as `fly_gate_unavailable` unless `AGENTOS_FLY_GATE_ALLOW_LOCAL_FALLBACK=1`
explicitly permits local proof. Unconfigured or explicitly disarmed offload
runs locally. The full-suite tool and
its explicit Fly options remain available on demand; no periodic run is added.
For an explicitly requested offload, use the `agentos-fly-gate` skill.

## 2026-09-01 operational addenda

- **Credential and state files are 0600, enforced process-wide.**
  `agentos/paths.py` sets `SERVICE_UMASK = 0o077`, `DIRECTORY_MODE = 0o700`,
  `FILE_MODE = 0o600` and applies them at import time via
  `enforce_service_umask()`. Readers across the service (the claude OAuth
  token, oracle transport secrets, any credential a restart writes or
  rotates) refuse a file whose mode is not exactly 0600 — a restart that
  leaves a credential world- or group-readable fails closed rather than
  warning.
- **Browser routes and agent routes are different surfaces.** `/api/v1/*`
  is the browser cockpit (CSRF-gated); `/api/agent/v1/*` is the raw JSON
  agent API (no CSRF). The debug `curl :4747/api/v1/missions` pattern used
  above to eyeball what a restarted serve received hits the *browser*
  surface — fine for a human checking output by hand, but never wire an
  agent flow to `/api/v1/*`. Full contract: `docs/AGENT_API.md` and the
  `agentos-babysit` skill.
