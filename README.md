# Agent OS v1

> **Archived on 2026-11-29.** The project is stopped. Two trials showed it was
> slower than a plain model session without better results. What is kept, and
> how to start it again: `docs/runbooks/archive-and-restart-agent-os.md`.

> **This is a cleaned public copy.** The private repository holds the full
> history: 5,605 commits on main and 1,983 pull requests over 136 days
> (2026-07-17 to 2026-11-29). This copy is one snapshot of main. Reference
> images, generated design data, some business notes, private host names and
> another party's project names were removed or replaced. Links to
> `github.com/btmerr/agent-os-v1` point at the private repository and do not
> open. A few tests read files that were removed and fail here. There is no
> license file: the code is published to be read.

Agent OS is the verified change-control plane for AI coding agents.

Its differentiators are **exact authority**, **recorded review**,
**causal provenance**, and **exact-head delivery**. Agent OS binds a
change to the approved scope and base commit, records the reviewer and
the evidence behind each result, and leaves acceptance at the exact delivered
head to the repository owner.

This README is the primary product overview; `docs/POSITIONING.md` is the
canonical source for product positioning. There is no roadmap file, no status
ledger, no decision log — history lives in git, run evidence lives in the graph
and in draft PRs. Security and integrity terms follow the
[claim lexicon](docs/CLAIM_LEXICON.md).

## The loop

```
idea → Oracle chat (any provider) → proposed Mission → Decision checklist (phone/desktop)
     → approval (one digest + base commit) → one write-contained run (engine-dependent)
     → verification (real commands) → overseer gate (independent-first review + hard bounds)
     → private draft PR → DRAFT_READY
```

Verification and the overseer gate run on the guarded lane
(`workflow.guarded_paths`); fast-lane missions go run → delivery, with the
unconditional deploy gate as the checkpoint.

Mission states: `DRAFT → PLANNING → SPEC_READY → APPROVED → RUNNING →
VERIFYING → REVIEWING → DRAFT_READY`, with side states `WAITING | FAILED |
CANCELLED | RECOVERY_REQUIRED` (VERIFYING/REVIEWING are guarded-lane states;
fast-lane missions transit directly to delivery). `DRAFT_READY` means
delivered, not accepted — merging is always Brian's exact-head decision.

## Role presets

Planning defaults to the `implementer` execution role. Callers may instead
select `docs-upkeep`, `infosec`, or `compliance`; `reviewer` is reserved for
the independent review phase. List the installed configuration with
`agentos roles`, `GET /api/agent/v1/roles`, or the MCP `list_roles` tool, and
select a role with `agentos idea --role docs-upkeep ...` or the HTTP/MCP
`role` planning field.

Presets live in the packaged `agentos/role_presets.json`. When planning makes
a proposal, Agent OS snapshots the chosen preset (including instructions,
version, and deterministic digest) into the Mission. The Mission approval
digest therefore binds execution and repair behavior even if the packaged
configuration later changes. Legacy Missions without a snapshot run with the
implementer default without changing their stored payload or approval digest.
Independent review uses the configured reviewer preset and records its ID,
version, and digest on the Review artifact.

## Principles

1. **Everything is an artifact.** Every meaningful object is an immutable,
   typed, versioned node in one append-only graph. Corrections are new nodes
   linked by `supersedes`. Provenance (creator, model, mission, parents) rides
   on every node. Human-readable views are generated from artifacts, never the
   reverse.
2. **One digest is the whole authority model.** Approval binds a single
   content digest over the complete canonical Mission plus the immutable base
   commit. Change anything consequential and approval invalidates itself.
3. **Observed facts only.** Model narration is never evidence. Verification
   runs real commands; state changes derive from completed commands and
   observed process/git state.
4. **Bounds are enforced outside the model.** Writable paths, diff size, time
   and token budgets are harness-enforced, never requested of the agent.
5. **A recorded review gate before delivery.** Eligible independent providers
   review the exact diff first against the approved Mission — "does this do
   what the spec says and nothing else?" Normal review can use a fresh-context
   same-provider reviewer as a recorded last resort when independent routes
   fail. High-assurance review excludes that fallback. Review has blocking
   power on the guarded lane — the paths
   in `workflow.guarded_paths` plus `workflow.mode=guarded`.
   Mission file and changed-line limits are digest-bound estimates. Any overage
   below 2× continues through the guarded pipeline with advisory evidence that
   preserves the approved and observed counts. Reaching exactly 2× either
   estimate, or touching outside `writable_paths`, is a fixed mechanical stop.
   `timeout_seconds` remains separate supervisor-owned wall-clock protection.
6. **Retries never duplicate effects.** External effects and notifications
   produce Receipt nodes; an effect with a receipt is never repeated.
7. **The Oracle does not shrink your ideas.** It proposes the full outcome as
   one run whenever an agent can plausibly complete and verify it; it splits
   only at real dependency or verification boundaries, never into a timid MVP.

## Anti-goals

No authority/freshness lattices. No multi-digest reconciliation. No context
packs. No role frameworks (a role is a 30-line preset). No status documents.
No refusal-wall validation. No recursive self-build as proof. The graph
taxonomy is bounded by the canonical `NODE_TYPES` and `EDGE_TYPES` sets in
`agentos/graph.py` — new types require a demonstrated need.

## Layout

- `agentos/graph.py` — append-only artifact graph (SQLite, two edge classes)
- `agentos/oracle/` — planning conversation over provider-neutral transports
- `agentos/attention.py` — Decision/Answer/Receipt + notification channels
- `agentos/runner/` — adapter seam, worktrees, supervisor, verification, delivery
- `agentos/overseer.py` — bounds, mid-run checkpoints, cross-provider gate
- `agentos/service.py` — the mission state machine
- `agentos/skillscan.py` — read-time skill candidates from repeated work (writes nothing)
- `agentos/server.py`, `agentos/web/` — the web control surface (Tailscale-ready)
- `agentos/cli.py` — `agentos serve | show | run | doctor | state-permissions`

State root: `~/.local/state/agent-os-v1/` (the legacy product's root is
untouched). Donor code vendored from the audited `agent-os` spine is marked
`# vendored:` with its origin.

## Test gate

The canonical verification command is
`python3 tools/release_gate.py --focused`. It checks structure ceilings and
asset routing; approved mission commands verify the affected behavior.
Operator landing selects focused checks from the existing architecture map.
Deployment runs those checks plus a disposable product smoke check: real HTTP
pages/assets, native server and worker startup on PostgreSQL, and a mission
reaching MERGED in a private Git remote with deterministic providers.
The gate Python needs this checkout's `postgres` and `analytics` extras
(`python -m pip install '.[postgres,analytics]'`) and installed PostgreSQL 18
binaries. It creates socket-only temporary databases, never using a live DSN.
Unit test modules can use the same kind of database: subclass `NativeCase`
from `tests/native_case.py` to get a `ProjectGraph` on a private cluster per
test class (`tests/test_portfolio_native.py` is the pattern). The Fly gate
image carries PostgreSQL 18 too, so those modules run when shards offload.
`tools/operator.py prove` runs modules with that gate Python when it is installed.
Existing disposable command proofs are registered in `tests/gate_manifest.json`
and selected through `agentos/test_impact.py` alongside architecture declarations.
Whole registered test modules in the selection run through the sharded gate
(`tools/test_gate.py --gate-module`): ten calibrated shards, the wedge
watchdog, and no wall-clock deadline, exactly as the full gate ran them. The
remaining items (single test methods, unregistered modules, and PostgreSQL
command proofs) run in up to four isolated workers. Each of those items has
its own five-minute budget (ten minutes for the registered native rehearsals
named in `EXTENDED_CHECKS` in `tools/release_gate.py`), and that pool has a
hard fifteen-minute ceiling: an item starts only when its full budget fits
before the ceiling, and anything not started is recorded as incomplete, never
as a truncated failure. The smoke runs outside nested mission containment and has
a five-minute budget. A timeout or skipped required check is incomplete
proof, never success. Missing coverage names the path and blocks once; it never
falls back to the full suite. A change may declare coverage for an unprotected
tool it touches in its own `SUPPORT_CHECKS`; protected paths and production
modules use only the running driver's declarations. Mission review and approval policy is unchanged.

`python3 tools/test_gate.py` remains an explicit, on-demand full-suite command.
It is not a routine merge or deployment requirement and is not scheduled.

## Kimi live acceptance (operator only)

Checked-in Kimi streams provide deterministic integration coverage, not a live
provider claim. After this integration is merged and deployed, create one
bounded real mission with execution engine `kimi` and digest-approve it through
the normal flow. Let normal verification produce green Evidence and let an
eligible, non-Kimi reviewer approve it.

Then, outside the agent sandbox on the deployed host, run
`python3 tools/verify_kimi_live.py MISSION_ID`. This read-only operator check
requires a Kimi Run, authoritative provider exit zero, recorded session and
usage data, green Evidence, and an approving cross-engine Review. It performs
no provider launch, approval, production graph mutation, delivery, or merge,
and is intentionally never run by repository verification.

## Phase engine mixer

Planning intake independently selects the Oracle planning engine, execution
engine (`auto` uses risk-and-size routing), and preferred reviewer (`auto` uses
independent-review order). Grok, OpenCode, Kimi, and the executor are ineligible as
explicit reviewers. Canonical `engine_mix` evidence is approval-digest-bound;
the compatibility `engine` field always equals its resolved executor. When a
policy recommendation lacks an execution adapter, the deterministic configured
fallback is recorded as `auto_fallback` with a named reason—not as an override.
