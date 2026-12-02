# Outcome-aware model & effort routing — proposal (Fable, 2026-07-19)

Brian's ask: "be smarter about model and reasoning effort picking."
This is the concrete design, grounded in what tonight's operations proved.
Implements the intent of brutal packets AOSV1-092/093 without the
"intelligence" overclaim the review warned against.

## What tonight taught (evidence, not theory)

- Engines fail differently: claude died on auth-context and on two
  specific large-sweep missions (lexicon 5×, manifest 3×) while handling
  others fine; codex carried wide cross-cutting work; grok sat idle
  because routing ignored directives (fixed: directive-precedence merge).
- The costly tail is per-mission-CLASS, not per-engine: UI-with-proof,
  wide sweeps, and concurrency-sensitive service work each burned multiple
  spec revisions regardless of engine.
- We now HAVE the signal: the scoreboard records per-engine
  cost-per-merged-PR, fix-run rates, success-after-fix, and (since the
  infra/mission split) failure causes that don't lie about provider
  flakiness.

## Design: a routing table the graph maintains, never a model's vibes

1. **Mission classes, assigned at planning** from observable features
   (paths touched, diff ceiling, test surface, UI proof required, docs
   sweep breadth): `service-core`, `docs-sweep`, `ui-proofed`, `adapter`,
   `graph-module`, `test-infra`, `bounded-fix`.
2. **Per (class, engine) outcome ledger**, derived from the graph nightly
   (or on demand): merged rate, median attempts-to-merge, cost per merged
   PR, infra-failure rate (excluded from quality), reviewer-block rate.
3. **Routing = argmax expected value under constraints**: prefer the
   engine with best merged-rate-per-dollar for the class; respect hard
   constraints (engine health probe, review-ineligibility, owner
   directives ALWAYS win — already enforced by the directive-precedence
   fix). Output is written into the spec as `routing_rationale` so every
   choice is auditable on the decision card.
4. **Reasoning effort per phase, not global**: planning=high (unchanged),
   execution effort by class (bounded-fix/docs-sweep=medium; service-core/
   adapter=high), review effort escalates only on second-attempt reviews
   (first review medium — tonight's verdict quality at medium was fine;
   the expensive reviews were the REPEATED ones).
5. **Cold-start defaults** for new engines (kimi): quarantine class —
   only `graph-module`/`docs-sweep`/`bounded-fix` until 5 merged missions
   exist, then the ledger takes over. Review-ineligible until verdict
   quality is observed (grok rule generalized).
6. **Honest naming**: this is a lookup table over recorded outcomes —
   call it the routing ledger, not "intelligence" (claim-lexicon rule).

## What it is NOT

- Not a learned model; no embeddings; deterministic and replayable.
- Never overrides: owner engine directives, engine-health gate,
  freeze-list constraints, or review-eligibility rules.

## Build plan (2 bounded missions)

- M1 `agentos/routing_ledger.py`: derive the (class, engine) ledger from
  the graph + classify missions at planning; surface in scoreboard +
  spec `routing_rationale`. (~500 lines, named files.)
- M2 planner integration: Oracle consumes the ledger as ADVISORY input
  with the precedence rules above; per-phase effort map in config, not
  code. (~300 lines.)
- M3 shadow reviewer — **BUILT**. `opencode/gemini-3.5-flash` reviews the
  same committed diff as the binding gate on every non-`high`-risk mission
  and its verdict is appended as an inert `shadow: true` Review artifact.
  It has no binding power, no fallback position, and no entry into reviewer
  ordering; a single binding-review selector in `agentos/bundles.py` keeps
  it out of delivery, retry, notifications, scoreboard statistics, failure
  classification, and the routing ledger. Precision against binding
  outcomes is scored in the scoreboard's `shadow_review` block (see
  `docs/COST_MODEL.md`), and at 10 distinct shadow missions a single
  promotion Decision is raised. Acting on that Decision — granting binding
  power — remains unbuilt by design.

Cost model: subscriptions only (no API keys), so "cost" = observed token
share of each subscription window; the burn table already tracks it.
