# Program continuity surface with system observability

Status: proposal, 2026-08-31. Owner requested a detailed plan for the queued
Idea 01M17YP6725M1T0H31ZGC3D4NN (Program continuity and evidence surface),
extended with OpenTelemetry, Grafana, and Fly fleet visibility.

## Outcome

One calm owner surface that answers "what is going on across all of my
assets, models, and jobs" without raw Mission vocabulary:

- The approved Program: parent outcome, verified progress, dependency map,
  active/blocked children, evidence gaps, hypothesis, recovery options, and
  "what changed since you looked away."
- The fleet: every live Fly machine (deploy-gate shards, bench cells,
  future executors), its role, age, and cost.
- The engines: per-engine health, queue of work, token/cost burn by model.
- The jobs: gate cycles, missions in flight, bench cells, each with phase
  timing sourced from traces, not guesses.

## What already exists (build on, do not rebuild)

- `agentos/program_contract.py` + `program_reducer.py`: canonical Program
  revision facts with descendant-closure invalidation (merged).
- `agentos/program_product.py`: the read-only owner projection with copy
  and fixture-driven parity test (merged; no rendering surface yet).
- Web cockpit (`agentos/web/`, guarded path), TUI (`agentos/tui.py`),
  native iOS app, Brain surfaces (`/brain`).
- Fly: Machines REST orchestration proven in `agentos/runner/fly_gate.py`;
  Fly exposes Prometheus metrics for the org at fly-metrics.net with a
  managed Grafana.

## Architecture: three planes

### 1. Facts plane (mostly done)

`program_product.project_program` stays the single authority for Program
state shown to the owner. Add one sibling projection, `fleet_product`, that
composes: Fly machine census (both roles, via the existing REST transport),
engine health/canary facts from the graph, mission/queue counts, and the
deploy attestation. Read-only; never mutates; graph types stay within the
capped taxonomy (no new node kinds — the census is observed live, not
persisted as graph authority).

### 2. Telemetry plane (new)

**Traces (OpenTelemetry).** Instrument the mission pipeline with one span
per phase — planning, approval wait, execution, contained verification,
review, delivery — plus gate cycles (per shard, with `source=fly|local`)
and bench cells. Attributes are an allowlist: mission id, program identity,
engine, model, token counts, cost estimate, machine id, verdict. Never
prompts, diffs, file paths outside the repo, or credentials. Export OTLP;
a config key (`observability.otlp_endpoint`, off by default) selects the
collector so the code carries no vendor coupling. First collector:
self-hosted Langfuse (session/cost views out of the box); Grafana Tempo
becomes an alternative by pointing the same OTLP env at it.

**Metrics (Prometheus).** A `/metrics` endpoint on the existing serve
process (agent-token-free, loopback + tailnet only): missions by state,
backlog depth, engine health gauges, gate cycle duration + shard-source
counters, deploy freshness, bench cells by status, Fly machine count and
estimated $/hour by role. Scraped by a small Prometheus (or Grafana
Alloy) on jamburgr; dashboards live in the org Grafana next to Fly's own
machine metrics so infra and agent work share one board. Alerting starts
with three rules: parked-red deploy gate, wedged mission (active > 2h),
orphaned Fly machine (> 1h with no owner job).

### 3. Surface plane

Tranche order below. The web cockpit Program panel is first because the
projection and copy are merged and waiting; the fleet board second because
it is pure new information the owner cannot see anywhere today; compact /
iOS / TUI parity after the desktop shape settles.

## Delivery tranches

- **T1 — Program panel (web).** Render `program_product` in the cockpit:
  outcome header, children with state copy, evidence-gap list, "changed
  since last look" from the projection's digest. Owner actions limited to
  the already-safe ones: open child, open Decision. Guarded path: full
  verification + independent review. Fixture parity test drives rendering.
- **T2 — fleet_product + /metrics.** The fleet projection and the
  Prometheus endpoint with the metric set above; focused tests assert the
  endpoint's shape and that no credential-bearing string can appear.
- **T3 — OTel spans.** Pipeline + gate + bench instrumentation behind
  `observability.otlp_endpoint`; span-attribute allowlist enforced by a
  focused test; Langfuse stood up on jamburgr; one recorded trace of a
  full mission proves the wiring.
- **T4 — Grafana board + alerts.** One dashboard: Program header, fleet,
  engines, jobs; Fly org metrics mixed in; the three alert rules.
- **T5 — parity surfaces.** Compact/PWA and iOS Program view from the same
  projection (iOS additions are provenance-bound: plan a proof recapture);
  TUI panel last.
- **Out of scope:** owner-facing Program revision approval and stop-launch
  controls (the Idea's rule: destructive/authority actions need explicit
  consequence design — that is its own tranche with an invariants review);
  persisting telemetry into the graph; any new graph node/edge type.

## Security and invariants

- Telemetry never carries prompts, tokens, credentials, or private
  chain-of-thought; the attribute allowlist is tested, not aspirational.
- `/metrics` and dashboards are read-only observers; the graph remains the
  sole authority and derived edges never gain authority (existing rule).
- Fly API tokens stay in their current files; Grafana/Prometheus get a
  read-only org token, never the deploy token.
- Web changes ride the guarded lane (preflight + verification + review).

## Sizing

T1 and T2 are each one bounded mission. T3 is two (instrumentation;
collector + proof). T4 is operator work on jamburgr plus one docs commit.
T5 is three missions (compact, iOS + recapture, TUI). Nothing here blocks,
or is blocked by, the fly-native bench work.
