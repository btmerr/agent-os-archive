**DEPRECATED RECORD:** the cited evidence document
`docs/AGENT_RUNTIME_CONTRACTS.md` no longer exists in the tree; recover it
from Git history before relying on the quotations below.

# Decision: OpenClaw cannot be faithfully adapted as an EngineAdapter

**Status:** Decided — do not build an OpenClaw `EngineAdapter`.
**Scope:** This record concerns *only* the bounded historical evidence
reconstructed in `docs/AGENT_RUNTIME_CONTRACTS.md` (anchor snapshot
`2af5d92a5963295f658502ef746fb0c896ba347d`, the parent of cleanup commit
`e23deb0d3c2f847a48f2e35f6e727be927c5a53b`). It is **not** a judgment about the
modern OpenClaw product or its current documentation; those were explicitly
outside the evidence boundary and were not consulted.

## Decision

OpenClaw **cannot be faithfully headless-adapted** into the bounded
`EngineAdapter` contract (`agentos/runner/adapter.py`). Every field an adapter
must supply is, in the historical record, either absent or explicitly
**unrecoverable**. Building an adapter would require inventing argv, prompt
ingress, environment/auth, and a stream schema — none of which the evidence
supports. The correct action is to record this decision and write **no code**.

## What a faithful adapter would have to provide

`EngineAdapter` (`agentos/runner/adapter.py`) is a narrow, evidence-driven seam.
An adapter owns exactly four things:

- `resolve_executable() -> Path` — a real, launchable binary chosen by fixed
  host policy (`resolve_fixed`), never the invoking PATH.
- `build_argv(...) -> list[str]` — the exact argument vector for one bounded,
  non-interactive run in one worktree, including how the prompt is injected
  (e.g. grok's `--prompt-file`, see `agentos/runner/grok.py`).
- `environment() -> dict[str, str]` — the child process environment, including
  any auth/credential variables the engine needs.
- `parse_stream(stdout_text) -> StreamSummary` — a parser for the engine's
  actual observed output stream (grok's line-delimited
  `--output-format streaming-json` events are the reference for what a real
  stream contract looks like: `text`/`error`/`end` events carrying session id,
  usage, and final message).

Each of these must rest on *implementation*, *tested*, or *observed* evidence.
For OpenClaw, none of them can.

## Cited evidence from the contract (`docs/AGENT_RUNTIME_CONTRACTS.md`, OpenClaw section)

1. **`direct_runner=False`, status-only discovery.** The historical
   prompt-proxy called `shutil.which("openclaw")` *only for status*. It always
   marked OpenClaw unavailable with `direct_runner=False`; even when an
   executable was found, the reason recorded was that **no safe non-interactive
   runner was configured**. There was **no OpenClaw runner builder**.
   (`2af5d92…:scripts/prompt_router_server.py`)

2. **The `agent_chat` empty-command local handoff.** In automatic dispatch,
   OpenClaw's default route was `agent_chat`: the stewarded prompt became a
   **local handoff message**, the **job command was empty**, and the job
   recorded that **no CLI runner launched**. Tests assert target `openclaw`,
   tool `agent_chat`, an **empty command**, and a local-chat destination. So
   executable discovery never became execution, and the resulting packet is
   **not an OpenClaw runtime stream**.
   (`2af5d92…:scripts/prompt_router_server.py`,
   `2af5d92…:tests/test_prompt_router_server.py`)

3. **The explicitly-unrecoverable adapter fields.** The contract enumerates each
   adapter-significant field as **unrecoverable**: Launch/argv (no direct runner
   or launch command; planned install/onboard/configure commands are not runtime
   argv); Working directory (workspace path is policy only, no process launched);
   Environment and authentication (no child environment, credential variable,
   token name, auth check, or configured channel evidenced); Prompt ingress (the
   proxy wrote a local agent-chat packet; the "safe first prompt" was policy, not
   an injection API); Output and stream schema (no OpenClaw stdout, stderr, or
   structured stream ever existed — only proxy packet/job text); Exit and
   completion semantics (local packet completion records ledger writing, not
   OpenClaw completion); Stop/signal/timeout/interactive exit (no child PID or
   runner, hence no lifecycle).

These are negative findings drawn from the complete parent-tree and all-history
search boundary, with the two adjacent files
(`scripts/prompt_router_server.py` and
`.agent/agent-runtimes/openclaw/GATEWAY_POLICY.md`) establishing a *deliberate*
local-packet, deferred-configuration state — not a missing citation mistaken for
proof. The `GATEWAY_POLICY.md` commands (`npm i -g openclaw`, `openclaw onboard`,
`openclaw configure …`, with `--install-daemon` deferred) are **planned** setup,
not runtime invocation.

## Mapping: each unrecoverable field → the `EngineAdapter` method it blocks

| `EngineAdapter` method | Unrecoverable field(s) | Why the method cannot be written |
| --- | --- | --- |
| `resolve_executable()` | Launch/argv unrecoverable; `direct_runner=False`; `shutil.which` used for **status only** | Discovery never selected a launchable runner. `which` presence was recorded as "still unavailable — no safe non-interactive runner." There is no evidenced binary+policy pair to hand to `resolve_fixed`; an adapter would have to *assert* an executable the record denies. |
| `build_argv(...)` | Launch/argv unrecoverable; working directory unrecoverable; prompt ingress unrecoverable; the `agent_chat` **empty command** | No argv ever existed — the job command was literally empty and no CLI runner launched. The worktree path is policy text, not a process cwd. Prompt ingress was a local agent-chat packet, not an injection flag or `--prompt-file`-style channel. Every argument would be invented. |
| `environment()` | Environment and authentication unrecoverable | No child environment, credential variable, token name, auth check, or configured channel is evidenced. `environment()` would have to fabricate auth/env the record shows was explicitly deferred for review. |
| `parse_stream(stdout_text)` | Output and stream schema unrecoverable; exit/completion semantics unrecoverable; stop/signal/timeout unrecoverable | There was never any OpenClaw stdout/stderr/structured stream — only proxy packet/job text, which records ledger writing, not engine completion. There is nothing whose format could be parsed into a `StreamSummary`, and no exit/lifecycle semantics to map. |

Because all four methods rest on invented facts, an "OpenClaw adapter" would be a
fiction dressed as a contract, not a faithful headless adaptation. This is the
decisive reason to decline.

## What evidence would reopen this decision

The decision is bounded to the historical snapshot and would be revisited only on
new **implementation / tested / observed** evidence — not on policy, planned, or
guidance text, and not on modern product docs — showing an actual bounded,
non-interactive OpenClaw run. Concretely, revisit if the record gains:

1. **A real launchable runner** — a resolved OpenClaw executable that a runner
   builder actually launched (`direct_runner=True`, a non-empty job command),
   superseding the status-only `shutil.which` finding. → unblocks
   `resolve_executable`.
2. **A concrete argv and prompt-ingress mechanism** — an observed/tested argument
   vector for one headless run in one worktree, including how the prompt enters
   (a flag, `--prompt-file`-style path, or stdin) rather than an `agent_chat`
   local packet. → unblocks `build_argv`.
3. **An evidenced child environment and auth** — the actual environment variables,
   credential/token names, and auth check a launched OpenClaw process required.
   → unblocks `environment`.
4. **A captured output stream with completion semantics** — real OpenClaw
   stdout/stderr (ideally a documented structured event stream) plus exit-code /
   completion and stop/timeout behavior, so a `parse_stream` → `StreamSummary`
   mapping and lifecycle contract can be written against observed data. →
   unblocks `parse_stream`.

Until all four exist as first-class evidence, OpenClaw remains outside the
bounded `EngineAdapter` contract, and no adapter, runner, tests, or CLI wiring
should be created.
