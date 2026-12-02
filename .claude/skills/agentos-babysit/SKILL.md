---
name: agentos-babysit
description: Submit, inspect, and recover authorized Agent OS missions through MCP or the agent API. Not for repairing Agent OS itself.
---

# Agent OS — drive and babysit a mission

**Tooling: `python3 tools/mcpcall.py TOOL '<json-args>'`** — one-shot MCP
calls with framing/auth handled. Never re-inline the Content-Length
boilerplate.

**PLANNING IS ASYNC (since #18):** submit_idea / plan_queued_idea / reply
return `{job_id, status}` IMMEDIATELY — they do NOT block until SPEC_READY.
Watch `/api/v1/jobs` (status + association {type, id}) or the missions list
for the resulting SPEC_READY. Multiple planning jobs run CONCURRENTLY.
A failed planning job re-queues its claimed idea automatically.

Two programmatic surfaces (never scrape the human cockpit):
- **MCP**: `python3 -m agentos mcp` (stdio, Content-Length framing) with
  `AGENTOS_AGENT_TOKEN` from `~/.local/state/agent-os-v1/agent-token`.
  Tools: submit_idea, reply, list_missions, show_mission, approve_mission,
  start_run, answer_decision, cancel_mission, retry_run/pipeline/delivery,
  queue_idea, list_queued_ideas, plan_queued_idea, poll_events, doctor.
- **HTTP**: `/api/agent/v1/*`, `Authorization: Bearer <token>` (docs/AGENT_API.md).

## FAST LANE FIRST (production posture since 2026-07-30)

Agent OS supports both `workflow.mode=fast` and `workflow.mode=guarded`.
Production currently selects fast with `github.automerge` on; guarded restores
preflight, verification, independent review, and the full recovery loop.
Read the live posture before applying the mode-specific instructions below.

- **Specs cost nothing.** Author the complete spec yourself and use
  `submit_spec` (MCP tool / `POST /api/agent/v1/specs`) — SPEC_READY is
  instant, no Oracle turn. Reserve `submit_idea`/`plan_queued_idea` for
  genuinely vague work. Repository identity is re-observed server-side, so
  never hand-write `repository`; the digest still binds approval.
- **Use the driver, not hand steps**: `python3 tools/fastlane.py ship
  spec.json` does submit_spec → show → approve with the server's exact
  digest/base → start_run, and exits non-zero if any step misses. Then
  `fastlane.py watch <mission_id>`, `fastlane.py deployed`, and
  `fastlane.py gateblock`. Hand-copying digests caused a wasted approval
  round; do not do it again.
- **No mission verification or review happens.** Missions go RUNNING →
  (pass-through VERIFYING/REVIEWING) → DRAFT_READY → automerged. Do not
  wait for reviewer verdicts or fix runs; they do not occur.
- **Deployment proof remains required, alongside the existing landing
  checks.** When deployment blocks, read `fastlane.py gateblock` and the
  recorded failure. A direct repair uses focused proof and the operator
  landing path in `AGENTS.md`; a full-suite run is explicit, not the default
  repair step. Never disable the required gate.
- **UI/product missions are not done at merge.** After the deploy lands,
  prove the deployed surface in the browser (desktop + 390-wide) per
  `.claude/skills/ui-surface-parity/SKILL.md`. That browser check replaces
  the reviewer for product work.
- **One UI mission at a time.** Optimistic admission runs overlapping
  non-enforcement paths concurrently; a shared file does NOT serialize
  them, and concurrent same-engine missions overflow to remote hosts.
- **Remote execution is LIVE with interim engine scoping** (since
  2026-08-11): `hosts.json` grants jamburgr codex/grok/kimi (claude parked
  on Seatbelt-over-SSH hosts by owner ruling); the sandbox-identical
  per-(host, engine) canary is the placement gate, and an auth-shaped
  canary death parks only that pair.
- Selecting `workflow.mode=guarded` restores the full harness (hot-reload);
  use **The loop** below, including verification, review, and fix-run handling.

## Lane selection (2026-07-30)

`workflow.mode=fast` is path-scoped: missions whose writable_paths match
`workflow.guarded_paths` take the FULL guarded lane (preflight,
verification, independent review) and will show VERIFYING/REVIEWING;
other fast-lane missions go straight to delivery and never enter those
states — that is normal, not a stall. `tools/fastlane.py landpr <num>`
lands a conflicted/stacked PR: clean merges gate+push automatically,
conflicts report and stop for manual resolution.

## The loop

**The managed clone under `~/Agent OS Repositories/` is the submission base for every mission and is never a working tree.** Never edit, commit, or switch branches there; work in your own worktree. A dirty or off-branch clone refuses every submission (`repository.canonical_checkout_dirty` / `repository.canonical_checkout_off_branch`) until it is clean and on the default branch again (codex parked all missions for a day this way, 2026-09-13).


1. **Submit**: `submit_idea(text, repo_root, engine)` — or queue via
   `queue_idea` and later `plan_queued_idea` (no Oracle turn spent until
   planning). Idea text should state writable paths, limits, and exact
   verification commands you want; the Oracle drafts the spec.
   Planning is ASYNC through the persistent, restart-reconciled
   `planning_jobs` queue (see the header note; an interrupted turn records
   `planning.interrupted_restart` and its claimed idea re-queues). The
   submit call returns `{job_id, status}` immediately; poll
   `show_planning_job` for the proposal.
2. **Sanity-gate the spec before approving** (the human-error firewall):
   Fetch `show_mission` with `{"mission_id":"<id>","view":"full"}` first.
   The default MCP summary omits the spec and evidence.
   - verification commands: universal tools only — contained verification uses
     hermetic targeted lanes covering touched modules (`["python3", "-m",
     "unittest", "tests.test_<module>"]` argv lists for each touched module,
     never the full discovery suite; on another repository prefer targeted pytest /
     `make verify-fast`-scoped checks — never bare `make test`, it needs
     docker). Contained guarded-mission verification names hermetic targeted
     lanes covering touched modules. Include `tests.test_structure_ratchet_lane`
     when structure-ratchet baselines are carried and
     `tests.test_gate_lane_characterization` for server-composition surfaces.
     Deployment runs focused release checks plus mandatory product smoke.
     Full-suite runs are explicit, not part of routine deployment or
     contained mission verification. Evidence 01KZEY7HAD — gate-only failure
     classes avoided inside containment: supervisor timing, nested mechanical
     redelivery, APNs, and immutable-candidate refusal. No vacuous `! cmd`
     negations (B7 preflight also catches these mechanically at approve time)
   - writable paths cover EVERYTHING the criteria require (a criterion
     needing `agentos/web/` with writable only `docs/` will auto-cancel
     mid-run on drift) — send defects back with `reply`, which yields a
     NEW spec + digest
   - limits sane for the scope (timeout ≥ 1800 for suite runs)
   - base_commit == current origin/main
3. **Approve** with the exact digest + base_commit; actor string records the
   delegation (e.g. "claude (delegated by brian, <track>, via MCP)").
4. **Run + watch**: `start_run`, then poll `show_mission` with
   `{"mission_id":"<id>","view":"summary"}` every ~30s until
   WAITING / FAILED / DRAFT_READY / RECOVERY_REQUIRED / CANCELLED / MERGED.
   Automatic fix and continuation runs are RETIRED (no `fix.max_auto_runs`
   policy key exists): a verification failure or review block always stops,
   and only an explicit owner action (`retry_run`, `retry_pipeline`, or a
   superseding mission) starts further work. The shepherd chooses a
   disposition using the
   diagnosis tree and budget ruling below.

## Terminal-state diagnosis tree

Before checking an outcome or choosing recovery, fetch full mission details:

```bash
python3 tools/mcpcall.py show_mission '{"mission_id":"<id>","view":"full"}'
```

Use the returned spec, review, and evidence for diagnosis. A polling summary
does not contain them; their absence from a summary is not missing evidence.

Before choosing retry vs recovery vs cancel on ANY failure, spend the two
cheap lookups (both read-only, both from the live graph):

1. `agentos failures similar "<blocked reason or stderr tail>"` — ranked
   past episodes matching this failure text, each with the first operator
   command taken ("auto" = the pipeline settled it without one) and how
   the episode settled. If the top matches all failed_again on retry,
   don't retry the same way.
2. `agentos failures odds <failure-class>` (e.g. `verification_failed`,
   `provider_failed`, `overseer_blocked`) — the live recovery-rate table.
   Read the numbers from the command, not from memory or this file: the
   CLI measures the current graph epoch, the factory report's Retry
   economics section folds in epoch archives, and both move as episodes
   accumulate. The standing lesson is direction, not digits: retries
   clear well under half of episodes in every class measured so far, so
   a retry is a bet, not a default — when the odds table and the
   similar-episode history both say the class rarely retries clean,
   diagnose first instead.

- **MERGED**: successful canonical close-out. Stop polling and proceed to
  deployment or product-surface proof as applicable.
- **DRAFT_READY**: on agent-os-v1 auto-merge fires only if the repo is in
  the recorded grant's `repos` list; another repository stays a draft PR for Brian.
  Verify the diff anyway (`gh pr diff N`). For page, major-redesign, and
  design-system work, DRAFT_READY means candidate code exists; it does not
  complete the page workflow until external browser proof and reconciliation
  of the relevant repository UI Atlas IDs are recorded.
- **FAILED run.provider_failed**: engine infra died. Read the run_dir
  (`~/.local/state/agent-os-v1/runs/<id>/`: outcome, stdout tail).
  - claude CLI `terminal_reason: api_error` → transient → `retry_run`
  - grok `stopReason: Cancelled` → see grok section below
  - Infra retries do NOT count against the unattended rate.
- **FAILED run produced no changes**: run exited 0 without touching the
  tree. For grok this is the cancel signature (below). Otherwise read the
  stream: did the executor refuse (repo AGENTS.md conflict)? The executor
  prompt's AUTHORITY clause should prevent that; if it recurs, escalate.
- **ALREADY_SATISFIED**: the executor claimed the outcome already held on
  base (AGENTOS-NO-CHANGES) and the harness mechanically checked that claim
  — replaying the mission's own `verification_commands` against the
  worktree at `base_commit` — before settling. Do NOT treat the settlement
  as self-certifying: read the run's Evidence node (`show_mission` with
  `view: "full"` →
  `evidence`, and the underlying Evidence payload's `observations` +
  `already_satisfied_claim`) to confirm the replayed commands actually
  covered the outcome you approved, not just some narrow subset of it. A
  weak `verification_commands` list can pass the replay while missing the
  real goal — that is a spec-authoring gap, not a service bug.
- **FAILED already-satisfied claim rejected
  (`already_satisfied_claim_rejected`)**: the executor emitted the
  AGENTOS-NO-CHANGES sentinel but the mechanical replay of
  `verification_commands` against base_commit did not all pass, or the
  mission declared none — the claim was refused rather than trusted.
  `blocked_reason` names the rejected claim and the failing command output.
  Treat like any other verification failure: read the reason, decide
  whether the spec's verification_commands are wrong or the executor's
  claim was, and `retry_run` once you've fixed the mismatch.
- **RECOVERY_REQUIRED**: read `blocked_reason`
  (verbatim reviewer blockers / verification evidence). Repair the
  worktree yourself (path in the run's `allocation.worktree_path`), run
  the suite there, commit with a clear message, then `retry_pipeline`
  (host-commits, re-verifies, re-reviews, delivers). This counts as
  ATTENDED for the cutover tally.
- **retry_delivery**: only when delivery itself failed for an
  already-reviewed exact head.

## Engine facts (hard-won)

- **grok**: pinned via `AGENTOS_GROK_BIN` (0.2.103 auto-update cancels ALL
  headless mutations; 0.2.93 works). Headless grok session-cancels on any
  write to the repo's `.git` dir (outside --cwd in linked worktrees), so
  the adapter's prompt_note forbids `git commit` — host-commit covers it.
  If a grok run cancels with no changes anyway, `retry_run` once (the
  cancel point is racy), then switch engines.
- **claude**: needs HOME/USER (keychain); stale auth → Brian runs
  `claude /login` INSIDE tmux (tools/agent-tmux.sh session `agents`,
  window 0) and must see "Login successful" — an empty accessToken in the
  keychain means the flow didn't finish. Keepalive LaunchAgent
  com.agentos.claude-keepalive pings 4-hourly to prevent refresh races
  (parallel cold-start claude spawns can race OAuth refresh — a spawn
  stagger is approved but unbuilt). api_error mid-run = transient →
  retry_run.
- **codex**: strict --output-schema; stale `~/.codex/models_cache.json`
  breaks turns (move it aside). 2026-07-18 UNRESOLVED: supervisor-context
  runs died on `config.toml: unknown variant 'enabled' ... in web_search`
  even after ~/.codex/config.toml was corrected (backup .bak-* exists) and
  a manual probe passed — check for other config sources before running
  codex missions; diagnose, don't retry blindly.

## Portfolio mode (the recursive backlog drain)

Approve a BATCH, not one mission: the scheduler admits what fits and queues
the rest ("queued: repo concurrency cap (K) held by <mission>" / "queued:
writable-path lease held by <mission>" for protected/unbounded paths /
"engine X at capacity") and auto-dispatches on every settle. Protocol:
1. Groom the graph queue (retire delivered ideas via supersedes+status done).
2. plan_queued_idea the next 2-3 bounded, REAL-value items (never make-work).
3. Sanity-gate each spec (agentos-spec-authoring checklist), approve, start —
   collisions queue themselves; same-repo missions run CONCURRENTLY up to the
   per-repo cap K (`admission.max_concurrent_per_repo`, default 3) since AR-2
   landed; `AGENTOS_REPO_SLOTS` remains the environment override.
4. On each settle notification, including canonical `MERGED` close-out: gate
   any new spec, feed the queue, repeat until dry. Intervene only on
   RECOVERY_REQUIRED or infra failures.
Concurrency comes from the per-repo cap, NOT path disjointness (AR-2
optimistic admission; AGENTOS_ADMISSION=pessimistic restores path leases).
Narrow writable paths still matter — for bounded blast radius, and because
enforcement-layer prefixes (service/transitions/workflow/invariants/graph)
and empty writable_paths still serialize against everything. Merged missions
now close out in canonical `MERGED`. Historical missions merged before that
change remain canonically `CANCELLED` with a merge Receipt and display as
`MERGED`; the append-only graph preserves that legacy tail. Treat only those
receipt-backed historical records as merges, never a new `CANCELLED` mission.

## Reviewer chain facts (2026-07-18)

- Normal-profile chain = eligible independent engines first, then the RUN'S
  OWN eligible engine as a recorded last resort (outage degradation;
  fallback_from shows it). High-assurance review excludes the same-provider
  tail. Reviewer exceptions use the remaining eligible routes.
- A disapproval with ZERO blockers = unfinished review → auto-fallback.
- **grok is EXCLUDED from the reviewer chain entirely** (service._review_transports
  filters it): its narration verdicts — sometimes inside blocker strings —
  blocked deliveries and burned fix budgets on phantoms. It remains a full
  executor and backup planner (expect the interim-turn + nudge pattern).
  Review duty = claude + codex (+ same-vendor last resort).

## Cutover accounting

Every settled mission outcome, including canonical `MERGED`, updates the tally
toward "15 consecutive real missions ≥90% unattended": auto-fix recoveries
count as unattended; operator worktree repairs, re-plans, and engine-swaps do
not. Compute the window from the graph (Run nodes + fix lineage + retry events),
never from memory.

## Campaign-hardened patterns (2026-07-20 backlog-close)

- After EVERY approve, immediately kick `POST /api/agent/v1/missions/<id>/run`
  — bare-APPROVED strands until the dispatch-convergence deploy is live
  everywhere. The kick either starts the run or records the queue blocker.
- Approve needs the spec's OWN full base sha (copy from `show`, never
  autocomplete from memory — a fabricated sha tail cost a whole approval
  round). Digest + base both come from the same `show` call.
- Engine reroute: an execution engine given at SUBMISSION is an owner-level
  explicit directive that replies canNOT override (precedence working as
  designed). To reroute a mission to another engine, cancel and RESUBMIT the
  idea with the new execution_engine.
- Moving-main tax: a delivered candidate can be merge-DIRTY or
  composition-red by the time its PR exists. The pipeline-honest recovery is
  a reply asking for a revised spec ON CURRENT MAIN carrying reviewer-approved
  content forward — never operator merge surgery on enforcement paths.
- Review-time vs delivery-time artifacts: PR existence/metadata is a DELIVERY
  product; specs must never make it a review criterion (a reviewer once
  demanded the PR as review evidence and deadlocked the mission).
- Replans converge fastest when the reply names the exact fix, the file, the
  regression test to add, and says "everything else stands." Open-ended
  replies produce scope drift.
- Watch for candidates quietly touching enforcement behavior outside scope
  (checkpoint skips, truthiness fallbacks that launder explicit absence) —
  cross-review catches these; the replan must EXCISE, not soften.
- zsh eats JSON in inline python -c one-liners with quotes; write replies to
  a temp file or use heredocs.

## GitHub API quota is pipeline infrastructure (2026-07-21)

Mission delivery, auto-merge, and redelivery all spend the SAME GitHub
GraphQL quota (5000 pts/hr) as operator gh calls. A shepherding session of
`gh pr checks --watch`, repeated `gh pr view`/`gh run view --log-failed`
exhausted it and every pipeline delivery started failing with
`gh.command_failed` — the shepherd starved the thing it was shepherding.
Rules: never use `--watch` (poll with sleep >=60s if needed); prefer Git fetch
when updating local refs and one-shot `gh api` REST calls (separate core quota) over
GraphQL-backed observation calls. This is not permission to push to main:
use the existing operator landing rail in `AGENTS.md`. Check `gh api rate_limit`
FIRST when any delivery reports gh.command_failed — the fix may be
"wait 4 minutes", not a replan.

## Budgets bound spend, they do not kill work (owner ruling 2026-07-21)

"Stop killing work because of your made up budgets." When a mission stops on
a failed effort (auto-fix loops are retired; every stop awaits an owner
disposition), look at WHAT blocked it before choosing:
- Light blockers (wording, doc claims, repo conventions, proof formalities)
  on an otherwise verified candidate -> retry_run immediately; the shepherd
  continues the work deliberately.
- Heavy blockers (behavioral, enforcement, envelope) -> corrective replan
  with the blockers as constraints, as before.
Never leave near-done work parked in RECOVERY_REQUIRED because a counter
reached two. The K3 audition precedent: excellent 499-line report parked
over one overstated sentence and an unsandboxed breadcrumb hop.

## Load-simulation must be process-group-safe (incident 2026-07-21)

A flake-repro script spawned 12 `( while true; do :; done ) &` spinners to
simulate a loaded CI runner, then `kill $LOADPIDS` from `jobs -p` — which
misses grandchildren, and when the session died the spinners orphaned to
launchd. The machine sat at load 44 for 2+ hours; every prospective-merge
gate and verification run on the box crawled or failed. Rules:
- Run load generators in their own process GROUP and kill the group:
  `setsid` (or zsh `setopt monitor`) + `kill -- -$PGID`, never a pid list.
- ALWAYS `trap 'kill -- -$PGID 2>/dev/null' EXIT INT TERM` BEFORE spawning
  load, so cleanup survives the script dying mid-run.
- Bound the spinners themselves (`for i in {1..600}; do :; done` loops with
  a deadline, or `timeout`-wrapped), so even a failed cleanup self-expires.
- Before claiming any gate/verification failure is "flaky", check
  `uptime` — a load average far above core count means the machine, not
  the code, and someone's orphaned load generator is suspect #1
  (`ps ax -o pid,ppid,command | awk '$2==1' | grep -i 'while true'`).

## GitHub stalls: zero tolerance (owner ruling 2026-07-21)

No GitHub failure may surface to the owner as a stall. Same-turn workaround
(REST fallback, scheduled post-reset retry, alternate path) PLUS a same-day
structural fix for any new failure class. Pre-check `gh api rate_limit`
before merge sequences and schedule around resets silently. If quota pain
recurs after the #106 deferral machinery deploys, the GitHub App
(idea 01KY36D01ZT0ZFN755ZSDM3F03: webhooks + separate installation pool)
jumps to the front of the queue.

## Diagnosis additions (2026-08-29 operating week)

- **`run.executor_incomplete` with an honest reason is a SCOPE signal, not
  a retry.** The service refuses `retry_run` after an `Incomplete:`
  admission by design. Reply into the planning conversation with the exact
  scope correction (extra writable paths, dropped obligation, or the
  operator-work split) and let it respin. Two shapes recur: containment
  cannot reach CoreSimulator (recapture is operator work — see
  spec-authoring) and a gate obligation outside writable_paths (map
  registration, consumer fixtures).
- **`verification.receipt_invalid` twice = the verification mutates the
  candidate.** Retrying cannot help; move the verification to a hermetic
  lane or make the tests candidate-preserving, via corrective reply.
- **Guarded-lane RECOMPOSE_BLOCKED on a gate-only module** is the sealed
  environment refusing non-hermetic verification — same remedy: hermetic
  lane in verification_commands, gate-only coverage stays with the deploy
  gate.
- **Mission ids are not decision ids.** `missions/<id>/retry-*` takes the
  MISSION ULID from the missions table; truncating or pasting the decision
  id yields `mission.not_found` (hit twice). Query
  `select mission_id from missions` when in doubt.
- **`retry_pipeline` is synchronous and can outlive your client timeout**;
  the server keeps going. Re-read the mission state before re-firing, and
  background the call with a generous timeout.
- **Stale-base retained candidates cannot heal by retry** when the fix they
  need landed on main after their base: reverify runs the OLD tree. Land
  the candidate's commits onto current main via the operator rail
  (cherry-pick, recompute, verify, land), then cancel the mission with the
  landing sha as the reason.

## 2026-09-01 operational addenda

- **Mission ULIDs vs Decision IDs, precisely.** Both are Graph node ids
  minted the same way (`Graph.put_node` → `ulid()` in `agentos/ids.py`,
  26-char Crockford-base32) — there is no format tell between them. The
  distinction that matters is which id *space* an endpoint expects; see the
  "Mission ids are not decision ids" bullet above (2026-08-29 section)
  for the concrete failure mode. When unsure which id you are holding,
  don't guess from shape — query `select mission_id from missions` (or the
  decision node's own id) and confirm before calling `retry_run`/`retry-*`.
