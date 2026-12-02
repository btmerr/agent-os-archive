# Graph insights, analytics + visualization ideas — 2026-08-07

Prompt: "I'm not sure we are using the full potential of the graph and its
data." Brainstorm of what the append-only graph could yield beyond today's
read products, grounded in the actual schema.

## The thesis

The graph is an **event-sourced telemetry record of an entire autonomous
software factory** — and today's read products (scoreboard, evidence packs,
replay, impact, subgraph explorer) are *operational* views: they answer "what
is this mission / is the system healthy." Almost nothing yet answers
*longitudinal* questions: what's getting faster, what's getting cheaper,
where does work die, what does Brian's attention cost, which practices
actually pay. That's the untapped layer — and the substrate is unusually
good for it:

- **12 node types** (`Idea, Conversation, Mission, Decision, Answer, Run,
  Event, Evidence, Review, Receipt, PullRequest, Memory`) and **10 edge
  types** (`derived_from, supersedes, proposes, decides, answers,
  executed_as, produced, reviewed_by, delivered_as, receipt_of`) —
  `agentos/graph.py:54-64`. The lifecycle is *causally linked*, not just
  logged.
- **ULID ids = millisecond timestamps for free** on every node — every
  analysis below gets time series without any new instrumentation.
- **Append-only + supersedes edges** = full history of corrections; nothing
  is ever lost, so survival/retraction analyses are possible (most shops
  can't do these because they overwrite).
- Runs carry tokens/cost/engine/model/effort; Reviews carry verdicts +
  blockers + shadow pairs; Decisions/Answers carry the entire human-in-loop
  record; prompt_registry stamps (template, version, digest) on every
  assembled prompt; epoch archives preserve deep history verifiably.

## The enabler (build this first): an analytics mart

**Implemented 2026-08-24:** `tools/graphmart.py` now builds an owner-only,
epoch-aware SQLite mart and emits the first State of the Factory JSON/Markdown
report. SQLite is used instead of DuckDB/parquet because the repository's
dependency policy does not permit a convenience dependency. The flattened
schema and read-only snapshot contract are unchanged from this proposal.
The report now compares each window with the preceding equal window for
throughput, lead time, owner attention, post-approval autonomy, and stage
flow time. Missing or zero baselines stay null instead of producing a false
trend, and the comparison reuses the mart rows already loaded for the report.
The attention ledger now ranks Decision kinds by observed response wait,
counts answers over one hour, and shows current terminal outcomes for each
Decision cohort. It does not call response latency "pipeline stall" or "owner
time": both remain null because Decision linkage proves neither blockage nor
time spent composing an answer.
The survival ledger now groups mature merges by the engine on the exact Run
named by the merge Receipt. It reports 30-day survival with Wilson intervals
and total non-prepared Run cost per surviving Mission; any unpriced Run keeps
the cohort's cost-per-survivor null.
Reviewer calibration now has a separate 30-day mature cohort. It reports an
approved-durability proxy and a same-head false-block proxy with explicit
eligible counts and Wilson intervals; recent review activity no longer stands
in for settled correctness.
Executor prompt cohorts now assign each Mission to the exact template triple
on its first non-prepared Run. The report shows terminal success and later-Run
proxy rates with Wilson intervals, leaves missing provenance unattributed, and
does not score non-final Missions. It labels the cohorts observational because
prompt versions were not randomly assigned.
The auto-report job now runs the same overlap-safe rolling seven-day refresh
from the deployed checkout at load and every 24 hours, keeping `/pulse` inside
its 36-hour freshness window. It owns no graph writes, model turns, or second
report implementation; manual and scheduled refreshes share one lock and
publish private report files atomically.
The refresh also emits a private, self-contained 60-second graph film from the
same epoch-aware mart. It uses real artifact birth times, asserted causal links,
direct-labeled type lanes, and epoch chapter jumps. Reduced-motion users get the
complete still plus manual scrubbing; the exact chronological artifact list is
the text equivalent. The bounded renderer covers up to 20,000 weekly artifacts
and says "newest" when it must truncate rather than implying full coverage.

Everything below becomes a SQL query instead of a bespoke Python read-path if
one tool exists: **`tools/graphmart.py`** — snapshot the live SQLite
(point-in-time copy, exactly the `bench_graph.py` discipline: never open the
live DB writable), union in epoch archives (`epoch.py export` already
exists), and flatten the JSON payloads into a small star schema
(DuckDB/parquet): `missions`, `runs`, `reviews`, `decisions+answers`,
`events`, `memories`, `edges`. Deterministic, versioned, read-side only,
state-root-confidential (0600, operator-only — this is telemetry about
private repos).

Payoff: notebooks, ad-hoc DuckDB queries, any BI tool, and every dashboard
idea below shares one cheap substrate instead of each growing another
hand-rolled graph scan (the slop-sink pattern server.py route ladders
already exemplify). It also gives mission_show-class cost pressure an
escape valve (bench doc: 3.7–4.0s uncached is the top operator cost).

---

## Idea clusters

### A. Factory flow — "where does time and work go"

1. **DORA metrics, mechanically derived.** Deployment frequency (deploy
   Receipts), lead time (Idea ULID → merge Receipt), change-failure rate
   (merged missions later superseded/reverted), MTTR (FAILED →
   recovered-and-merged interval). The industry-standard four, computed from
   causal edges rather than survey data — a genuinely rare artifact. Trend
   them weekly.
2. **The mission funnel / Sankey.** Idea → planned → SPEC_READY → approved →
   run → verified → reviewed → delivered → merged, with drop-off and
   *destination* at each stage (failed / superseded / retired / stalled).
   One picture answering "where does work die." The transitions.py legal-exit
   map gives the exact stage vocabulary.
3. **Wait-time vs work-time decomposition.** AR-2 was justified by one
   hand-measured number (36.5% of wall-clock was lease wait). Make that a
   standing instrument: per mission, decompose wall-clock into
   owner-wait (Decision open → Answer), queue/admission wait, engine
   compute, verification, review. The stacked-bar trend shows exactly which
   investment (more slots? faster review? fewer decisions?) buys throughput.
4. **Throughput + concurrency heatmaps. Implemented 2026-08-25.** The weekly
   report shows merges by UTC hour×weekday and reconstructs active-pipeline
   intervals from durable state transitions. Historical utilization against
   the configured cap remains null: admission did not record the cap,
   occupancy, or blocker snapshot needed to project old policy honestly.

### B. Attention economics — "what does Brian cost, and what pays him back"

5. **Owner-attention ledger.** Decisions raised/answered per week,
   time-to-answer distribution (Decision ULID → Answer ULID), decision-kind
   Pareto (which kinds dominate — approval? recovery? checkpoints?), and
   **pipeline-stall cost**: wall-clock the pipeline spent blocked on an open
   Decision. "Your 12 answers this week took a median 4 minutes but three
   >1h waits cost 9 pipeline-hours" is the single most actionable sentence
   this system could tell its owner.
6. **Autonomy index as a standing series.** The 2026-08-02 autonomy tests
   proved zero-touch runs exist; the graph can score *every* mission by
   owner touches (answers, retries, manual verbs) and trend the untouched
   fraction — the north-star metric for "the system runs itself," with the
   infra-vs-mission failure split the scoreboard already knows.
7. **Notification efficacy. Implemented 2026-08-25.** attention.py writes scheduled/suppressed/
   delivered Receipts with episode identity: measure which pushes get acted
   on (Answer follows within X), which get re-raised, which tiers over- or
   under-fire. The report now follows the exact Decision and Receipt lineage,
   separates scheduled, suppressed, attempted, confirmed, ambiguous, and
   failed delivery, and reports answer-after-confirmed-delivery lag. It calls
   that an association, not proof that the notification caused the answer.

### C. The engine lab — "which model earns its slot" (feeds the adoption plan)

8. **Engine league table with confidence.** Scoreboard cells exist; add
   time-windowing, Wilson intervals on merged-rate, and $/merged-PR with the
   AR-6 imputed-vs-reported basis labeled. Small-sample honesty built in
   (the ledger's ≥5-mission rule visualized).
9. **Survival-adjusted cost.** Append-only + supersedes = you can measure
   the **half-life of shipped work**: of the lines/missions engine X merged,
   how many were superseded within 30 days? "Cost per merged PR *that
   survived a month*" is a far truer engine price than cost per merge — and
   almost nobody can compute it. Pairs with slopcheck deltas per engine.
10. **Reviewer calibration (precision AND recall).** Shadow pairs give
    agreement; supersession/revert chains give ground truth. A blocked
    mission whose respin merged unchanged ≈ false block; an approved mission
    superseded for defect ≈ miss. Score binding reviewers the way the shadow
    candidate is scored — the review floor gets evidence, not just doctrine.
11. **Prompt-template outcome cohorts. Implemented 2026-08-25.** The weekly
    report assigns each Mission to the exact `(template, version, digest)` on
    its first non-prepared Run, then reports terminal success and later-Run
    proxy rates with Wilson intervals. Missing first-Run provenance stays
    unattributed, and non-final Missions stay out of outcome rates. These
    historical cohorts are observational, not a controlled experiment:
    template versions were not randomly assigned, and engine/task mix changed
    over time. A later Run is an additional-execution proxy, not a model turn
    or proven correction.
12. **Thinkslop index. Implemented prospectively 2026-08-25.** The report
    groups reasoning-token coverage by engine×model. Final manifest
    observations now record added plus removed diff lines, so new completed
    Runs can report reasoning tokens per changed line. Historical Runs remain
    explicitly missing instead of receiving an inferred denominator; zero-line
    no-op candidates keep the ratio null.

### D. Code + repo intelligence — "where is risk concentrated"

13. **Hotspot risk map. Implemented as a declared-scope view 2026-08-25.** writable-path frequency × failure/block rate per
    module, overlaid on slopcheck's mass×churn hotspots — predicts where
    the next failure lands and which module most needs the guarded lane.
    The shipped report groups declared writable paths, known terminal outcomes,
    and observed review blocks. It does not claim that a declared path changed
    or caused an outcome, and it does not substitute current slop mass for a
    missing historical measurement.
14. **Gate intervention ledger. Implemented 2026-08-25.** Every preflight refusal, drift-gate red, checkpoint
    Decision, review block is a graph artifact. Count defects caught per
    gate per quarter — the enforcement layer earning its keep, visibly.
    The report counts only observed interventions and eligible samples. It does
    not call them defects or ROI because the graph does not yet bind a stable
    finding identity to later human adjudication, and some refused invocations
    never produced a graph fact.
15. **Artifact-lineage aggregation. Implemented 2026-08-25.** impact.py answers per-node; aggregate it:
    which artifacts sit upstream of the most downstream work, which
    Idea spawned the largest subtree (the "load-bearing ideas" view). The
    implementation reuses impact.py's public edge-direction contract, stays
    within one epoch, bounds node and depth traversal, and keeps truncated
    lower bounds out of exact rankings. It labels the result artifact lineage,
    not code or runtime blast radius.

### E. Knowledge + memory — "does institutional memory pay"

16. **Memory utilization + efficacy. Implemented prospectively 2026-08-25.** Planning selects Memories
    relevance-ranked (memory_context); merge Memories are written at
    merge_finalized. Close the loop: which Memories actually get selected,
    and do missions whose plans cited memory X outperform? Retire dead
    memories; promote load-bearing ones. Same question for prior_art
    blocks: hit-rate of prior-art warnings that changed a plan. Planning now
    records exact selected Memory and prior-art Mission IDs. The report shows
    selection coverage and observational terminal-outcome cohorts with Wilson
    intervals. Old plans remain unattributed, and the report does not claim
    that a selected item caused or changed a plan.
17. **The ship log. Implemented 2026-08-25.** Merge Memories + intent traces render a
    provenance-backed changelog: what shipped this week, from which Idea,
    proven how. The report joins merge Memories to same-epoch Missions and
    merge Receipts, orders the bounded log newest first, and exposes missing
    provenance instead of silently dropping incomplete rows.

### F. Narrative + ambient surfaces — "make the power visible"

18. **"State of the Factory" weekly auto-report — generated BY the
    factory.** A docs-sweep-class mission (cheap engine) reads the mart and
    writes the weekly report: KPIs + deltas + anomalies + one chart per
    cluster above. The system reporting on itself is both the dogfood and
    the demo. Delivery via the existing digest channel.
19. **Graph time-lapse.** The force-graph explorer is vendored; ULIDs give
    birth times. Animate the graph growing from epoch genesis — watch ideas
    spawn missions spawn runs/reviews/merges. The single coolest artifact
    for showing outsiders what this system *is*, and epoch cuts give it
    chapters.
    The first bounded in-product slice shipped 2026-08-25: the existing Graph
    surface now plays or keyboard-scrubs its loaded window by real artifact
    timestamps, reveals an edge only after both endpoints exist, freezes live
    arrivals while inspecting history, and keeps the list view as the exact
    accessible equivalent. Reduced-motion users keep manual scrubbing while
    autoplay stays off. The control labels the localized cutoff and visible
    count, and preserves the existing truncation warning.
    The second bounded slice shipped 2026-08-25: the daily factory refresh now
    writes a private rolling seven-day HTML film from the epoch-aware mart. The
    standalone artifact plays for 60 seconds, namespaces carried node IDs by
    epoch, shows chapter jumps, and includes an exact artifact list. It stays
    owner-only under the analytics directory. A public share/export or
    prerecorded video remains blocked on the explicit redaction layer already
    required by this plan.
20. **Ambient wall dashboard. Implemented as responsive Pulse 2026-08-25.** A cockpit "calm mode": today's merges,
    active runs with stage, open decisions, burn, autonomy index — the
    factory-floor Andon board. The tailnet-only `/pulse` surface now also shows
    throughput, memory selection, notification outcomes, gate interventions,
    the provenance-backed ship log, advisory approval cohorts, and stage
    timing. The layout collapses to one column on a phone without hiding the
    evidence labels or missing-data states.

### G. Predictive — "the graph starts advising"

21. **Approval-shape outcome cohorts. Implemented 2026-08-25.** Features the graph already has
    (class, paths-vs-hotspot overlap, engine, spec size, prior-art hits,
    author) × historical outcomes → "missions shaped like this failed 40%
    of the time" surfaced IN the approval card. Advisory only, never a gate
    — but it makes the approval decision informed. The shipped slice is an
    aggregate report, not an individual risk score: it uses only facts known
    at approval, excludes post-approval leakage, requires five known terminal
    outcomes, and shows Wilson intervals. It cannot gate or alter a Mission.
22. **ETA + signal drift. Implemented 2026-08-25.** Stage-duration distributions per class
    give honest ETAs for the Builds surface ("usually merges in ~40m") and
    turn the watchdog's "taking longer than expected" from a constant into
    a percentile. Canary/quota Event streams get simple drift alarms
    (engine's 429 rate tripled this week). The report emits stage p50/p90 only
    at five or more observations, and the Builds web surface now preserves and
    renders the shared stage-progress contract. Signal drift compares equal
    windows with valid denominators and stays descriptive; it does not page or
    change execution.

## Honest remaining fact gaps

The plan is complete at the boundary of facts the graph can currently prove.
These outputs remain null by design:

- Owner response latency is measured, but owner labor and time that a pipeline
  was causally blocked are not recorded. The report does not convert one into
  the other.
- Historical admission capacity, occupancy, and the cap that bound a launch
  were not recorded. Current concurrency can be reconstructed; utilization
  against old caps cannot.
- Gate interventions lack stable finding IDs and later adjudication. The
  report counts observed interventions, not defects caught or financial ROI.
- Public graph films remain blocked on a redaction and privacy contract. The
  mart, film, report, and Pulse stay owner-only on the state root and tailnet.

---

## Ranked shortlist (what I'd actually build first)

1. **The mart** (`tools/graphmart.py`) — the enabler; everything else
   becomes cheap. One mission.
2. **DORA + funnel + wait-decomposition dashboard** (A1–A3) off the mart —
   the highest insight-per-effort view of the whole system.
3. **Attention ledger + autonomy index** (B5–B6) — measures the thing the
   product actually promises (owner time back).
4. **Weekly auto-report mission** (F18) — compounding value, zero marginal
   owner effort, and it exercises the mart continuously.
5. **Survival-adjusted engine cost + reviewer calibration** (C9–C10) —
   directly powers the engine-adoption plan's audition verdicts.
6. **Graph time-lapse** (F19) — the interactive slice, private weekly film,
   and epoch chapters are shipped. Public sharing and prerecorded video wait
   for the explicit redaction layer; the graph data is still confidential.

## Constraints to respect (all already established in-repo)

- Read-side only; snapshot before reading (bench_graph discipline); never
  the live DB writable.
- Epoch awareness: longitudinal views must union `archive/epoch-001` +
  current (export verb exists).
- AR-6 honesty: every $ figure labeled reported/imputed/unpriced; null over
  zero on empty denominators (the scoreboard's "no data must never read as
  perfect" rule generalizes to every chart here).
- State-root confidentiality: marts and dashboards are operator surfaces
  (0600, tailnet), never public artifacts, until an explicit redaction
  layer exists.
- Predictive outputs advise, never gate (mid-run judgment invariant).

---

## Part 2 — Presentation layer: exposing the analytics (2026-08-07 follow-up)

Design thesis: the product aesthetic is calm luxury (dual-voice type, amber
discipline, quiet surfaces) — so the analytics layer must NOT be a
dashboard-cockpit. One hero stat per surface, motion only when something real
happened, progressive depth (consumer sees the story; operator clicks through
to the dense mart-backed views). And **honesty as luxury**: every chart
inherits the scoreboard ethics — null over zero, reported/imputed/unpriced
labels, intervals on small samples — worn visibly, as a brand feature.

Surface map:

1. **The Pulse** (`/pulse`, wall-mode web page / iPad on a stand): ambient
   factory heartbeat. Active builds breathe (slow indigo pulse), merges land
   as single sage ticks, amber appears only for a real open Decision; footer
   carries the day's DORA strip. An Andon board with the cockpit stripped
   out. (Mockup rendered in session 2026-08-07.)
   The first mart-backed slice shipped 2026-08-24: live Building/Needs-you
   state, post-approval autonomy, DORA measures, stage evidence, flow-time
   tails, and confidence/cost-labeled engine evidence. It reads the existing
   Build projection plus one bounded private report; live merge ticks remain.
2. **The leverage number as Work-home hero** (web + iOS): agent-hours per
   hour of owner attention, from the attention ledger (B5). The ratio IS the
   value proposition; give it the biggest type in the product.
3. **Weekly "Wrapped"** (F18 upgraded): the auto-report mission delivers a
   scrollytelling page — count-up numbers, self-drawing funnel — capped by a
   screenshot-ready story card (34m you / 61h agents / 23 finished / 92%
   untouched / 107×). Annual edition at year end. (Mockup rendered.)
4. **iOS Live Activities + WidgetKit**: a running Build as a Live Activity
   (stage progress on lock screen / Dynamic Island → sage check on merge);
   small widget = leverage + building/needs-you counts. Highest sexiness per
   effort; deepens the existing APNs investment; six-state projection maps
   nearly verbatim.
5. **Replay theater**: replay.py + flight recorder already reconstruct
   missions deterministically — add a scrubber. "Watch how this was made"
   per Build: prompt → diff growth → verification → review → merge.
   Provenance as cinema; uniquely possible because the causal graph exists.
6. **Epoch time-lapse** (F19 concretized): force-graph + ULID birth-times →
   auto-rendered 60s weekly film of the graph growing, epoch cuts as
   chapters. The shareable demo reel.
7. **Terminal chic** (operator layer): braille-dot sparklines in the TUI
   status bar (burn, merges/day, autonomy trend) — deliberately the opposite
   aesthetic of the consumer surfaces.
8. **Public ship log** (later; requires an explicit redaction layer): merge
   Memories + intent traces as a provenance-backed public changelog.

Build order note: 1–3 ride the mart (shortlist item 1) directly; 4 rides the
existing push/products contract; 5–6 ride replay/flight-recorder and the
vendored force-graph; none require new graph writes.
