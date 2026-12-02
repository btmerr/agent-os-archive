# Policy registry + Settings control panel (owner-ordered 2026-07-22)

Status: **retired delivered plan**

Current policy authority lives in `agentos/policy.py` and
`docs/OPERATIONS.md`. The implementation instructions below are historical.

## Context

The owner audited every gate/limit/timeout in Agent OS and found roughly a
third earning their keep and the rest killing otherwise-working missions
(fix budgets, a hard-coded 60s gate wall clock, exact-match config gates,
checkpoint interrupts, card re-raising, etc. — full inventory in the
conversation of 2026-07-22). Order: keep the mechanisms but make every one
a configurable with a toggle, expose them in a control-panel settings page,
remove hard-coded limits, and use Claude's judgment for defaults (what
ships ON vs OFF). Implemented by another agent; this plan is the contract.

## Architecture (the real solution, not a shortcut)

One **typed policy registry** is the single source of truth; every
enforcement point reads it; the settings page is a pure view of it.

1. **`agentos/policy.py` (new)** — declares every configurable:
   `Policy(key, type, default, bounds, category, description, risk_note,
   requires_restart: bool, safety_floor: bool)`. Typed getters
   (`policy.get_int("fix.max_auto_runs")`) with bounds clamping.
2. **Storage** — defaults live in code; overrides in
   `~/.local/state/agent-os-v1/policy.json` (hot-reloaded by mtime so most
   changes apply without restart). EVERY change also records a graph Event
   (`policy.changed`: key, old, new, actor) — append-only audit, visible in
   history. Reuse the state-root conventions from `agentos/push.py`
   registration storage.
3. **API** — `GET /api/v1/policy` (registry + values + provenance),
   `POST /api/v1/policy/<key>` (CSRF double-submit like other web POSTs in
   `agentos/server.py`); mirrored under `/api/agent/v1/policy` (bearer
   token) so the shepherd/brain can read and — for non-safety keys — write,
   always Event-recorded. Docs tables in `docs/AGENT_API.md` (the
   docs-consistency gate requires this).
4. **Settings page** — `/settings`, linked from the System zone (SY rail).
   Grouped by category; each row: control (toggle / number+unit / select),
   description, default badge, "modified" indicator, risk note,
   requires-restart badge, last-changed (who/when, from the Event).
   House style per `docs/design/DESIGN_SYSTEM.md`; no new design language
   (owner-ordered exemption from the UI freeze). Interaction proof required:
   operate every control (the dead-rail lesson — proof = operating, not
   screenshots).
5. **Safety floor (NOT in the panel)** — kernel sandbox/write containment,
   digest-bound approval integrity, append-only graph, CSRF/auth, agent
   token. These are the product's identity, not preferences; registry
   entries exist but `safety_floor: true` renders them read-only with an
   explanation.

## The configurables (key → default my judgment sets)

**Budgets & retries**
- `fix.max_auto_runs` — int, **2** (ON; service.py:467 `max_fix_runs`)
- `fix.severity_continuation` — bool, **ON** (existing machinery)
- `fix.continuation_auto_for_light_blockers` — bool, **ON** (light
  blockers auto-continue instead of opening a card)
- `checkpoint.mid_run_reviews` — bool, **OFF** (overseer.py:105 thresholds;
  never changed an outcome — advisory noise; audit Event still recorded
  when OFF)

**Verification & gate**
- `gate.wall_clock_seconds` — float, base **60** (tools/test_gate.py:17
  DEFAULT_TIMEOUT)
- `gate.load_scaling` — bool, **ON** (scale timeout by loadavg/cores, or
  serialize shards when loaded; record when scaling engaged)
- `verify.scope` — enum full|relevant, **full** (configurable escape hatch;
  relevant-mode maps changed files → test modules; ships OFF-by-default
  until trusted)
- `verify.base_failure_diffing` — bool, **ON** (pre-existing base failures
  classify as infra)

**Admission & concurrency**
- `admission.mode` — enum optimistic|pessimistic, **optimistic**
- `admission.max_concurrent_per_repo` — int, **3**
- `driver.poll_seconds` — float, **5.0** (server.py:139)
- `brain.driver_interval_seconds` — float, **45** (server.py:192)
- engine slots stay env-based (requires_restart: true) but render in the
  panel read-only with their env source named

**Scope enforcement**
- `envelope.hard_multiplier` — float, **2.0** (hard-kill only above
  2× approved ceiling; 1–2× uses the existing amendment path — today's
  bands in overseer/mission envelope code)
- `scope.tool_pollution_ignore` — glob list, default
  `uv.lock, .DS_Store, *.lock` (writable-path violations ignore these
  instead of killing the run — the flake-mission/uv.lock lesson)
- `scope.writable_path_enforcement` — bool, **ON**, safety-adjacent (risk
  note: turning off removes scope containment)

**Review**
- `review.cross_vendor_required` — bool, **ON**
- `review.proof_formalities_are_light` — bool, **ON** (proof/convention
  blockers classify as light → continuation, never terminal park)
- `review.shadow_enabled` — bool, **ON**
- `review.effort_tier` — enum, current behavior

**Delivery & GitHub**
- `github.quota_deferrals` — bool, **ON**
- `github.automerge` — bool, **ON** (grant-scoped as today)
- `cards.reraise_blocked` — bool, **OFF** (observer never re-raises a
  blocked card for the same PR; auto-withdraw on PR close/mission close-out
  — kills the inbox spam class)
- `delivery.supersession_closes_pr` — bool, **ON** (when that fix lands)
- `notify.digest_max_count` — int, **5** (attention.py:29)
- `notify.digest_max_age_seconds` — int, **600** (attention.py:30)

**Surfaces**
- `jobs.history_retention_days` — int, **7** (planning panel splits
  active vs history; history pruned/collapsed)
- `missions.page_default/max` — ints, **50/100** (service.py:420-421)
- `graph.window_default/max` — ints, **1500/4000** (service.py:411-412)

**Brain**
- `brain.ask_first_all` — bool, **ON** for now (graduated autonomy is a
  separate, already-planned track; panel exposes it honestly)

**Protected paths**
- `protected_paths.enforced` — bool, **ON**, with risk note that direct
  enforcement-file edits skip cross-review (the owner may toggle; changes
  are Event-recorded either way)

## Implementation phases (each one envelope-sized mission, ≤6 files, codex/grok/kimi per austerity)

- **M1 — registry + storage + provenance**: agentos/policy.py, state-file
  store, hot reload, graph Event on change, tests/test_policy.py.
- **M2 — thread the reads**: replace the constants at their sites
  (service.py:467 fix budget; admission constants; attention.py:29-33;
  server.py driver intervals; overseer checkpoint gate honors
  `checkpoint.mid_run_reviews`; envelope hard-multiplier;
  writable-path ignore-globs; page/window limits). tools/test_gate.py reads
  `gate.*` via env fallback (it runs standalone in CI where no state root
  exists — env wins there). Defaults flip per judgment above in this
  mission, each flip in its own commit line for revertability.
- **M3 — API + docs**: policy routes web+agent, AGENT_API.md tables,
  claims-lint-clean descriptions.
- **M4 — settings page**: /settings in agentos/web (house tokens),
  grouped rendering, provenance display; interaction-proof artifact
  covering every control; iOS deep-link opens the web settings for now
  (native settings deferred — UI freeze).
- **M5 — defaults audit note**: docs/OPERATIONS.md gains a policy section:
  every key, default, and the judgment rationale (this plan's table),
  so future sessions/agents don't relitigate.

Sequencing: M1 → M2 (service lease) → M3 → M4; M5 anytime after M2.
M2 serializes with any in-flight service.py mission; the rest are disjoint.

## Verification

- tests/test_policy.py: registry completeness (every key documented,
  bounded, typed), hot-reload, Event provenance, safety-floor immutability
  via API.
- A grep-based test asserting NO enforcement module contains the old bare
  constants (regression guard against re-hardcoding).
- End-to-end: change `notify.digest_max_count` via the settings page,
  observe the Event in history and the new value affecting a digest without
  restart; toggle `checkpoint.mid_run_reviews` off, verify no checkpoint
  decision opens on the next long run.
- Settings-page interaction proof: every control operated with observed
  effect (the machine gate for UI missions applies).

## Non-goals

No removal of any mechanism (owner: maintain the features), no new
enforcement, no native-iOS settings UI yet, no graduated-autonomy changes
(separate track). Safety floor stays non-toggleable.
