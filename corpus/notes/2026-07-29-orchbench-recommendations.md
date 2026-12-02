# OrchBench review — recommended tasks for Agent OS

**Date:** 2026-07-29
**Status:** Retired recommendation; current Program and routing Ideas supersede its task list

This note is historical evidence, not an implementation plan. Do not recover
its task list as backlog.
**Decision owner:** Brian
**Source:** OrchBench — "Evaluating Multi-Agent Orchestration Plans in
Isolation via Deterministic Simulation" (arXiv 2607.25656)

## What the paper shows

OrchBench evaluates orchestration *plans* without executing the workers: a
deterministic simulator scores a task-DAG plan on quality, makespan, and
token cost, using per-subtask token/time budgets, cross-agent transfer
specifications with retention ratios, and content sensitivity classes
(robust / balanced / fragile). Headline results:

- Simulated scores correlate strongly with real Claude Code execution
  (Pearson r = 0.816, Spearman ρ = 0.771) at **1.3% of the tokens and
  10.3% of the wall-clock** (74× token reduction).
- **Transfer coverage beats agent count.** Correlation with final quality:
  transfer coverage 0.614; agent count −0.021. Raising the max-agent budget
  16 → 64 doubled agents used with almost no score change.
- Coordination collapses at scale: transfer coverage falls 0.981 → ~0.42
  moving from 500 to 1000 subtasks (≈900 missing handoffs).
- With a sufficient context limit (128k), multi-agent loses to single-agent
  — once working state fits one context, orchestration is pure overhead.
- Simulation screening is decision-grade: 0.800 pairwise accuracy for
  model selection from only 5 tasks.
- Observed planner failure taxonomy: dropped branches before synthesis
  (5.0%), artificial over-decomposition (6.3%), redundant verification
  layers (9.6%), arbitrary splits (6.7%).

## Why this maps onto Agent OS

Agent OS is an orchestration plane whose plans (mission specs) are today
judged only by preflight formalities, human approval, and *expensive
ground truth* — real execution. The routing ledger conflates planner and
executor blame. Handoffs (idea → Oracle → executor → reviewer → fix runs)
already show the paper's central failure mode in miniature: the review
prompt truncates diffs (a recorded-but-unused `truncated` flag), and the
newest-20 memory window drops task-critical context (the shared-memory
note's own finding). The paper's discipline — score the plan cheaply and
deterministically, attribute failures to planning vs execution, and treat
information retention as the first-class budget — fits our existing
advisory-first, owner-promoted culture.

Honesty caveat: OrchBench's domains (finance, DS-1000, Qasper, BIRD-SQL)
are not repo-coding missions, and r = 0.816 is *their* number. Every task
below is advisory-first and requires our own measured correlation before
anything binds.

## Recommended tasks (priority order)

### T1 — Handoff retention audit: make truncation a durable, first-class fact

**What:** Instrument every prompt handoff with a retention record — what
was included, dropped, or truncated, with sizes: idea→plan (memory block,
competing-work context), plan→executor (payload fields), executor→reviewer
(diff truncation, mission JSON subsetting), fix/continuation prompts,
mechanical redelivery. Persist the record with the flight-recorder artifact
ref (or Review/Run payload flag until that lands). Add a scoreboard cut:
churn/blocker rate of truncated-review missions vs untruncated.
**Why (paper):** transfer coverage is the strongest quality predictor
(0.614); missing handoffs are the dominant scale failure.
**Hooks:** `overseer._build_review_prompt` already returns `truncated`;
checkpoint code already distinguishes real vs truncated deltas.
**Vehicle:** one pipeline mission; enforcement-layer adjacent (overseer),
medium tier. Cheapest task here and pure measurement.

### T2 — Planner/executor attribution split in the ledger and scoreboard

**What:** Attribute outcomes to (planning engine+prompt version, execution
engine) pairs instead of a single engine. Classify plan-intrinsic failures
deterministically — writable-path violation deaths, size misjudgments
(approved envelope vs real diff), wrong/missing verification commands,
missing doc-path coverage (the C5 class) — separately from execution
failures. Extend `blocker_severity`-style mechanical classification; no
LLM judging.
**Why (paper):** orchestration quality must be isolated from worker
capability or the routing signal is confounded — exactly AR-6's warning in
a new form.
**Hooks:** `engine_mix` already records planner vs executor; blocked
reasons and replay classes are in the graph.
**Vehicle:** pipeline mission (scoreboard + routing_ledger + docs).

### T3 — Approval-time plan forecast on the Decision card

**What:** A deterministic pre-execution simulation of each SPEC_READY
mission from graph-history priors: predicted duration and token cost (from
similar-class mission history), admission queue wait (current leases,
cap K), conflict probability (writable-path overlap with active/queued
missions × historical conflict rates), serialization triggers (enforcement
prefixes, empty writable_paths). Rendered as an evidence block on the
approval card. Advisory only; never gates.
**Why (paper):** cheap simulation screening reached 0.800 pairwise
accuracy from 5 tasks; forecasts are decision-grade at ~1% of the cost.
**Hooks:** `_admission_blocker`, routing ledger durations, mission
summary rows already expose the inputs.
**Vehicle:** pipeline mission; touches service.py projections (high tier).

### T4 — Replay-based plan benchmark (OrchBench-for-Agent-OS)

**What:** Offline harness: historical idea texts → candidate planner
(prompt version × engine) → generated spec → deterministic scoring against
recorded ground truth: writable paths asked vs files actually touched by
the merged diff; verification commands vs what actually gated; size
judgment vs real diff; interview necessity vs recorded owner answers.
Validate the harness the paper's way: correlation of plan scores vs real
outcomes on held-out missions, adopt only if material (their bar ≈ 0.8).
**Why (paper):** this is the isolation methodology itself, and it is the
missing fitness function for the GEPA prompt-evolution idea — plan quality
scored at ~1% of execution cost.
**Depends:** prompt registry (flight-recorder M1) for version attribution.
**Vehicle:** tools/ + fixtures; offline; no serve-path changes.

### T5 — Parallelism calibration from recorded coordination failures

**What:** Scoreboard panel correlating effective concurrency with
conflict-recovery rate, mechanical-redelivery rate, and lease-wait share
of wall-clock; recommend cap K from evidence instead of default. Encode
the paper's decomposition doctrine into the spec-authoring skill: do not
split work that fits one context/envelope (their 128k finding matches our
own empirics — merged median 4 files, churned median 8), and treat
redundant verification layers / arbitrary splits as named spec smells.
**Why (paper):** agent count beyond need is pure overhead; over-
decomposition and redundant verification are the top observed DAG faults.
**Vehicle:** scoreboard mission + a docs/skill edit; low risk.

### T6 (deferred) — Mission dependency DAGs

Multi-mission programs are manually sequenced today. A first step would be
dependency references between queued Ideas — but edge-taxonomy growth is
capped by invariant, so this needs an owner decision on representation
(reuse `derived_from` with a method marker, as Memory did). Only worth it
once T3's simulator exists to score DAG plans. Explicitly deferred.

## Relationship to existing work

- **Flight recorder / data-architecture plan (saved 2026-07-29):** T1's
  retention records and T4's prompt-version attribution consume its M1
  prompt registry and CAS artifacts.
- **Shared-memory recommendation (2026-07-29):** governed `search_memory`
  directly raises idea→plan transfer coverage — same finding, same fix.
- **Deslop plan (saved 2026-07-27):** scoreboard-panel + advisory-first +
  owner-promotion pattern is reused by T1/T2/T5; slop deltas join T2's
  per-(planner, executor) attribution as grading dimensions.
- **AOSV1-083 (candidate run comparison):** T3's forecast and the paper's
  screening result strengthen the case for simulation-screened candidate
  selection before spending real execution budget.
- **GEPA note:** T4 is the fitness function; the paper supplies the
  validation methodology (simulated-vs-real correlation on held-out data).

## Non-goals

No LLM-simulated agents, no new node/edge types without an owner decision,
no gating on any forecast until measured correlation on our own missions
justifies promotion, and no multi-agent fan-out features — the paper's own
core finding argues for fewer, better-briefed agents, which is already the
Agent OS envelope philosophy.
