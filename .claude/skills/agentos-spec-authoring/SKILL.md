---
name: agentos-spec-authoring
description: Write mission idea texts that survive the Oracle, the preflight gate, the drift checkpoints, and cross-provider review on the first pass. Use whenever composing a submit_idea / queue_idea text or reviewing a drafted spec before approval. Every rule here was paid for by a real mission failure.
---

# Agent OS — authoring mission ideas and vetting specs

**MODE POSTURE (fast selected in production since 2026-07-30).**
Agent OS supports both `workflow.mode=fast` and `workflow.mode=guarded`.
In fast mode, author the spec and skip the Oracle: a complete spec goes straight to
SPEC_READY through `submit_spec` (MCP) or `POST /api/agent/v1/specs`,
with no planning turn spent — use `python3 tools/fastlane.py ship
spec.json` so the digest/base come from the server, never from typing.
The body needs: goal, outcome, why, included_scope, excluded_scope,
success_criteria, writable_paths, verification_commands, limits
(timeout_seconds/max_files/max_diff_lines). Do NOT send `repository` —
it is observed. Execution selection defaults to `auto` in BOTH
`workflow.mode=fast` and `workflow.mode=guarded`. In a fast-mode direct spec,
omit `executor` to leave selection to the router; an explicit selection must
include both `executor` and a non-empty `executor_reason`, which fastlane
retains in the submitted spec. In guarded mode, record the reason for any
explicit executor in the idea or reply that directs the Oracle; never submit a
bare engine choice without its rationale. Two body gotchas that keep biting:
`verification_commands`
are argv LISTS (`["python3", "-m", "unittest", "tests.test_example"]`),
never shell strings; for agent-os-v1 use hermetic targeted contained verification
lanes (not the full discovery suite); and `submit_spec` observes the CANONICAL managed
checkout (`/Users/owner/Agent OS Repositories/btmerr/agent-os-v1`), not
whatever clone you authored in — fast-forward it before shipping or you
author a stale-base mission. Everything below about sizing envelopes,
naming exact files, and writing verification that actually exercises
behavior still applies. Review is PATH-SCOPED (owner option b,
2026-07-30): specs whose writable_paths touch `workflow.guarded_paths`
(defaults: the web/route surface, the enforcement core
service/transitions/workflow/invariants/graph, agentos/runner + deploy.py
+ server.py, and every ARCH-1 `FLOOR_MODULES` entry — policy.py,
verification_preflight.py, overseer.py, repositories.py, principals.py,
routing.py, routing_policy.json, tools/test_gate.py) get full
preflight+verification+review even in fast mode; everything else ships
unreviewed, so a vague docs/tools spec still has no reviewer to catch it.
The lane is PINNED at approval — the approve Answer records
`workflow_mode`, so a mid-flight policy edit never re-lanes a running
mission. Server-side approval preflight runs for BOTH lanes
(`preflight_verification` at approve); `tools/fastlane.py` mirrors those
findings rather than re-implementing them.
Adding a `tests/test_*.py` module means APPENDING it to an existing
`canonical_lanes` lane in `tests/gate_manifest.json` in the same change —
the sole lane registry since #683 (`tools/test_gate.py` holds no literal
lanes). A new top-level lane entry breaks the shard-count partition and
total-reds every candidate; a duplicate entry fails the gate too.

In guarded mode, use `submit_idea` or `queue_idea`; the Oracle produces the
digest-bound proposal, and preflight, verification, and independent review
apply before delivery. The sizing, scope, and verification rules below apply
in both modes.

The idea text steers the Oracle; the Oracle's spec becomes digest-bound law.
Errors here cost a full plan-execute-fail cycle, so front-load precision.

## Sizing rules (each learned from a real failure)

- **Diff ceilings count REMOVED lines.** Replacing a 140-line file can never
  fit under `max_diff_lines: 120` — the drift gate killed a README rewrite
  twice before this was obvious. Ceiling ≥ current size of every file being
  replaced + new content + slack.
- **Timeouts are wall-clock for real agent runs**: 1800–3600 for code,
  900 floor for trivial docs. A tight timeout kills legitimate runs; it
  never speeds them up.
- **max_files counts everything the run touches**, including files the
  harness sweeps in (verification side-effects have been committed by
  host-commit-all before).
- **Size ceilings are digest-bound estimates with a fixed 2× stop.** At or
  below the estimate is normal; any overage below 200% is recorded as advisory
  evidence under the existing review policy, without a size-amendment Decision.
  At 200% or more it is a hard stop. Files and changed lines use identical
  integer rules (`agentos/overseer.py:assess_envelope`). Writable paths never
  soften. Timeouts remain an independent supervisor wall-clock stop, so allow
  enough time for legitimate runs.

## Scope rules

- **Writable paths must cover every success criterion.** A criterion that
  needs `agentos/web/` with writable only `docs/` auto-cancels mid-run on
  drift. Cross-check criteria against paths before approving.
- **File-level writable paths beat directory prefixes** — for a bounded,
  reviewable blast radius. (Since AR-2, same-repo concurrency comes from the
  per-repo cap, not path disjointness — but enforcement-layer prefixes
  (agentos/service.py, transitions.py, workflow.py, invariants.py, graph.py)
  and empty writable_paths still serialize against everything, so scope
  them only when the mission is genuinely about them.)
- **`writable_paths` entries are exact files or bare directory prefixes,
  never globs**: `agentos/web/*` can never match anything and preflight
  refuses it; write `agentos/web/app.js` or `agentos/web` (or `agentos/web/`)
  instead.
- **Least-privilege network**: docs missions get `network: false`. The
  evidence-pack card surfaces this — a needless `network on` reads as a
  spec defect at approval time.
- **Foreign repos**: state the safety constraint in the idea text (what may
  NEVER be touched) and expect repo-level agent docs (AGENTS.md) to
  conflict — the executor prompt's AUTHORITY clause overrides them, but
  grok once refused a mission over it.
- **Agent-instruction files are supply chain.** The 2026 incident class is
  config-the-agent-reads, not code: poisoned repo `.claude/settings.json`
  hooks (RCE, patched in Claude Code ≥2.0.65), CLAUDE.md/AGENTS.md
  injection, malicious skill/MCP packages (ClawHavoc). A spec whose
  writable_paths include `.claude/`, `AGENTS.md`, `CLAUDE.md`, or hook/MCP
  config is enforcement-adjacent: author it as high-risk. These prefixes
  ARE mechanically guarded now — `workflow.guarded_paths` defaults include
  `.claude/*`, `AGENTS.md`, and `CLAUDE.md` (`AGENT_INSTRUCTION_PATHS` in
  `agentos/policy.py`), so matching missions take the full guarded lane
  automatically.
- **Never set `best_of_n: true`.** The native runtime does not launch
  candidate cohorts: such a Build stays queued with `queued: native
  candidate cohort requires migration` and never runs. Every Mission runs
  one candidate, whatever its effort.
- **Don't pad a spec to force a diff.** A mission that finds the work
  already done ends `ALREADY_SATISFIED`: the executor emits the
  documented sentinel (`AGENTOS-NO-CHANGES: <reason>`) with an empty
  worktree diff, and the origin Idea auto-retires. An empty diff WITHOUT
  the sentinel is `FAILED`/`no_changes`. Make-work criteria whose only
  purpose is guaranteeing a nonempty diff are a spec defect.

## Verification rules

- **Universal tools only** (grep/sh/python3/make-with-known-targets): `rg`
  and friends may be shell shims that don't exist for the runner.
- **Never bare negation**: `! cmd` passes vacuously when cmd is missing.
  The preflight gate rejects these mechanically now, but don't author them.
- **Contained verification uses hermetic targeted lanes covering touched modules** on agent-os-v1:
  name `["python3", "-m", "unittest", "tests.test_<module>"]` argv entries for
  each touched module rather than the full discovery suite. Contained
  guarded-mission verification names hermetic targeted lanes covering touched
  modules. Include `tests.test_structure_ratchet_lane` when structure-ratchet
  baselines are carried and `tests.test_gate_lane_characterization` for
  server-composition surfaces. Deployment runs focused release checks plus
  mandatory product smoke. Full-suite runs are explicit, not part of routine
  deployment or contained mission verification. Evidence 01KZEY7HAD —
  gate-only failure classes avoided inside containment: supervisor timing,
  nested mechanical redelivery, APNs, and immutable-candidate refusal. On
  another repository prefer targeted pytest / `make verify-fast`-scoped checks; never
  bare `make test` (pulls docker-dependent integration tests).
- **Stateful verification commands leave side effects** in the worktree
  that host-commit sweeps into the delivery (the probe's `.heal` marker
  shipped in a PR once). Keep verification read-only unless the side
  effect is intended.
- **Browser proofs are deliverables, never verification commands.** Include
  Playwright/Puppeteer/browser proof scripts in writable paths and success
  criteria, then direct the supervising operator or an authorized external
  harness to execute them after delivery. Never put Chrome/Chromium, Safari,
  Playwright, Puppeteer, or a wrapper that launches them in
  `verification_commands`; preflight blocks these browser/GUI forms.
- **Never name containment-hazard test modules** (the tests/test_service_loop
  class — anything importing `agentos.runner.process` — plus the nested-gate
  redelivery class: anything calling `WorktreeManager.mechanical_redelivery`
  or `MissionService._reconcile_conflicting`, which spawn the canonical
  verification subprocess one Seatbelt level too deep): preflight and
  fastlane ship refuse them mechanically (`_containment_hazards`). They run
  at the deploy gate and in the 6-hourly `AGENTOS_PARITY_PROOF` cron instead.
- **Drift-gate pins are the recurring fast-lane failure class.** If the spec
  edits a surface a literal drift gate pins (`DRIFT_GATES` in
  `agentos/verification_preflight.py` — generated iOS tokens, posture docs,
  and friends), the same change must update the pinned suite, and that suite
  belongs in writable_paths. Preflight only WARNS here (advisory); the
  deploy gate goes red after merge, which costs a parked deploy instead of a
  pre-approval fix.
- **Structure-ratchet reductions pass under the existing ceilings.** A
  reduction does not require rerecording or adding the baseline file to scope.
  When a change intentionally updates `tools/slopcheck_baselines.json`, keep
  it in writable scope and use the existing generator. `AGENTS.md` permits up
  to 50 added LOC per change when both complexity measures remain within their
  ceilings. Growth outside that exception still needs the existing matching
  authorization or a smaller implementation; clone and complexity ceilings
  remain strict. `tools/slopcheck.py` and its tests define the current rules.
- **apps/ios sources are provenance-pinned** by the simulator-proof
  `source_digest`: a spec touching a pinned file is a BLOCKING preflight
  finding. For the pinned sources themselves only RECAPTURING the proof
  helps (`tools/verify_ios_proof.py`); `--advance-source-digest` is the
  remedy only when the pinned set itself legitimately changed.
- **Line numbers drift**: cite them as hints ("~line 69, re-locate"), never
  as facts the executor may rely on.
- **Database changes start from evidence.** A Build that adds an index or
  rewrites a query cannot reach the core's database from containment.
  Collect the statement's `pg_stat_statements` line and its plan first,
  through the read-only login in docs/OPERATIONS.md "Query evidence", and
  put them in the idea text. Record the plan again once the change is live.

## Working with the Oracle

- The Oracle inspects the repo before drafting — trust its corrections
  (it has replaced bad negated greps and flagged wrong repo_roots).
- Planning runs through the persistent, restart-reconciled `planning_jobs`
  queue (async since #18): an interrupted turn is recorded
  `planning.interrupted_restart` and its claimed idea re-queues — never
  lost, never replayed. A restart still kills the in-flight turn itself, so
  prefer letting active turns finish before a deliberate restart.
- grok's oracle usually returns an interim "inspecting…" turn first; a
  short reply ("produce the spec now per the original idea") completes it.
- A reply that revises a spec automatically retires the old mission and
  withdraws its decision card (SPEC_READY / FAILED / RECOVERY_REQUIRED
  states supersede cleanly) — revising is cheap; approving a flawed spec
  is not.

## Pre-approval checklist (30 seconds, every mission)

1. canonical managed checkout fast-forwarded, then digest + base_commit ==
   current origin/main?
2. writable paths cover all criteria? off the protected enforcement prefixes
   unless the mission is about them? agent-instruction files treated as
   high-risk?
3. limits sized from the actual files touched?
4. verification: hermetic targeted contained verification lanes covering touched
   modules as argv lists (include `tests.test_structure_ratchet_lane` when
   structure-ratchet baselines are carried, `tests.test_gate_lane_characterization`
   for server-composition surfaces). Deployment runs focused release checks
   plus mandatory product smoke; full-suite runs are explicit.
   No vacuous checks, preflight `[]`?
5. pins: does the spec edit a `DRIFT_GATES` surface (suite update in scope?)
   or a `source_digest`-pinned apps/ios file (recapture planned?)
6. evidence-pack card sane (risk tier, network, bounds)?

## Tooling

Drive everything with `python3 tools/mcpcall.py TOOL '<json>'` — never
re-inline the MCP framing. Common calls: submit_idea, plan_queued_idea,
show_mission, approve_mission, start_run, reply, retry_run, retry_pipeline.

## Proportional changed-control proof

Browser screenshots CANNOT be captured inside the verification sandbox
(browser binaries are preflight-banned). Classify user-facing work before
authoring its proof:

- Shared semantic, payload, state-vocabulary, action, consequence, or control
  changes invoke `ui-surface-parity` and keep affected consumers aligned.
- Surface-specific interaction changes prove the affected workflows on the
  changed surfaces.
- Copy-only or non-interactive styling changes that do not alter semantics,
  controls, interaction, layout behavior, or accessibility behavior receive
  focused rendered or content proof without a control matrix.

For applicable interaction proof, inventory every added or materially changed
control. Evidence for each affected workflow must identify the control,
input/action, observed effect, resulting state, and applicable error or
recovery behavior. Include representative breakpoints and relevant keyboard,
pointer, touch, screen-reader, and reduced-motion paths in proportion to the
affected control, workflow, surface, and product risk. List every unexercised
control, workflow, breakpoint, input method, assistive-technology path, or
reduced-motion check as an explicit omission or blocked check; never imply it
passed. Screenshots may support this record but cannot prove interaction by
themselves.

When runtime browser proof is required, make the deliverable a fixture-driven
proof runner that serves production assets with deterministic fixture states
and emits machine-readable observation JSON. State that the operator runs it
outside the sandbox and that any screenshots land in the proof directory as
the designed handoff, not as a pending gap. Never list in-sandbox screenshots
as a success criterion. Require deployed or physical-device evidence only
when a changed native/mobile surface, device-specific defect, release boundary,
or stronger repository policy makes it relevant; label simulator and
screenshot evidence honestly.

## Empirical convergence envelope (2026-07-21, n=149 terminal missions)

Median MERGED spec: 4 writable files, ~800-line ceiling, 8 criteria.
Median churned spec (failed/recovery/superseded-replan): 7-8 files,
~1500-line ceiling, 10 criteria. Twice the breadth, and it doesn't ship.

Rules derived: (1) ONE deliverable class per mission — module OR surface OR
doc, never a bundle; split before submitting, not after two failures.
(2) Target <=6 writable files and <=1200 diff ceiling; anything bigger needs
an explicit reason recorded in the idea text. (3) Constraint detail is free
and helps (precise corrective replans converge); scope breadth is what
kills. (4) When gating a spec, breadth above these lines is itself grounds
for a corrective reply before approval.

External corroboration (Aug 2026 research sweep): SWE-EVO-class
long-horizon benchmarks show frontier agents collapsing to ~25% resolve on
release-scale multi-file evolution vs ~73% on single scoped issues. The
envelope is not house style; it tracks where the models stop working.

## Move-only missions (deliverable_class: move-only)

A mission is **move-only** when its entire job is relocating INTACT
definitions — whole functions, classes, or modules moved verbatim to a new
home — with zero adaptation: no logic edit, no signature change, no behavior
tweak riding along in the same diff. If a single line of the moved code needs
to change to fit its new home, the mission is not move-only; author it as a
normal-envelope adaptation mission instead. This class exists because ordinary
diff-based judgment (size ceilings, novelty review) is the wrong tool for a
relocation: a 2000-line mechanical move is zero risk, and a mission class that
measures it by diff size punishes the safest possible change.

Declare the class in the spec body with `deliverable_class: "move-only"` and a
`move_map` in exactly the shape `agentos/move_proof.py` consumes — no other
shape is accepted:

    {
        "moves": [
            {"old_module": "pkg.old", "new_module": "pkg.new", "symbols": ["Foo"]}
        ],
        "allowed_path_rewrites": [["pkg.old", "pkg.new"]],
        "max_novel_lines": 40
    }

`moves` declares every relocated symbol by dotted old/new module and name.
`allowed_path_rewrites` is the exhaustive list of dotted-path string rewrites
the move is permitted to make (mock.patch targets and import statements) —
anything else changing between old and new is a violation, not an adaptation.
`max_novel_lines` is optional and bounds the import/`__all__` scaffolding a
new module is allowed to add (default in `agentos/move_proof.py`).

**The envelope inverts for this class.** A normal mission is bounded by
writable files and diff lines and judged by novelty. A move-only mission is
the opposite: file count is unbounded (a relocation can span as many files as
the symbols demand), and what's capped is novelty — `count_novel_lines`
(`agentos/verification_preflight.py`) sums only the import/`__all__` lines a
new module adds, so the checkpoint measures how much new material entered the
tree, not how much text moved. Size the spec accordingly: do not shrink a
move's writable_paths to chase the normal-mission file ceiling, and do not
treat a large moved-line count as a sizing red flag — it is what a correct
move-only diff looks like.

**Prep-then-move is a two-mission rhythm, not one mission doing both.** Any
adaptation the moved code needs — carving out a seam, renaming a call site,
threading a new parameter — happens first, in place, in an ordinary
NORMAL-envelope adaptation mission that never leaves the old module. Only
once the code sitting in its old home is byte-identical to what the new home
should contain does the move-only mission run, relocating it verbatim. Do not
fold adaptation into the same spec as the move: a spec that both adapts and
moves in one diff cannot declare `deliverable_class: move-only`, because the
checker's own definition of the class is that nothing but the declared move
happened.

**A green checker is not a green suite.** `agentos.move_proof.verify_move`
(the checker) answers one narrow, syntactic question — does the candidate
tree contain exactly the declared move and nothing else — by diffing ASTs
with locations stripped, diffing file sets, and capping novel lines. It says
nothing about whether the moved code still behaves correctly; that is the
existing test suite's job, run separately against the candidate tree. Author
verification_commands for a move-only spec the same way as any other: use
hermetic targeted contained verification lanes covering touched modules
(include `tests.test_structure_ratchet_lane` when structure-ratchet baselines are
carried, `tests.test_gate_lane_characterization` for server-composition
surfaces). Deployment runs focused release checks plus mandatory product
smoke; full-suite runs are explicit. Evidence 01KZEY7HAD — gate-only failures
avoided: supervisor timing, nested mechanical
redelivery, APNs, immutable-candidate refusal. The checker certifies honesty (no smuggled
logic rode along); the suite still owns behavior.

## Obligations added 2026-08-29 (each cost a real failure cycle this week)

- **New production module = map registration in the same change.** Any new
  `agentos/**/*.py` must be appended to `agentos/architecture_modules.json`
  with REAL declared fields (owner, purpose, dependency direction, entry
  points, schemas, platform constraints, generated files, focused tests) —
  the unknown-fields counter is monotone, so all-unknown entries are
  refused. `tests/test_architecture_contract.py` derives the module count
  from production inventory; there is no fixed count pin to bump. Keep the
  map change in writable scope. Update tests when their actual behavioral or
  declaration contract changes, not solely to maintain another module total.
- **Near-clone ceilings are monotone.** A spec whose implementation repeats
  blocks (adapters, fixtures, fallback chains) will be refused at
  composition; extract shared helpers instead. Include
  `python3 tools/slopcheck.py ratchet-baselines` (read-only) in
  verification when touching hotspots to see the refusal before the gate
  does.
- **Mission-key `payload.get` census.** Constant-key `.get` calls on
  Mission fields (`goal`, `repository`, `writable_paths`, `limits`,
  `verification_commands`, `criteria_coverage`, `success_criteria`)
  anywhere in `agentos/` count against a shrinking ceiling
  (`tests/test_mission_contract.py`). Read Mission payloads through
  `agentos/mission_contract.py`; non-Mission dict reads that collide with
  those key names should use a variable-key helper (see
  `agentos/decomposition_preview.py:_field`).
- **Rewriting a seam pulls its consumers into scope.** If the spec changes
  a helper other test modules exercise (`_DRIFT_RECOMPUTE_SCRIPT`,
  admission fallbacks, offering loaders...), the sibling test modules whose
  fixtures encode the old contract belong in `writable_paths` and
  `verification_commands`. Fixture SHAPES may adapt; behavioral assertions
  are contracts and must keep passing.
- **Native product sources and the proof set split.** A spec touching
  `apps/ios` visual surfaces excludes `docs/design/ios-proof/**`: the
  executor lands sources and tests only (containment has no CoreSimulator),
  and the operator recaptures on the live simulator per
  `docs/design/ios-proof/current/README.md` immediately after merge.
  Copied or restored pixels are never acceptable provenance.

## 2026-09-01 operational addenda

- **Spawning-module containment exclusions, precisely.** The containment-
  hazard inventory is centralized in `hazardous_test_modules()`
  (`agentos/verification_preflight.py`), unioning `SUPERVISOR_MODULE`
  (`agentos.runner.process`), `NESTED_GATE_ATTRS` (`mechanical_redelivery`,
  `_reconcile_conflicting`), `CANDIDATE_MUTATING_MODULES`, and
  `NON_HERMETIC_MODULES`. `_check_containment_hazards()` refuses a named
  verification command against this same inventory with
  `code="supervisor_spawning_module"` (or the matching sibling code) —
  the enforcement behind the "Never name containment-hazard test modules"
  rule above. `agentos/spec_gate.py` and `agentos/brain_recovery.py` import
  the identical lists, so there is one inventory, not three, to keep in
  sync.

## 2026-09-28 addenda (each cost a full mission cycle, 2026-09-25/26, #1150)

- **No dependency install steps in verification.** Agent OS installs locked
  dependencies offline before verification (`agentos/runner/executor.py`
  `prepare`). Do not add `pnpm`/`npm`/`yarn install` or `ci`, `uv sync`, or
  `pip install` to a verification command. A foreign-repository spec that ran
  `pnpm install --frozen-lockfile --store-dir ...` before `pnpm test` failed
  with `ERROR fetch failed`. Preflight now reports
  `redundant_dependency_install`: blocking when the step sets its own store
  or cache, a warning otherwise.
- **Out-of-sandbox proofs belong in scope.** When the change alters what a
  deploy-context proof asserts (for example
  `tools/postgres_usage_query_proof.py`), list it in `writable_paths`
  (preflight warning since #1133).
- **No `getattr(x, name, default)` fallbacks.** The structure ratchet counts
  them (`required_dependency_getattr_fallbacks`) and fails the candidate.
- **No unbounded query limits.** `agentos/limit_inventory.py` caps each page
  API (`nodes_of_type` at 1000). `limit=2147483647` fails, in code and in
  verification commands.
