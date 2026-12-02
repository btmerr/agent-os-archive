# OpenCode engine onboarding — hang-proof cheap executor

OpenCode is the host-configured multi-provider CLI. Agent OS drives it as a
hang-proof, executor-only engine pinned to DeepSeek V4 Pro.

## Pin

- Runtime constant: `OPENCODE_DEFAULT_MODEL = "opencode/deepseek-v4-pro"` in
  `agentos/runner/opencode.py`. This is the single pin. `OpenCodeAdapter()`,
  `OpenCodeOracleTransport`, and un-routed `cli.py` construction all consume
  it. `build_argv` always emits `--model <chosen>`; there is no unpinned run.
- An explicit model argument still wins.
- The constant is the single pin. Do not route or retarget it.

## Hang-proof

Un-routed OpenCode runs previously omitted `--model` and executed on the
CLI's built-in default (three unattributable graph runs, found 2026-08-10).
A missing binary used to wait rather than fail. Now:

- `resolve_executable` raises `AdapterError` `executable.missing` when the
  resolved path is not a file, including an explicit `executable=` argument
  that points at a non-file. `prepare_run` hits that check before sandbox
  wrapping and never spawns.
- `cli.py` keeps `try/except AdapterError` so a missing binary omits the
  engine rather than hanging construction.
- `OpenCodeOracleTransport.run_turn` always passes `--model`. A missing
  executable fails the turn immediately with typed
  `oracle.executable_missing` (the spawn `OSError`), never an unbounded wait.

## Canary ladder

`opencode` stays in `CANARY_ENGINE_IDS`.

1. **Auth probe** — `probe_engine("opencode")` runs the bounded
   `opencode auth list` command (`PROBE_TIMEOUT_SECONDS`). A missing binary
   is status `unavailable`, not a hang. Success matches the markers
   `authenticated provider` / `authenticated:`.
2. **Real-turn canary** — `run_engine_canary` builds argv through
   `OpenCodeAdapter`, so the canary carries the V4 Pro pin. Do not run live
   billed canaries inside mission verification.

## Executor-only posture

- **Executor** — full write-contained runs (`--agent build`) under the macOS
  write sandbox. Extra writable roots are OpenCode's XDG data/cache/state
  housekeeping only.
- **Not planning** — `PLANNING_INELIGIBLE_ENGINES` includes `opencode`.
  `check_engine_mix_request(planning="opencode")` raises
  `engine_mix.planning_ineligible`. `OpenCodeOracleTransport` stays
  registered for Brain; mixer planning eligibility is a separate gate.
- **Not review** — `REVIEW_INELIGIBLE_ENGINES` already includes `opencode`.
  `independent_review_eligible` on the transport stays false. Do not reopen
  shadow-reviewer machinery.

## Cheap-cell routing

`agentos/routing_policy.json` version 4:

- `docs-sweep` model = `opencode/deepseek-v4-pro`
- `test-infra` fallback model = `opencode/deepseek-v4-pro`
- `capability_tiers.engines.opencode.models["opencode/deepseek-v4-pro"]` =
  `agentic`
- `opencode/deepseek-v4-flash` stays `bulk`

Do not move service-core, hardest-design, adapter, graph-module, ui-proofed,
or research onto this pin.

## Slots and hosts

- Slot count stays `opencode=1` in `engine.slots` / `tools/deploy_posture.env`.
  This note does not change those files.
- No remote-host path. OpenCode is not added to `hosts.json`.

## Owner auth (document and probe only)

Authenticate an OpenCode provider in the **serve tmux session** (the same
login-session constraint as the other CLIs). Typical owner steps:

1. In the serve tmux session, run `opencode auth login` (or `opencode providers`)
   and complete the provider login/key prompt there.
2. Confirm with the bounded probe: `opencode auth list` should show an
   authenticated provider.
3. Agent OS never stores, copies, or logs credentials. Auth stays owner-side
   on the host account the serve process inherits.

The health probe is output-free toward the graph: it records only a sanitized
status. Do not paste keys, tokens, or `auth list` output into this note, the
graph, or mission artifacts.
