---
title: Cycle 2: one press from a casual idea to a merged tool
source: ~/.claude/plans/give-me-a-concise-validated-duckling.md (Claude Code plan-mode file, imported 2026-09-11)
fetched: 2026-09-03
topics: session plan, claude code, agent os
kind: historical
corpus_status: historical
status: session plan record; outcome and current status live in the graph, not here
---

# Cycle 2: one press from a casual idea to a merged tool

## Context

Cycle 1 (2026-09-03) passed: after one owner authorize, the Operator Brain
planned, approved, and shepherded a mission on btmerr/claude-recall to
MERGED with zero further touches (corpus/notes/2026-09-03-zero-touch-brain-run.md).
But the path needed an expert: a precise 560-word idea written by Claude,
queued by API, a goal naming a ULID, a typed /delegate-approvals. Regular
people will type one vague sentence in the app and expect a build.

Cycle 2 target: a regular person types a casual idea in the web Work tab
and presses Build. Nothing else. The idea is planned (the Oracle looks at
the repo before asking anything), approved under a per-repository standing
grant, built, verified, reviewed in the guarded lane, and merged. No ULIDs,
no commands, no API, no Claude session in the loop.

## Decisions from Brian (2026-09-03)

- Bar: ONE press per idea, in the web Work tab, ideas typed by Brian in
  his own words (I never see them first). Claude touches nothing.
- Authority: a per-repository standing grant is acceptable for
  claude-recall and future toy repos, never agent-os-v1. Guarded lane
  stays: sandboxed verification and binding review gate every merge.
- Setup: a one-time per-repo Autopilot press on the Brain page plus one
  Delegate answer is acceptable (like linking a repo).
- Oracle ability first: senses, look before you ask. Verification
  dry-run is deferred to cycle 3.
- Budget: one day, one live test, up to three attempts; harness fixes
  land between attempts.

## Load-bearing facts (verified, file:line in the exploration reports)

- All ULID scoping funnels through `_named_goal_target_ids` and the pivot
  `_goal_target_nodes` (agentos/brain.py:1356-1380). A goal with no ULIDs
  cannot ADOPT an owner-queued idea; `create_decision` refuses an empty
  scope. Owner-queued IS mechanical: `queue_idea` stores
  provenance.creator; `idea_claims.actionable_queued_ideas` returns it.
- Re-queued Idea heads carry a mutated creator ("operator-brain
  (re-queued: …)") that is NOT internal: the owner predicate must read the
  family ROOT's creator.
- The browser routes trust `body["actor"]` (backlog server.py:1870-1876,
  work create :1626-1634, decision answer :1989-2001). Must be hardened
  before "owner-queued" carries authority.
- Backlog/work routes never `_wake_brain`; the goal's progress digest does
  not change when an out-of-scope idea arrives.
- Brain-planned ideas get no planning snapshot (jobs/agent routes never set
  managed_planning_source); the Oracle falls back to the live checkout.
- The guarded lane is only policy (`workflow.mode`); on claude-recall
  nothing else keeps it. The repo grant must refuse a non-guarded approval.
- Consumer app path today: New Work → Create (queue) → Handle it → Start
  planning → Approve and start Build → merge on GitHub: 7 presses + one
  off-app merge. /delegate-approvals is unreachable from any UI.
- Web Work-home "Needs you" card never renders (work.js:135 gates on
  contract_version 1; server emits 2).
- brain.py, server.py, app.js, attention.py are at exact ratchet
  ceilings; new logic goes in new or non-hotspot modules; near-clone lines
  and the mission-get census are at ceiling too.
- Codex's planning transport already reads the snapshot read-only; senses
  add uniformity, durable evidence, and a countable rule, not new
  capability for codex. Questions occur in 5.6% of plans.

## Design

### P1. Repository autopilot (new module agentos/brain_autopilot.py)
- Goal: a standing-intent Memory tagged `brain-scope:repository_owner_queued`
  with a fixed statement. Delegation Decision gains `scope_kind`
  ("exact" default | "repository_owner_queued"); contract stays 2.
- Owner predicate defined ONCE in brain_delegation: `_owner_creator`
  (not internal, not policy:*, not the Brain actor; same rule as
  `_owner_answer`), applied to the Idea family root; plus same repo root.
  `owner_queued(graph, idea, *, actor, repo_root)` exported and reused by
  the report tool and the queued_ideas sense.
- One coverage helper `_granted_ideas(payload, family)` replaces the four
  `_stored_ids(payload,"idea_ids")` intersections (approval, plan, retry
  via `_mission_covered`, audit). `_require_grant` checks scope_kind and
  the goal tag. `require_plan_queued`: repo scope skips
  idea_text_changed (owner never named a text) and BOTH scopes gain the
  canary's Idea-TEXT floor-path scan (move `_named_enforcement_paths`
  into brain_trust; canary re-imports). `require_mission_approval`: repo
  scope refuses a non-guarded mission (`lane_mandate_conflict`).
  `active_mission_approval` uses the helper. Audit replays scope_kind.
- brain.py (LOC-neutral, funded by P5's lift): `/autopilot` joins the
  delegate grammar and calls `brain_autopilot.enable`; `_delegation_targets`
  body moves out; `_goal_target_nodes` seeds named targets from
  `service._actionable_queued_ideas([repo_root])` filtered by
  `owner_queued` when repo-scoped (closed cohort = named or repo-scoped);
  `_assignment_targets` cap 60 for repo scope; `_gate_diagnosis` and
  `_assert_proposal_scoped` treat repo-scoped goals like named ones (no
  repo-wide gate-repair lane, no submit_idea); `standing_intent()` reports
  `scope.kind`.
- `brain_product.brain_status` gains `autopilot: {grant, goal_id,
  decision_id, repo_root}`.
- tools/brain_zero_touch_report.py: for repo scope, seed covered ideas
  from the goal's successful plan_queued events plus every owner-queued
  idea in the repo (so ideas never picked up are reported); print
  scope_kind; add `--expect-ideas N`.

### P2. Owner identity hardening (server.py, net-negative LOC)
- `owner_actor(request)`: bearer principal when present, else Tailscale
  identity, else "brian" on loopback. Body `actor` is always dropped.
  Applied to browser backlog, work create, decision answer, and the other
  `body.get("actor","brian")` sites.
- Collapse the agent/browser backlog and work-create route pairs into
  shared helpers (also lowers near-clone lines) that call `_wake_brain`.

### P3. Wake and refill
- `_wake_brain` after every queue_idea path (agent backlog, browser
  backlog, work create). Re-seeding in `_goal_target_nodes` makes
  `assignment_targets` and `queued_idea_depth` (both in _PROGRESS_KEYS)
  change when a new owner idea lands. `queued_ideas` sense filtered by
  repo and owner.
- jobs.py: default `managed_planning_source` for plan_queued_idea when the
  idea's root is a linked repo, so Brain-planned ideas get a snapshot.

### P4. One-button app path (web)
- brain.js: an Autopilot button (pattern of Pause/Resume/Complete,
  `data-brain-goal-action="autopilot"`, zero new app.js lines) and an
  "Autopilot on · <repo>" chip when authorized. The Decision "Autopilot
  this repository?" appears in Needs You; the owner answers once.
- work.js / work-api.js: load brain status; when autopilot is authorized
  for the selected repo, the composer button reads "Build" and the note
  copy says autopilot will plan and build it (no Handle it); when another
  repo is selected, say so. Fix the attention gate (contract_version 2).

### P5. Oracle senses (shrink first if the day runs short)
- New agentos/sense_loop.py: lift `_model_turn_with_senses`,
  `_sense_request`, `_observe_for_turn` (brain.py:2606-2698) into one
  helper with injected callables; brain.py keeps a ~10-line adapter
  (net −35 lines: this is P1's LOC budget, so it lands FIRST).
- Planner: `_turn_with_senses` wraps `_turn` for start and reply; senses
  bound only when `_bound_snapshot` produced a clean planning_root;
  budget 4; hops resume the thread like the Grok correction loop and
  each hop is a recorded turn row.
- TURN_SCHEMA gains kind "sense" + nullable strict `sense` object;
  rollout per engine behind a policy list, each engine probed with
  `probe_planning_schema` under the new schema first.
- Durable `oracle.sense` Events (metadata only, creator oracle).
- Mechanical rule: `_interview_question_batch` refuses a question batch
  with zero recorded observations when senses were bound
  (`oracle.interview_without_observation`, correctable, one correction hop).
- Planning prompt reordered stable-first (rules blocks before the
  volatile repository/digest/memory blocks).
- Cut order if short: mechanical rule → sense Events → prompt reorder →
  ship only the lift + jobs default with the Planner loop policy-off.

## The live test

Setup (Brian, web, once): serve rooted at claude-recall (already), guarded
mode (already), merge grant (already). Brain tab → Operator → press
Autopilot → Needs You → press Autopilot on the card. That card's Answer is
the measurement start.

Run: Work tab shows "Autopilot is on for btmerr/claude-recall" and the
button reads Build. Brian types three casual ideas in his own words (the
kind of thing: a bug he hit using recall, a small feature, a display
nit), presses Build for each, walks away.

Pass per idea: one press; zero Oracle questions (no reply card, no
question batch under the goal); mission MERGED in the guarded lane.
Evidence: `python3 tools/brain_zero_touch_report.py --goal <id>
--expect-ideas 3` → PASS with three MERGED missions, zero related touches,
three PR URLs; plus a fresh-clone test run of the merged tool.
Attempt loop: on a FAIL, /pause, fix the harness, land, /resume, re-type
the failed idea as a fresh idea. Four-hour box; stop at three attempts.

## One-day order

1. P5 lift + jobs default (LOC budget), ratchet re-record.
2. P1 + P2 + P3 + P4 with negative tests; two adversarial reviews (owner
   predicate and lane refusal; app path and report tool); prove; land.
3. Deploy; setup; live test inside the four-hour box.
4. P5 Planner loop, schema, rule, prompt reorder afterwards or on a
   policy-off branch; never enabled for the test engine mid-run.

## Verification

- Sealed proof (`tools/operator.py prove`) on tests.test_brain,
  test_brain_delegation, test_brain_autopilot (new, registered append-only
  in tests/gate_manifest.json), test_brain_trust, test_brain_recovery,
  test_brain_canary, test_brain_senses, test_server, test_planning_jobs,
  test_brain_zero_touch_report, test_structure_ratchet,
  test_mission_contract; `git diff --check`; ratchet at ceilings.
- Negative paths that must exist: Brain-created, policy, re-queued-head,
  other-repo, and floor-path-text ideas never covered; non-guarded
  mission never approved under repo scope; contract-1 and exact-scope
  regressions unchanged; audit refuses forgeries and post-pause effects;
  submit_idea refused under repo scope; body actor ignored on all owner
  routes; re-seeding changes the progress digest; report tool needs all
  typed ideas covered to PASS.
- Browser proof of P4 in the Browser pane: Autopilot button, the Needs
  You card, the Build label and copy, the attention card rendering.
- Live: the report tool PASS, GitHub PRs merged, merged tool tests green.

## Riskiest points

1. Authority leak through the owner predicate (re-queued heads, Oracle-
   created ideas, future actor strings). Root-creator rule + single
   `_owner_creator` + negative tests are the whole defense; review it line
   by line.
2. Guarded lane is only policy; the repo grant's lane refusal must be in
   the first commit so a fast-mode flip parks missions instead of merging
   them unreviewed.
3. Silent repo mismatch between the composer's repository and the Brain's
   root: add a cheap `operator_brain.goal_target_skipped` event and the
   Work-home chip so an attempt is not spent on nothing.
4. Schema strictness across six Oracle transports (P5): per-engine probe
   before enabling.

## Follow-ups (not this cycle)

- Verification dry-run at planning (three-valued verdict).
- iPhone: reply UI, approve-and-start, spec view, autopilot chip.
- Canary pass contract under delegation (owner ruling).
- Multi-repo Brain (per-repo runtime instance).
