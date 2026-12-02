---
title: Adaptive multi-model routing for Agent OS
source: ~/.claude/plans/review-this-and-propose-woolly-sunrise.md (Claude Code plan-mode file, imported 2026-09-11)
fetched: 2026-08-25
topics: session plan, claude code, agent os
kind: historical
corpus_status: historical
status: session plan record; outcome and current status live in the graph, not here
---

# Adaptive multi-model routing for Agent OS

## Context

Brian's complaint: Agent OS supports six engines (codex, claude, grok, kimi,
opencode/DeepSeek V4 Pro, muse) plus remote hosts, yet nearly everything runs
on claude (421/799 missions; 17 of the last 20). He supplied an August 2026
SOTA review of harness-native routing (Cursor Router, Factory/Droid, Not
Diamond, ACRouter). Its core insight matches our evidence exactly: **the
bottleneck for routers is information deficit, not reasoning power.**

Agent OS already owns the ACRouter loop shape — a per-class outcome ledger
rebuilt from the graph (routing_ledger.py), a mechanical verifier stack, and
recorded routing rationale on 799/799 missions. The loop runs and works. It
is starved and bypassed, not missing.

## Diagnosis (explored 2026-08-25, read-only, file:line evidence held)

The causal chain that collapses everything onto claude:

1. **74.5% of engine choices bypass routing** (`owner-directive` on 595/799
   — operator/spec habit). grok and muse have NEVER been auto-routed.
2. **When routing runs, only claude and codex can qualify.** The
   qualified-ledger rule (resolve_routing, agentos/routing_ledger.py:235)
   rejects grok/kimi/muse as `cost-incomplete` forever: grok-4.6 is
   explicitly `unpriced` in rate_card.json; kimi and muse adapters emit
   `tokens: null, cost_usd: null` on 62/62 and 26/26 run.usage events.
   opencode/muse die on `below-merged-threshold` (5) — a cold-start trap
   with no exploration mechanism. Result: 163/181 ledger decisions → claude.
3. **The starved engines are not weak**: grok 21/21 merged in service-core,
   kimi 14/14, muse 3/3 — 100% merged rates that can never win because their
   cost cell is null. They are eliminated for being unmeasurable, not
   expensive.
4. **The comparison itself is rigged**: claude's `reported` dollars are
   ranked against codex's `imputed_split` estimate, and rate_card.json:59
   prices the claude engine as sonnet-5 regardless of the model actually run
   (model is recorded on only 26/799 missions; run.usage has no model field).
5. **Dispatch never adapts**: a red engine means queued-forever + page the
   owner (service.py:7387); retry_run re-validates the digest so the engine
   can never change; there is no escalation on failure and no tier concept
   in live code.
6. **Class taxonomy is too coarse**: classify_mission dumps 466/799 missions
   into `service-core`, the one class where claude's data advantage is
   overwhelming. Policy classes `hardest-design` and `research` are
   unreachable dead cells (not producible by classify_mission).
7. **Doctrine-vs-code rot**: the "review never below opus/gpt-5.6" floor is
   NOT implemented — overseer.py:1411/1617 pass no model, and the claude
   reviewer runs on whatever the CLI's host default is. `capability_tiers`,
   `review.cross_vendor_required` (a policy key flagged safety_floor with
   zero readers), `review.effort_tier`, per-class `per_mission_token_cap`
   (validated, never enforced), and the risk×size reviewer tiers are all
   dead machinery. AGENTS.md's AR-6 claim is stale (the $0-subscription bug
   is fixed; the mutated form is the cost-incomplete lockout above).
   policy.json says claude=1 slot; the live env override says claude=3.
   `execution_effort` is honored by codex only.

## Plan — a phased program of bounded pipeline missions

Ordered by leverage. Each item is one mission-sized package (envelope ≤6
files / ≤1200 lines unless noted); they queue as graph Ideas and run through
the normal pipeline — routed, wherever eligible, onto the very fleet this
program is trying to activate.

### Phase A — feed the ledger (the unlock; everything else is downstream)

**A1. Usage + model capture for kimi, muse, grok adapters.**
Parse token counts (and cost where the CLI reports it) from each engine's
CLI output/session artifacts and emit them on `run.usage`; add a `model`
field to run.usage and record the effective model on every run (adapters
already know their default: runner/kimi.py:40, runner/muse.py:42,
runner/grok.py:33). Surfaces: agentos/runner/{kimi,muse,grok}.py,
agentos/service.py usage-event writer, tests. Without this, no economics
exist for half the fleet.

**A2. Rate-card truthfulness.**
Price grok-4.6 (published price, else a named `estimated` basis entry);
price the claude engine by the ACTUAL recorded model (from A1) instead of
hardcoding sonnet-5; keep per-basis labeling. Surfaces:
agentos/rate_card.json, agentos/routing_ledger.py cost projection, tests.

**A3. Comparable-basis qualification.**
Replace the binary `cost-incomplete` lockout in resolve_routing with tiered
evidence: rank all candidates within a class on the SAME basis (imputed for
everyone when any candidate lacks reported cost; tokens-per-merged-PR as the
final fallback economics). A cell is disqualified only when it has no token
evidence at all. Keep every rejection reason recorded as today. Surfaces:
agentos/routing_ledger.py (resolve_routing, _ledger_row), tests.

### Phase B — let the fleet win

**B1. Deterministic exploration quota (cold-start fix).**
New policy key `routing.exploration_interval` (default N=5, 0 disables): on
low-risk auto-routed missions, every Nth decision per class routes to the
least-sampled eligible engine still below LEDGER_MERGED_THRESHOLD, recorded
as `winning_rule: "exploration"` with full evidence. Deterministic (counted
from graph state, no RNG), bounded to risk_tier=low, never overrides
owner-directive or health gates. This is the ACRouter/bandit idea reduced to
an auditable rule. Surfaces: routing_ledger.py, policy.py, tests.

**B2. Split `service-core` + delete unreachable classes.**
Extend classify_mission so the 58%-of-everything class splits along already-
recorded evidence (writable-path surface families it already inspects), and
either make `hardest-design`/`research` producible or delete their rows
(build→flip→delete). Surfaces: routing_ledger.py, routing_policy.json,
tests.

**B3. Default operator tooling to auto-routing.**
fastlane ship / spec templates stop naming an execution engine unless the
work genuinely requires one; the spec-authoring skill gets the rule "engine
is the router's job — name one only with a reason". Also make
owner-directive respect the eligibility check it currently skips
(routing_ledger.py:254 returns before any health/eligibility guard).
Surfaces: tools/fastlane.py, skill doc, routing_ledger.py, tests. This
attacks the 74.5% bypass directly.

### Phase C — adaptivity

**C1. Failure escalation cascade.**
When a mission's successor is planned after a real (non-infrastructure)
failure, resolve_routing escalates one capability step (workhorse→frontier)
and records `winning_rule: "escalation"`. Composes with best-of-N (already
N=5 on second failure). Surfaces: routing_ledger.py, planner.py, tests.

**C2. Engine-unavailable re-route door.**
Replace queue-forever with one owner Decision after a policy-set stall
window: "Re-route to <next eligible engine> (records a fresh approval) /
keep waiting". Never automatic — approval digests bind the engine, so
re-routing is a new recorded approval, one click instead of a dead mission.
Surfaces: service.py, attention.py, policy.py, tests. (Enforcement-layer:
guarded lane, serialized.)

### Phase D — honesty and demolition (repo principles: enforce or delete)

**D1. Implement the review model floor.** Pin the claude review transport to
claude-opus-5 (standing owner ruling: "on any downgrade Opus 5 — everywhere
Claude picks a model"); codex's gpt-5.6-sol default already satisfies its
half. Wire `review.cross_vendor_required` (safety_floor key, zero readers)
into the chain builder or delete it. Unify the three unsynchronized
review-ineligibility lists (mission.py:44, transport attrs, service.py:12931
literal) into one authority. Surfaces: oracle/transport.py, cli.py,
service.py, mission.py, tests.

**D2. Delete dead routing machinery.** capability_tiers block + the never-
called floor functions, `effort` block, `review.cheap_second_opinion`/
`review.ineligible` policy-json entries, `per_mission_token_cap` (enforce or
delete — delete), retired shadow-candidate rows, `routing.build_routing_
decision`/`planning_rationale` dead wrappers. Correct the stale AR-6 line in
AGENTS.md and the stale precedence note in routing_policy.json. Surfaces:
routing.py, routing_policy.json, policy.py, AGENTS.md, tests.

**D3. Reconcile slots.** One authority for engine.slots: align
tools/deploy_posture.env (claude=3) with policy.json (claude=1) — proposal:
drop the env override, let the typed policy registry own it, and set a
fleet-shaped default (claude=2, codex=2, others 1). Surfaces:
tools/deploy_posture.env, docs/OPERATIONS.md, posture-consistency test.

### Measurement (defines success; ships with Phase A)

Add a `routing` scoreboard panel: trailing-14d engine share, winning_rule
distribution, ledger qualification coverage (qualified cells / cells with
missions), cost-basis coverage per engine. Targets after the program: ≥4
engines qualification-capable, auto-routed share ≥50% (from 25.5%), claude
mission share materially below 50%, cost-per-merged-PR comparable on one
basis across the fleet. Surfaces: scoreboard.py, tests.

### Explicitly NOT proposed

- No ML complexity classifier, no learned router, no external routing proxy
  (Not Diamond etc.) — the deterministic ledger + exploration + escalation
  covers the same ground auditable-first, and the repo forbids speculative
  abstraction. Revisit only if the measured panel stalls.
- No mid-session model switching inside a run — engines are CLI sessions
  here; switching costs a fresh context (cache economics say don't).
- No new node types; all evidence rides existing Events/payloads.

## Owner rulings (2026-08-25)

- Exploration quota approved: low-risk classes only, every 5th auto-routed
  decision, deterministic and recorded (B1 as specced).
- Build via pipeline missions, not direct operator landings.

## Execution path

Queue A1-A3 + measurement as four Ideas immediately (A1 is dispatchable
now); B and C Ideas follow once A's data exists (B1 needs A3's qualification
rework; C1/C2 are independent but lower leverage). D1 is a real safety gap —
queue alongside Phase A. D2/D3 are cleanup — queue behind B. Sequenced
dependencies go in each Idea's `## Dependencies` section so Brain planning
respects them.

## Verification

- Each mission carries its own focused registered-lane proofs (routing:
  tests/test_routing*, ledger: the routing_ledger suites, scoreboard suites)
  plus the unconditional exact-main deploy gate.
- Program-level proof is the new scoreboard routing panel: watch engine
  share and winning_rule distribution shift over the following two weeks of
  normal backlog traffic; the panel replaces anecdote with the graph.
- A2/A3 get a fixture replay: rebuild the ledger over the existing 799-
  mission graph read-only and assert grok/kimi/muse cells become qualified
  with the recorded token evidence once A1 data flows.
