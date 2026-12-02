# Agent OS v1 — historical operating context

This file preserves the detailed system map that previously lived in
`AGENTS.md`. It is reference material, not an active instruction file. Some
entries describe retired rules or historical incidents. Inspect the named
code, tests, graph records, and current operations documentation before using
an entry as present-tense authority.

Agent OS is the verified change-control plane for AI coding agents.

Oracle plans missions (or owners submit specs directly); digest-bound
approval, write-contained execution (codex/claude/grok/kimi/opencode/muse), independent
cross-provider review on the guarded lane, an append-only artifact graph,
the terminal cockpit (:4747, tailnet https://jammy.example.ts.net),
the agent API, and MCP provide its operating surface.
Claims use the canonical terms in [`docs/CLAIM_LEXICON.md`](../../docs/CLAIM_LEXICON.md).

## Engineering principles (owner-adopted 2026-08-03)

Written for agent authors: in this repo, prose rules don't hold — only gated
ones do. A rule here should name its enforcement; until it has one, treat it
as a review obligation, not background advice.

- Do not preserve backward compatibility. Remove obsolete paths instead of
  adding compatibility layers, fallbacks, or migrations. Where the
  append-only graph makes deletion impossible, the epoch cut is the
  demolition mechanism: reader shims for historical shapes last until the
  next cut, never "forever".
- Every temporary path — rollback flag, compat alias, retained old name,
  "for now" — lands WITH a mechanical sunset in the same change: a test or
  gate that goes red at its expiry condition. A "delete after X" comment
  with no gate is a defect (two of them outlived their stated sunsets by
  weeks; see service.py:1023, cli.py:122 at time of adoption).
- Choose the simplest implementation that fully meets the current
  requirements. Avoid speculative abstractions, configuration, and
  indirection.
- Grow the system in layers — and a layer is not finished until the layer
  it replaced is deleted. Build → flip → delete is one unit of work; never
  trade a working product for unfinished complexity, and never count the
  flip as done.
- Keep components modular and concerns clearly separated. Enforced on the
  delta: a diff should not add another copy of an existing helper or grow a
  known hotspot (slopcheck measures this today; a deploy-gate check is
  queued).
- Prefer established, well-maintained libraries and lean on the
  dependencies already in the project before writing your own — WITHIN
  `docs/DEPENDENCY_POLICY.md`: the Tier-1 enforcement core stays
  stdlib-only by owner decision, edges take declared pinned exceptions,
  and security primitives are never reimplemented.
- Make architectural decisions for the long term. A stopgap is legal only
  with a named successor and a mechanical expiry; "meant to be replaced
  later" without a date is how interim systems become permanent.
- The second occurrence of any PROCESS failure — operator or pipeline —
  triggers a mechanization obligation: the fix must land a tool, hook,
  gate, or prompt rule that makes a third occurrence impossible, in the
  same change or with a named successor and expiry. Prose rules and
  memories demonstrably do not hold under load (owner-adopted 2026-08-20;
  the rule-to-mechanism inventory lives in
  `.claude/skills/agentos-operator-process/SKILL.md`, and a rule sitting
  there without a mechanism is a review obligation on every
  operator-process change).

## Where truth lives

| What | Where |
|---|---|
| Product plan (Road to Release 1, W1–W6) | `corpus/research/2026-07-release-research.md` §4–6 |
| Commercial release, hosted product, secrets, and onboarding plan | `corpus/research/2026-08-12-commercial-release-roadmap.md` — supplements the W1–W6 plan; the earlier plan governs its release window and this roadmap governs the commercial phases that follow it |
| Roadmap/backlog | the GRAPH (queued Idea nodes) — `python3 tools/mcpcall.py list_queued_ideas` · `docs/BACKLOG.md` is a pointer |
| Deploy/restart cycle + serve env line | `.claude/skills/agentos-deploy/SKILL.md` (defer if busy → exact-main Mac gate → restart → prove port owner + doctor canonical). `agentos deploy-once` (`agentos/deploy.py`) is the SOLE activation/proof/evidence/rollback authority for both the scheduled LaunchAgent and the manual path — `tools/deploy.sh` is a thin wrapper (tmux login-session guard → checked-in posture export → one delegated `python3 -B -m agentos deploy-once --repo <state-root>/deploy-checkout --python <python> --state-root <state-root>` call, propagating its output/exit status) that owns no locking, checkout validation, gate, push, process management, health proof, evidence, or rollback of its own. Manual callers land the desired commit on `origin/main` FIRST: `deploy-once` observes and deploys `origin/main`, never a local checkout, and `<state-root>/continuous-deploy.json` / `<state-root>/verification-evidence/deploy/` are the deployment evidence. `tools/deploy_posture.env` is the single checked-in restart-posture source for `AGENTOS_DISABLED_ENGINES`, `AGENTOS_ENGINE_SLOTS`, and `AGENTOS_REPO_SLOTS`, read by both `tools/deploy.sh` and `tools/install-continuous-deploy.py`; an exported value wins. Candidate gates and startup health proof have no wall-clock deadline: watchdogs report liveness, output/readiness observations, and actual exits without changing the verdict. A red commit is recorded and is not re-gated until `origin/main` changes — with ONE exception (P1.D-lite, owner decision #1 = yes, 2026-08-10): a red whose verdict `failed_modules` are provably disjoint from the deployed→candidate change (tests/test_*.py map to themselves; a fail-closed literal map covers baselines/AGENTS.md/ios-proof/docs; any other changed path denies) earns one `gate_flake_rerun` of the IDENTICAL tree, recorded in the attestation (`flake_rerun`, survives a second red), `<state-root>/flake-rescues.json` (the watchdog pages a module rescued 3+ times in 14 days), and a graph Receipt. The red is never overridden: deploy happens only if the rerun itself completes green; wedged verdicts never rescue. Since PR #263 an UNCHANGED cycle health-checks the port and respawns a dead serve (status `respawned`); serve spawns with stdin=DEVNULL; lsof resolves via which//usr/sbin fallback. Since PR #264 the health proof derives its expected attestation facts (policy digest, graph schema, canary window) from the CANDIDATE's own `python3 -B -m agentos.deploy_expectations` subprocess — the bootstrap law (manual deploy-once for driver/policy-registry changes) is RETIRED; self-referential candidates deploy through the normal loop. The deploy LaunchAgent MUST run ProcessType Standard (PR #274): Background QoS confined gates to efficiency cores — identical shards 552s vs 115s foreground, five straight red gates 2026-07-28. Deferrals: before every restart the driver calls `await_verifying_reviewing_drain` (agentos/deploy.py), a bounded, reporting wait on the worker heartbeat's `verifying_reviewing` list (agentos/worker.py, refreshed each heartbeat cycle) — it proceeds immediately once that list is empty (the common case, since RUNNING missions are already restart-safe per M1), and if the bound elapses with missions still in flight it defers the whole cycle and reports their mission_ids rather than force-killing a synchronous VERIFYING/REVIEWING pipeline; the planning-jobs deferral is still UNBOUNDED, which produced the 2026-07-30 deadlock (wedged serve held jobs "running"; the deferral blocked the very deploy/respawn that would reconcile them — recovery is reconcile()'s own UPDATE by hand; bounding fix queued) |
| Runtime topology (RUNTIME-1 plane split) | `agentos/worker.py`: serve is unconditionally a thin API whose `_WorkerSupervisor` respawns one python3 -B -m agentos worker child that owns canaries, reconcile, dispatch, interrupted-pipeline observation, and the Driver loop behind an atomic state-root worker-heartbeat.json (90s staleness = fail-closed admission). A restart never replays verification or review: the worker records one **Resume once / Keep paused** Decision for the exact interrupted run. The worker plane is unconditional — the retired single-process serve path is gone. Verification sandbox allows loopback only, all egress denied (PR #275); scrubbed child envs must pass DEVELOPER_DIR through (PR #272) or nested git dies on the Xcode.app selection |
| Fast-lane operating mode (owner decisions 2026-07-30) | `workflow.mode=fast` in production, PATH-SCOPED since e4a3fbb: missions whose writable paths match `workflow.guarded_paths` (defaults cover the web/route surface, enforcement core, runner/deploy/server, and ARCH-1 `FLOOR_MODULES` — see Guarding floor modules row) take the FULL guarded lane — preflight, verification, independent review — because fast-mode missions on exactly those paths repeatedly shipped defects no test caught (one silently blanked creator drafts; one enforcement merge carried a live race). Non-matching paths still run approval preflight (G3) but skip verification and independent review; delivery + automerge under the recorded grant; the continuous-deploy gate is UNCONDITIONAL (agentos/deploy.py runs `gate_candidate` in every mode). Owner-authored specs go straight to SPEC_READY via `submit_spec` (POST /api/agent/v1/specs, MCP `submit_spec`; repository identity re-observed, digest-bound approval unchanged, no Oracle turn). Rollbacks: empty `workflow.guarded_paths` restores fast-everywhere; `workflow.mode=guarded` restores the full harness (both hot-reload) |
| Guarding floor modules (ARCH-1 G1) | `FLOOR_MODULES` in `agentos/policy.py` is the conformance inventory for surfaces that must not be path-routed around review: `agentos/policy.py`, `agentos/verification_preflight.py`, `agentos/overseer.py`, `agentos/repositories.py`, `agentos/principals.py`, `agentos/routing.py`, `agentos/routing_policy.json`, `agentos/mission.py`, `agentos/bundles.py`, `agentos/manifest.py`, `tools/test_gate.py`. Defaults of `workflow.guarded_paths` cover that set (and the older enforcement prefixes); tests fail when either drifts |
| Lane pinned at approval (ARCH-1 G2) | The approve Answer records `workflow_mode` (`fast`/`guarded`); mid-run / verify-review sites consume it via `MissionService._recorded_lane` in `agentos/service.py` instead of recomputing from live policy — a mid-flight policy edit cannot re-lane a running mission. Pre-`workflow_mode` Answers fall back to current policy once, with reason `approval_answer_missing_workflow_mode` |
| Server-side approval preflight (ARCH-1 G3/G4) | Lane-gap + containment-hazard + registry/drift guards live in `agentos/verification_preflight.py` and run at approve for **both** lanes (`preflight_verification`); `tools/fastlane.py` mirrors those server findings rather than re-implementing them. Direct API / MCP approval therefore hits the same guards as ship |
| Work / Builds / Library product (web front door) | Append-only Work-as-Idea revisions + projections: `agentos/work_product.py`, `agentos/build_product.py` (shared six Build states), `agentos/library_product.py`; assets `agentos/web/work*`; design authority `docs/design/work-canvas-builds/` + `.claude/skills/ui-surface-parity/SKILL.md` (codex owns direction; PRs #214–#257) |
| Terminal cockpit (TUI — operator surface) | `agentos/tui.py` + `agentos/tui_app.py` (optional extra `tui`, granted 2026-07-25); aligned to Builds / Needs you / History / Operator with amber = decision-backed attention only (PR #258); raw Mission vocabulary lives in the Operator layer; agent-API contract gaps for full Build-projection adoption are recorded in PR #258; events long-poll uses a synthesized ULID clock cursor (never an empty `since`) |
| Driving missions (submit→gate→approve→watch→recover) | `.claude/skills/agentos-babysit/SKILL.md` · fast-lane driver: `tools/fastlane.py` (ship/watch/deployed/gateblock) — the deterministic operator loop; hand-copying digests is a known error source. Spec-shaped guards are server truth in `agentos/verification_preflight.py` (runs at approve for every lane; ship mirrors the SPEC_READY findings): unregistered `tests/test_*.py` lanes (#278/#279), containment hazards, writable sources pinned by the simulator-proof `source_digest` (blocking — the #326 class; remedy `python3 tools/verify_ios_proof.py --advance-source-digest`), and advisory warnings when a spec edits a surface a literal drift gate pins (`DRIFT_GATES`) without that suite writable. `ship` itself still checks what only the client can: stale bases whose movement overlaps writable paths, and drift gates already red on the canonical checkout (refuses — a red base parked deploys for a day, 2026-08-02). `submit_spec` observes the CANONICAL managed checkout (`/Users/owner/Agent OS Repositories/btmerr/agent-os-v1`), so fast-forward it too, not only the owner checkout |
| Operator-surface drift gate (owner-flagged failure class, PR #294) | `tests/test_posture_consistency.py` (gate lane registered in `tests/gate_manifest.json`): skills must describe BOTH fast and guarded modes, `AGENTS.md` must keep its Fast-lane and Runtime-topology rows consistent with `agentos/server.py` + `agentos/deploy.py` reality, and posture keys are read from `agentos/policy.py` — drift now fails the deploy gate instead of waiting for Brian to notice. Companion tool: `tools/slopcheck.py` (`--hotspots`, `--coverage-data/--diff-base` deadness; deterministic, versioned) |
| Recurring queue grooming (idea retirement) | `agentos/queue_groom.py` (stdlib-only read-side matching: completed-idea merge-receipt matches, gate-repair retirement against the deploy attestation, forked-head collapse, delivery-evidence suggestions from bounded read-only origin/main probes — ls-tree/grep/log with per-pass probe budget; unresolved repository identity and malformed attestation shapes DEFER, never decide) + service-side mutations `_run_queue_auto_groom` in `agentos/service.py`. Every enabled pass advances an operational heartbeat; the append-only graph records one `queue_groom_sweep` Receipt only when the timestamp-free outcome changes. Delivery evidence never auto-retires: it raises owner retire/keep `queue_groom_retirement` Decisions whose retire answers are atomic with the retirement (a failed retire rolls the Answer back), whose `suggestion_key` excludes the authority commit so a keep suppresses that evidence set permanently across main movement, and whose FYI notification joins the routine digest instead of paging individually. Policy switch `queue.auto_groom` (hot-reload); tests `tests/test_queue_groom.py`. Landed 2026-08-21 (bd093763..3e338a32); receipt/attention compaction updated 2026-08-28 |
| Authoring mission ideas/specs | `.claude/skills/agentos-spec-authoring/SKILL.md` |
| Engine/agent API contract | `docs/AGENT_API.md`, `docs/MCP.md` |
| Cost/routing policy | `docs/COST_MODEL.md` |
| Security threat model + enforcement map | `docs/SECURITY_THREAT_MODEL.md` |
| Machine-checkable AOSV1-004 non-regression invariants | `docs/INVARIANTS.md` (generated from `agentos/invariants.py`) |
| Typed owner policy + `/settings` | Registry, validated hot-reloading overrides, safety floors, and provenance: `agentos/policy.py`; cockpit/API wiring: `agentos/server.py`; operator contract and inventory: `docs/OPERATIONS.md` § Policy registry |
| GitHub quota-aware pauses | Quota detection: `agentos/runner/deliver.py`; durable paused stages + due-window watchdog Decision (**Resume once / Keep paused**, never automatic replay): `agentos/service.py`; shared Needs-you projection: `agentos/build_product.py`; health projection: `agentos/doctor.py`; policy switch: `agentos/policy.py` (`github.quota_deferrals`) |
| GitHub App foundation | Signed webhook ingress and repository-scoped installation-token minting: `agentos/github_app.py`, `agentos/server.py`; setup/cutover boundary: `docs/OPERATIONS.md` § GitHub App foundation — this does **not** yet replace `gh` authentication, Driver polling, quota deferrals, observation, or delivery |
| Bounded interview-mode Oracle planning | One optional batch of at most five numbered questions, one owner answer, then a proposal: `agentos/oracle/planner.py`; API behavior: `docs/AGENT_API.md` § Planning jobs |
| Planning reliability (ARCH-1 P1/P2) | Typed `oracle.empty_proposal` when the model returns a null/empty mission body (`agentos/oracle/planner.py`); failed planning jobs surface `stream_path` so the operator can open the raw turn (`agentos/oracle/jobs.py`); bounded auto-retry behind `planning.auto_retry_attempts` (infra-shaped failures + at most one empty-proposal escalate of reasoning effort — never a silent engine swap) |
| Structural prior-art (ARCH-1 P3/P4) | Pre-turn `prior_art` block is a computed planning input (`prior_art_context` in `agentos/oracle/planner.py`), not post-proposal evidence only; planning memory selection is relevance-ranked against the idea text (`memory_context`); merge success records a `kind=merge` Memory at `merge_finalized` (`MissionService._record_merge_memory` in `agentos/service.py`; `MEMORY_KINDS` includes `merge`) so shipped work is visible to later planning/prior-art (`agentos/memory.py`) |
| Verification watchdogs + landing discipline | Contained verification and its identity/attestation probes have no elapsed-time failure verdict. The mission-level VERIFYING watchdog reports long-running work without killing it, changing state, retrying it, or blaming the candidate; only an actual probe/process exit or invalid evidence can fail verification. Landing: `python3 tools/fastlane.py landclean` confirms the exact unpushed commit set, composes it in a PRISTINE clone of current origin/main, and pushes only when the composed candidate's IMPACTED-LANE GATE is green: the same `agentos/test_impact.py` closure missions use (plus every changed registered test module as its own lane, plus the always-on structure-ratchet lane) runs sandboxed in the clone, refuses the push on any red or inspection failure, and re-observes the clone's HEAD before pushing so a lane cannot mutate what lands (added 2026-08-11 after decd878 shipped a regression its self-chosen proof lanes missed). `--override "<reason>"` bypasses the gate and appends a durable record to `<state-root>/landclean-overrides.log` after the push. Direct-write diffs also get one fresh-context adversarial reviewer subagent pass before landclean (non-binding; it caught four real defects in the gate's own landing). Landclean still does not run the full suite: continuous deployment is the sole exact-main release authority and runs the canonical gate once before changing the live service. Known limitation: the impact closure matches symbol NAMES, so a common name (`list`) floods the selection and the cap can truncate the true covering lanes — distinctive symbols gate precisely; floods defer to the deploy gate, same as missions. Never test inside `~/agent-os-v1`, which is shared with sibling sessions whose uncommitted WIP reddens shards. `python3 tools/fastlane.py parityproof` runs the Seatbelt containment parity proof in the canonical checkout with `AGENTOS_PARITY_PROOF=1`, reports load average and elapsed time, and exits with the proof's REAL exit code, avoiding verdicts inferred from piped unittest output. `python3 tools/hygiene_audit.py` mechanizes the standing seven-step audit and reads AUTHORITY — origin/main for repository facts, the live graph for mission facts — never the working tree, because hand-running it against a stale local checkout twice produced drift reports for files that were already correct (2026-07-31). `refreshclis` re-vendors engine CLI help and lands it the same way (grok auto-updates often). Known-remaining six-shard gate flakes are queued, not folklore |
| Failure-cause vocabulary (historical recovery evidence) | `agentos/failure_cause.py` keeps only the `environment` / `candidate_defect` / `spec_defect` / `infrastructure` / `unknown` constants used to interpret STORED `payload['failure_cause']` strings on historical `fix.exhausted` artifacts and recovery hints (`MissionService._recovery_failure_cause` in `agentos/service.py` interpolates them verbatim). The mechanical classifier, its regex families, traceback path attribution, and dispositions table are retired: new verification or review failures stop in `FAILED` and receive no classified cause. |
| Owner-invoked recovery | Automatic fix and continuation execution is retired. `retry_run` and `retry_pipeline` remain explicit owner/API actions; historical `fix_run`, `fix_exhausted`, and `fix_exhausted_disposition` artifacts remain readable because the graph is append-only. The pipeline-recovery Decision for an interrupted VERIFYING/REVIEWING run offers THREE owner choices since 2026-08-11: `resume` (one continuation), `defer` (stay paused), and `abandon` — the exit for a phantom pipeline with nothing left to record (cancel is service-refused mid-pipeline; three reproducible wedges on 01KZPDDHYD lacked any door). Abandon records an honest failure through the existing `verification_failed` transition, retains the candidate worktree, and releases the writable lease (`_answer_pipeline_recovery` in `agentos/service.py`; tests `tests/test_recovery_park.py`). |
| Test-harness liveness doctrine | `tests/support.py` is the one home: `wait_until` has a load-scaled DEFAULT deadline (an unreachable condition raises a named AssertionError instead of hanging — the 2026-08-10/11 'trickle-CPU deadlock' was an unbounded wait polling for a state the candidate's own regression made impossible, stack-dump proof); `load_scaled(base)` scales any wall bound by per-core 1-minute load (floor 1x, ceiling 10x) — never hand-code a bound that reds under gate load; `WAIT_TIMEOUT_SECONDS` stays None and belongs to `Event.wait` callers ONLY (pointing it at the sentinel redded a gate); `install_thread_leak_check(test)` fails a test whose background threads outlive teardown, naming the thread and stack. Gate shards run with `PYTHONFAULTHANDLER=1`; after 8 consecutive 60-second windows with zero output growth, regardless of CPU-time growth, the gate watchdog SIGABRTs the silent shard so it self-diagnoses with full thread stacks (`tools/test_gate.py`). This keeps a two-window margin above the roughly six quiet windows observed in healthy disk/Git-heavy gate phases. Any output growth resets the counter. test_server uses `load_tests` so subclasses of the fixture-plus-suite base contribute only tests they define (default discovery ran the 53-test base FOUR times). |
| RECOMPOSE_BLOCKED recovery doors | Two explicit owner doors since 1a1a664 (2026-08-09), contract in `docs/AGENT_API.md`: `retry_pipeline` accepts only a retained, CLEAN candidate worktree whose observed HEAD is the exact approved reviewed head, transitions back to `DRAFT_READY`, and requests ONE fresh prospective composition attempt through the existing bounded merge gate — never replaying verification or independent review; a dirty worktree or changed HEAD is refused with `retry.recompose_candidate_changed` (detail names the reviewed identity and the observed fact, preserves the candidate, requires a superseding mission). `cancel` requires a reason and optionally records a graph-validated `superseded_by` lineage. `recovery_hint.recommended_action` is `retry_pipeline` only for the clean exact-head case, null-with-reason otherwise, and never reports that no recovery action is required. Doors policy in `agentos/service.py` (`_recompose_recovery_eligibility`); tests `tests/test_recovery_eligibility.py` + `tests/test_auto_merge.py` |
| Retry recompute provenance | Since 314a471 (2026-08-09) `retry_pipeline` verification attempts recompute impact-closure additions under the DEPLOYED selector instead of replaying the stored command list (a poisoned stored selection previously replayed forever), and each retry verification Event is stamped `recomputed: true` plus `verify_trigger`, so provenance distinguishes a recomputed selection from the original. Tests: `tests/test_test_impact.py`, `tests/test_recovery_park.py` |
| Optimistic per-repository admission | Isolated same-repo runs up to cap K, protected/empty-path serialization: `agentos/service.py` (`_admission_blocker`); settings: `agentos/policy.py` (`admission.*`) |
| Single-sourced slots and admission (ARCH-1 S1) | Live authority is the policy registry: `admission.max_concurrent_per_repo` (int, cap K) and `engine.slots` (a single serialized string, default `codex=1,claude=1,grok=1,kimi=1,opencode=1,muse=1`, in the `AGENTOS_ENGINE_SLOTS` bootstrap format; an engine absent from the string falls back to the shared count embedded in the key's own default). `AGENTOS_DISABLED_ENGINES`, `AGENTOS_ENGINE_SLOTS`, and `AGENTOS_REPO_SLOTS` are bootstrap-only constructor overrides (`agentos/cli.py` → `MissionService`); the service never re-reads ambient env mid-flight and a name explicitly present at spawn always wins for the life of the process. `AGENTOS_REPO_SLOTS` `default=` is dropped so the baseline cap comes from `admission.max_concurrent_per_repo`. Unregistered engines fail closed to zero capacity (`MissionService._engine_slot_cap`). Operator inventory: `docs/OPERATIONS.md` § Policy registry |
| Owner-invoked mechanical redelivery | Exact reviewed-artifact preservation across base movement: the Driver only observes an open/stale PR and records one **Merge once / Recover once / Keep open** Decision for the exact run and reviewed head. It never repeats merge or redelivery. A positive owner answer invokes one contained attempt through `agentos/runner/worktrees.py`, `agentos/runner/deliver.py`, and `agentos/service.py` (`_mechanical_redelivery`); invariant map: `docs/INVARIANTS.md` |
| Mission exit doors + close-out housekeeping | Legal exits and triggers: `agentos/transitions.py`; merged and cancelled close-out reclaim worktrees under the allocation-root safety guard, while `FAILED` and `RECOVERY_REQUIRED` deliberately retain theirs as recovery material for `retry_pipeline`; decision withdrawal and supersession PR cleanup: `agentos/service.py`; doctor reports worktree `directory_count` and `total_size_bytes`; operator contract: `docs/AGENT_API.md`, `docs/OPERATIONS.md` § Supersession cleanup |
| ALREADY_SATISFIED terminal + harness-owned completion (ARCH-1 T1–T4) | Legal terminal state + trigger in `agentos/transitions.py` / `agentos/workflow.py` (display bucket shares MERGED in `agentos/projections.py`). Writer path in `agentos/service.py`: a successful executor exit plus an empty observed worktree replays the Mission's own `verification_commands`; green → `ALREADY_SATISFIED` / `already_satisfied`, red or absent commands → `FAILED`. `agentos/executor_protocol.py` creates canonical completion and decision-ledger framing, so model-authored footer or sentinel syntax never discards a candidate. The executor prompt forbids redundant full-suite, subagent-review, and background-check work because contained verification, independent review, choices audit, and exact-main gating belong to the harness. Origin Idea auto-retires via the canonical `resolve_origin_idea` in `agentos/intent_trace.py` (consumers: service close-out, `bundles`, `library_product`, `work_product`) |
| Engine CLI canaries + cached health gates | Bounded real-CLI canaries, sanitized durable results, cached auth/health, and refresh scheduling: `agentos/engine_health.py`; startup/admission gates: `agentos/service.py`; doctor projection: `agentos/doctor.py` |
| Canonical vs displayed mission state | Lifecycle reducer truth: `agentos/workflow.py`, `agentos/transitions.py`; ledger projection: `agentos/projections.py` (`displayed_mission_state`) — `MERGED` is a canonical terminal state, while referenced cancelled close-outs display `SUPERSEDED` as a projection. The permanent append-only pre-#330 legacy tail remains canonically `CANCELLED` with a merge Receipt and DISPLAYS its canonical `CANCELLED` — `SUPERSEDED` only when a referenced close-out, never `MERGED`: `agentos/projections.py` computes the merged flag as `state == "MERGED"` only (forensics 2026-08-09 disproved the earlier displayed-as-`MERGED` claim) |
| Contained-verification parity | Landed 6cae023 (2026-07-31, direct — the fix class cannot verify through the env it fixes; bootstrap exception like deploy.py): tests/test_service_loop-class modules run green INSIDE Seatbelt verification. `agentos/runner/verify.py`: whole selected-developer-tree read closure, anchored xcrun_db regex cache access (all other ambient temp denied, adversarially tested), sealed-env Xcode ladder, inherited-containment mode for matching-version nesting (flag flows binding→receipt→validator), memoized descendant-Xcode attestation. New legal trigger `inspection_failed` (transitions+workflow) replaced a latent `_set_state(blocked=...)` TypeError in three inspection-failure handlers. End-to-end proof `AGENTOS_PARITY_PROOF=1 python3 -m unittest tests.test_containment_parity` (~1-3 min; env-gated to keep the routine release gate focused; hygiene cron runs it 6-hourly). The fastlane `_containment_hazards` ship deny-list STAYS until the cron proof has a green track record |
| Canonical lane-execution env contract | `lane_pythonpath_entries` in `agentos/runner/verify.py` is the SINGLE home for lane PYTHONPATH assembly (candidate root + `tests/`), consumed by all three lane executors: the deploy gate (`tools/test_gate.py` `shard_environment()`, whose narrow ModuleNotFoundError copied-gate fallback is pinned byte-equal by `LaneEnvContractPinTest` in `tests/test_continuous_deploy.py`), contained verification, and recompose-reverify (`agentos/runner/deliver.py` passes `worktree=scratch`); the tri-env identity test in `tests/test_verification_policy_bridge.py` inspects the REAL gate/contained/reverify assemblies and pins ambient-append ordering. Landed da715c0 (2026-08-09, bootstrap exception — the fix could not verify through the reverify env it fixes); root cause of the 2026-08-09 `RECOMPOSE_BLOCKED` epidemic: a divergent reverify child env falsely redded green candidates (bare-importer test modules resolved at the gate but not in the sealed env) |
| Bounded impacted-test closure (contained verification additions) | `agentos/test_impact.py` `plan_test_impact` adds uncovered registered covering modules to contained verification up to `MAX_ADDED_MODULES` (12); the remainder is a reported `deferred_to_deploy_gate` tail with per-module reasons: `non_hermetic` (excluded via `verification_preflight.hazardous_test_modules`, the single-source hazard inventory; 3e3387d) or `over_cap` (clean module dropped purely by the cap; #598 220ba91, owner-ruled bounded deferral 2026-08-09). The full suite remains exclusively the deploy gate's job. Registering a NEW test module means APPENDING it to an existing `tests/gate_manifest.json` canonical_lanes lane — a new top-level lane entry breaks `len(canonical_lanes) == SHARD_COUNT` and the gate refuses to partition, total-redding every candidate (two missions did this 2026-08-18; mechanical invariant gate queued as idea 01M0CAFRD9). Hermetic members are marker-scanned as RAW SUBSTRINGS: even a docstring saying "no subprocess" is a family-D hit. Tests: `tests/test_test_impact.py` |
| Candidate immutability binds semantic identity | Since a875ed2 (2026-08-09) verification's immutable-candidate check binds tracked tree content, HEAD's resolved commit plus every ref's VALUE read through git plumbing (`_git_reference_identity` in `agentos/runner/verify.py`), and worktree cleanliness; the raw `.git` byte/inode/mtime hashing is DELETED (it refused passing results — 18/18 audited refusals were false positives from long suites exercising real git churning index stat metadata). Sibling-worktree index churn and plain commit+reset churn are identity-neutral; ref retargets and tracked-byte tampering still refuse the result; the writable-root Git-metadata hard-link alias refusal is preserved as its own point-in-time scan. Proofs: `tests/test_verification_policy_bridge.py` |
| Product smoke gate (dead-front-door class) | `tests/test_product_smoke.py` (c60fa46, recovery plan P1.B), registered in `tests/gate_manifest.json` (the sole lane registry since #683; `tools/test_gate.py` holds no literal lanes): stdlib-only asset-closure proof (every `agentos/web/*.html` script/css/module URL must match exactly one real `_GET_ROUTES` entry via the real dispatch matcher, with an existing `_send_file` target and sane MIME) plus a real loopback page-serve proof (every page + asset returns 200, correct MIME, non-empty). The 2026-08 green-but-dead class — 12 consecutive deploys shipped a 404 `/shared.js` that killed every page's JS while 3,084 tests stayed green — is now a mechanical gate red |
| Independent infrastructure watchdog (owner-paging, serve-independent) | `tools/infra_watchdog.py` + LaunchAgent `com.brian.agentos.infra-watchdog` (installer `tools/install-infra-watchdog.py`, 120s ticks from the deployed checkout; tests `tests/test_infra_watchdog.py`). Read-only observation + ntfy paging with 6h per-condition dedupe and per-episode escalation (repeat pages of one continuous episode send urgent); elapsed time never becomes a verdict. By default it kills nothing and changes no state: the one termination door (`evaluate_wedged_deploy_once`, for a deploy-once process alive >3h whose SAME pid then survives a further 6h with zero continuous-deploy.log growth) SHIPS DISABLED and only pages + logs its JSON evidence line to `<state-root>/infra-watchdog-actions.log`; it acts only while the owner keeps the word `enabled` in `<state-root>/watchdog-kill-authority` (delete the file to disarm). Conditions: dead serve/readiness, broken front-door asset closure, stale worker heartbeat (>300s), main parked red >30 min (page names the red modules from the attestation), deploy lag (>5 undeployed commits with the oldest >2h old; unreadable git state pages rather than staying silent), undeployed self-heal (>10 undeployed commits touching agentos/deploy.py, informational once per episode), silent park (tip neither deployed nor red with no gate running, 2-tick confirm), wedged gate shard (5 sustained flat watchdog reports — the trickle-CPU class; 2-4-report quiet stretches are healthy git-heavy work, calibrated live 2026-08-10), orphaned unittest/test-gate processes reparented to launchd >6h (the pid-671 class, 2026-08-10), low state-root disk. Installing retires the interim P0.5 frontdoor tripwire (same change, build→flip→delete). The in-product probe (recovery plan P1.C) remains the richer product-level layer; this one exists so a dead serve cannot silence its own alarm |
| Owner-managed remote execution hosts | `agentos/runner/remote.py` SSH lane + the placement seam in `agentos/service.py`. LIVE with INTERIM ENGINE SCOPING since 2026-08-11 (owner-directed): the state-root hosts.json was restored from the 2026-08-09 park with `engines` reduced to `codex,grok,kimi` (2 slots each) — the three engines verified authenticating ON jamburgr. All three original `run.provider_failed` casualties were claude routed to jamburgr, where the claude credential is login-keychain-bound. The sandbox-identical execution canary (same sandbox-exec profile, argv, and environment as a real remote supervise) is the placement gate: an authentication-shaped canary death parks only that (host, engine) pair for the current hosts.json identity, sibling engines stay selectable, and a successful SSH probe does not unpark it. hosts.json hand-edits are not the auth-failure control. Claude stays parked on Seatbelt-over-SSH hosts until a later owner-approved isolation change, not until a profile grant (the remote Seatbelt profile is not widened with securityd, mach-lookup, or user-keychain grants). Re-adding opencode or muse waits on the canary gate plus verified remote authentication; the isolation restriction applies to claude. `MissionService` reloads and strictly validates hosts.json for each new placement, invalidates canary and health facts when its normalized identity changes, and keeps immutable host facts on in-flight Runs. Still-true architecture facts: jamburgr uses destination `jamburgr-live`, an SSH alias for LAN mDNS `jamburgr.local`, instead of the tailnet IP because macOS Tailscale runs in the GUI login session and an unattended reboot strands that path at the login window. The optional per-host `engine_slots` map declares engine capacity (default 1 when absent); jamburgr declares codex=2, grok=2, kimi=2 for #552's running/declared-capacity placement scorer, while claude remains parked on Seatbelt-over-SSH hosts until a later owner-approved isolation change, not until a profile grant. Isolation is interim Seatbelt-over-SSH under corpus/notes/2026-08-08-remote-host-tier-decision.md, mechanically sunset after 2026-10-15 by `tests/test_sunsets.py`; the successor is microVM/container-class isolation. Dispatch retains bounded local warm affinity, deterministic declared-order ties, and probe-gated remote selection. A successful remote supervisor returns only `{base_commit, branch, head_commit}`; the laptop durably adopts a local allocation, transfers that exact head once, and owns the ordinary local manifest, verification, review, and delivery pipeline. The remote supervisor never runs `VerificationRunner` or pushes the candidate |
| Backlog model routing | `agentos/routing_policy.json` (v4) + `agentos/routing_ledger.py`: engine health first determines the eligible execution set, and an owner-directed executor is accepted only from that set. Ordinary automatic routing then applies bounded predecessor-failure escalation (using `capability_tiers`), cold-start exploration, the qualified ledger, class policy, and deterministic fallback. Since 2026-08-25 (routing program Phase A) the qualified-ledger rule ranks all candidates in a mission class on ONE shared economics basis — reported cost, else imputed for all, else tokens-per-merged-PR — and rejects only `usage-unmeasured` cells (the blanket `cost-incomplete` lockout is retired); kimi/muse/grok adapters emit tokens + effective model on `run.usage`, and `agentos/rate_card.json` prices grok-4.6 (estimated basis) and prices claude by the recorded effective model. The review model floor is enforced unconditionally by transport defaults (opus-5 / gpt-5.6-sol), not by risk tier |
| One-shot MCP calls | `python3 tools/mcpcall.py TOOL '<json>'` |
| Persistent CLI terminals | `tools/agent-tmux.sh` → tmux session `agents` |
| State root (graph, runs, worktrees, tokens) | `~/.local/state/agent-os-v1/` |
| Continuous deploy (merges self-deploy) | LaunchAgent `com.brian.agentos.continuous-deploy` via `tools/install-continuous-deploy.py`; logs `~/.local/state/agent-os-v1/logs/`; unwedged 2026-07-19 (PR #37 — `observe_repository` tolerates detached candidate worktrees; regression test in `tests/test_continuous_deploy.py`) |
| Read-side graph products | scoreboard, evidence packs, mission replay (`agentos/replay.py`, CLI, Agent API, MCP), prior-art memory rows, `/api/v1/subgraph`, `/api/v1/graph` (explorer tab, vendored force-graph in `agentos/web/vendor/`), `agentos/impact.py`, `agentos/skillscan.py` |
| Push notifications | ntfy (interim; SECRET topic) with web tap-through deep links `/operator#decision-<id>`/`/operator#mission-<id>` via `AGENTOS_PUBLIC_URL`; native actions remain `agentos://`; APNs queued as idea. Since bb507481 (2026-08-24), behind default-off `notify.safe_notification_actions`, eligible recovery Decisions carry one-tap choice-specific `POST /act/<nonce>` capability URLs (single-use, 15-min expiry, digest/choice/channel/actor-bound, no credentials in the payload; route registered under its own `_AUTH_ACT` class in `agentos/server.py` — the nonce is the auth, minted in `agentos/attention.py`) |
| Native iOS app | `apps/ios/` — xcodeproj GENERATED by xcodegen (never committed); current product target is Work / Builds / Library from `docs/design/work-canvas-builds/`; the shipped legacy token layer remains codegen'd from the explicitly transitional appendix in `docs/design/DESIGN_SYSTEM.md` until native migration, drift-gated by `tests/test_ios_theme.py`; device install `apps/ios/README.md` |
| Product design authority | `docs/design/DESIGN_SYSTEM.md` → `docs/design/work-canvas-builds/reference-manifest.json` → the nine current Figma pages recorded for `FIGMA_FILE_KEY_1`; repository Atlas is supporting visual-library infrastructure, not a competing product direction; parity rules live in `.claude/skills/ui-surface-parity/SKILL.md` |
| JIT corpus (vendored research + tool recipes, agent-searchable) | Rebuildable source-linked packet engine `agentos/corpus.py` + thin `python3 tools/corpus.py build/search/packet/shadow/eval/doctor`; FTS5 covers tracked `corpus/`, `docs/`, and repo-owned `.claude/skills/` (the gitignored `.agents/skills/` local mirror is deliberately excluded so clean clones agree), with digest-current atomic rebuilds, bounded heading-aware chunks, typed authority/currentness metadata, deterministic trigger-gated packets (≤4 hits/4,800 chars), fixed offline evaluation, and owner-only shadow evidence. The packet contract is engine-neutral; engine identity does not alter output. `agentos/corpus_trigger_policy.py` remains the caller-supplied materiality gate; graph Memory/prior art stay separate. Entry/currentness contract: `corpus/README.md`; skill: `corpus-search`. Automatic Agent OS prompt injection remains unapproved pending creator-journey evidence |
| Slop metrics (erosion/verbosity, SlopCodeBench arXiv 2603.24755) | `python3 tools/slopcheck.py <dirs> --baseline origin/main` (stdlib-only; `--rev` for rev-vs-rev audits, `--hotspots` mass×churn work-queue, `--coverage-data/--diff-base` deadness, `--self-test`); review method + thresholds in `.claude/skills/slop-check/SKILL.md` — gate the delta, not the snapshot; known sink: `agentos/server.py` route ladders |
| Prompt provenance + trajectory capture | `agentos/prompt_registry.py` (versioned templates; every assembled prompt leaves a (template, version, digest) ref on its graph payload — text kept only where replay cannot rebuild call-time state) + `agentos/flight_recorder.py` (write-behind CAS under `<state-root>/artifacts/`, secret-shape redaction, drop-counting bounded queue) — flight-recorder M1/M2, PRs #304/#306 |
| Graph epochs (archive + fresh start) | `python3 tools/epoch.py archive/seed/verify/export` + `tests/test_graph_epoch.py`: an epoch cut preserves the whole graph as an independently verifiable archive under `<state-root>/archive/` (rotation-proof name, manifest sha256 + chain report) and seeds a successor whose genesis Decision commits to the archive identity; carried backlog Ideas keep original ULIDs with digests EQUAL to their archived form. Seed requires quiesce + `--confirm-plan-digest`; the retired live file is renamed, never deleted. Epoch-1 cut executed 2026-07-30 (archive/epoch-001, retired live file parked) |
| State-root confidentiality | umask 077 at import, directories 0700 / sensitive files 0600 including WAL companions and mirror publication (`agentos/paths.py`, PR #299); idempotent symlink-safe repair `python3 -m agentos state-permissions --audit\|--repair` (126,254 objects repaired 2026-07-31); doctor carries a constant-cost sensitive-paths check in the shallow projection and the full audit only in deep (`agentos/doctor.py shallow_diagnose`, #301) |
| Semantic notification contract | `agentos/attention.py build_notification_payload` (contract_version 1): action/reason/consequence/recommendation/affected-goal copy, legal verbs only (Review, Revise, Defer, Resume, View result), episode coalescing + withdrawal; ntfy/digest render from it (#296), web attention surface adopted (#298 + needs_you truthfulness fix 27d44c8 — a closed episode removes the CARD, never the state). Routine digest delivery is single-attempt: a pre-I/O `notification_digest_attempt` Receipt prevents replay after rejection, HTTP 429, ambiguous acceptance, interruption, or restart; later product events may form a fresh digest. iOS/APNs adoption pending |
| muse engine | adapter `agentos/runner/muse.py` (executor only, mechanically review-ineligible via the shared `REVIEW_INELIGIBLE_ENGINES` authority, slot 1, standard privacy tier `muse-spark-1.2` per owner ruling 2026-08-07, offline echo canary, file-based auth `~/.config/muse/auth.json`); onboarding note `corpus/notes/muse-engine-onboarding.md`; skill `.claude/skills/muse-code`; vendored CLI docs `corpus/clis/muse.md` |

| Cutover verdict + operating guide | `corpus/notes/CUTOVER_REPORT.md` (2026-07-19: bar met, switch-now) |
| Legal mission state machine | `agentos/transitions.py` (AOSV1-026; wiring via 027 queued) — illegal transitions become stable errors |
| Model/effort routing | `corpus/notes/model-routing-proposal.md` + `agentos/routing_ledger.py` (deterministic outcome ledger; engine health determines eligibility before an eligible owner directive can control selection) |
| Shadow reviewer (RETIRED, non-binding) | live audition/creation machinery retired 2026-08-17: `agentos/overseer.py`'s shadow-turn subsystem, `agentos/service.py`'s post-gate call site + promotion decisioning, `review.shadow_enabled`, and `agentos/routing_policy.json`'s `review.shadow_candidate` key are all gone — no code path can append a new `shadow: true` Review or raise a `shadow_reviewer_promotion` Decision. Its final candidate `codex/gpt-5.6-luna` closes out unfinished in `review.retired_shadow_candidates` (`opencode/gemini-3.5-flash` retired 2026-07-20 — 21% agreement, too lenient to bind; `opencode/claude-sonnet-5` audition closed early). Already-recorded shadow Reviews still render and score exactly as before (binding-review selector in `agentos/bundles.py`; precision scored in the scoreboard's `shadow_review` block) — historical-read only, see `tests/test_shadow_retired.py` |
| Mission size envelopes | graduated bands + ceiling-amendment Decisions (no cliffs); failed efforts stop once and require an explicit owner recovery action; infrastructure failures remain separately accounted |
| Idea lifecycle | retire/close verb end-to-end (web+iOS+API+MCP) — dead ideas leave the backlog |
| Failure accounting | scoreboard splits infra vs mission failures; unattended-rate excludes infra only |

## Invariants (do not relitigate silently)

The closed AOSV1-004 registry and its live enforcement/test mappings are
canonical in `docs/INVARIANTS.md`; the operational invariants below remain in force.

- Append-only graph: no updates/deletes; corrections are superseding nodes.
- Node taxonomy is hard-capped; `Memory` was the one type admitted after v1
  (durable failures/decisions, read by the Oracle at planning time) — the
  justification is recorded in `corpus/notes/memory-artifact.md`. Edge taxonomy
  did not grow: memories reuse `derived_from` and `supersedes`.
- One-digest approval binds mission content + base commit; changes invalidate.
- Auto-merge only under the recorded repo-scoped grant (btmerr/agent-os-v1);
  every other repo delivers draft PRs.
- Writable paths are harness-enforced bounds; per-repo parallelism is an
  optimistic concurrency cap K (AR-2, decision 01KXYXEY7X; env
  `AGENTOS_REPO_SLOTS`) —
  same-repo missions run concurrently in isolated worktrees and conflicts
  are detected/recovered at merge time. Enforcement-layer prefixes (AR-9:
  service/transitions/workflow/invariants/graph) and empty writable_paths
  still serialize. Fix runs re-enter without re-admission by design (the
  cap counts RUNNING+VERIFYING+REVIEWING).
- Reviews are independent-engine first; same-vendor only as recorded last
  resort. A disapproval with no blockers is not a verdict. Which missions
  get review is lane policy (`workflow.mode` + `workflow.guarded_paths`);
  HOW review runs when it runs is this invariant, in every mode.
- Canonical release verification: `python3 tools/test_gate.py`, run once on
  exact merged `main` by continuous deployment. Mission verification commands
  use universal tools and no vacuous negations — mechanically enforced at
  approval (preflight).
- Never deploy on a red or crashed gate; elapsed time and watchdog reports do
  not change the verdict. Check the suite's REAL exit code (`$?`), not a pipe
  tail — a red gate deployed through a piped grep once.
- grok, kimi, opencode, and muse never review. One shared authority defines
  review ineligibility (`REVIEW_INELIGIBLE_ENGINES` in `agentos/mission.py`,
  consumed by validation, cockpit discovery, and the runtime chain builder
  alike since 81b18c71); grok emits narration verdicts, the others are
  mechanically ineligible. The binding claude review transport is pinned to
  claude-opus-5 and codex review to gpt-5.6-sol (constructor defaults in
  `agentos/oracle/transport.py`).
- Mid-run judgment checkpoints raise Decisions and never cancel a run — only
  a mechanical bounds violation (writable-path) stops a run. Checkpoint
  thresholds measure the REAL untruncated line delta; prompt truncation is a
  payload concern only and never feeds the threshold. Since 46dd3cdf the same
  40%/75% checkpoints also record one observe-only trajectory prefix score
  per (Run, threshold) via the grade scorer — durable run-linked Evidence
  only: no Decision, no notification, no state change, never a cancellation.
- Mission `limits.timeout_seconds` is a compatibility name for a watchdog
  expectation. Crossing it may report that work is taking longer than expected,
  but elapsed time never terminates or fails the run.
- Oracle `timeout_seconds` is likewise an expected-duration compatibility
  value. Planning and review turns emit watchdog liveness/activity reports but
  run until an actual provider exit. Invalid or missing output is recorded as
  that one effort's failure; Agent OS does not silently issue a corrective turn.
- Automatic fix and continuation runs are off by default. A failed effort stays
  failed until the owner explicitly chooses another action; it is not silently
  repeated.
- User-facing proof is proportional to changed controls. Shared semantic,
  payload, state-vocabulary, action, consequence, or control changes retain
  `ui-surface-parity` across affected consumers. A surface-specific interaction
  change must inventory every added or materially changed control and prove its
  affected workflow with control → input/action → observed effect → resulting
  state, including applicable error or recovery behavior. Use representative
  breakpoints and keyboard, pointer, touch, screen-reader, or reduced-motion
  paths only where relevant to that control, surface, workflow, and risk.
  Record unexercised checks as explicit omissions or blockers; screenshots
  alone are not interaction proof. Copy-only or non-interactive styling changes
  need focused proof, not an unrelated control, surface, modality, breakpoint,
  or device matrix. Require deployed or physical-device proof only for a
  changed native/mobile surface, a device-specific defect, a release boundary,
  or stronger explicit repository policy; never label simulator or screenshot
  evidence as physical-device proof.
- Consumer UI uses the Work / Builds / Library model everywhere. Semantic
  changes to Work, the six Build states, result actions, Library provenance,
  or interruption policy move across desktop web, compact web/PWA, native
  iOS/iPad, and push together. Visual rollout follows the published sequence
  (web, iPhone, iPad Canvas) with explicit transitional proof; operator-only
  cockpit/TUI surfaces may retain raw lifecycle language. See
  `.claude/skills/ui-surface-parity/SKILL.md`.
- The fixed suite must be green. Gate duration is diagnostic only: elapsed time
  never changes the verdict or terminates the suite. Continuous deployment
  runs it once on exact merged `main` after any busy-work deferral clears; it
  is not duplicated by mission merge or GitHub CI.
- Docs-consistency is a mechanical gate (tests/test_docs_consistency.py):
  MCP/API surface changes REQUIRE matching doc-table updates, so missions
  touching agentos/mcp.py or server routes need docs/ + that test in
  writable_paths or they die on a path violation (bit C5 replay once).
- The self-serve merge-conflict recovery (PR #28) + revised-spec supersession
  loop handle most failures; operator worktree surgery is the LAST resort and
  counts against the unattended rate.
- The 2026-07 adversarial review under `corpus/reviews/2026-07-adversarial/`
  is historical evidence, not an improvement plan or backlog. Its findings
  describe the code and queue observed on 2026-07-19. Current code,
  invariants, and the live Idea graph supersede its implementation claims.
  Use it only to understand failure history; never requeue its AR items from
  Markdown.
- M3 shadow reviewer (introduced PR #65, non-binding) is RETIRED (2026-08-17):
  the live audition/creation machinery is gone, so no new shadow Review or
  promotion Decision can ever be raised. The scoreboard's shadow-precision
  panel still scores already-recorded shadow Reviews from before the
  retirement; it never accumulates new ones.
- GitHub Actions and Linux parity are not release authorities. The binding
  release proof is the direct exact-main Mac run in the dedicated candidate
  checkout; mission execution and verification remain Seatbelt-contained.
  GitHub hosts source and pull requests only. Cross-platform behavior may be
  tested when product demand justifies it, but it cannot delay the Mac product
  by default.

| Session guard hooks (burned prose rules, mechanized) | `.claude/settings.json` + `tools/hooks/session_guard.py` (2026-08-11): a PreToolUse Bash hook BLOCKS test runs aimed at the shared checkout `~/agent-os-v1` itself (worktrees and pristine clones stay unimpeded), BLOCKS raw `git push` to main (land via `fastlane landclean`/`landpr`), and WARNS on unsandboxed `unittest` invocations (the landing proof shape is `env -i … AGENTOS_STATE_ROOT=$(mktemp -d)`). Hooks take effect immediately in running sessions; harness/test commands must not carry trigger strings in the command text (write harnesses to files and execute them) |

## Multi-session coordination (2026-07-21)

Several Claude Code sessions work this repo concurrently (pipeline shepherd,
jamburgr compute setup, iOS MVP, ...). Rules that keep them from colliding:

- **One deployer.** serve restarts and `git pull` into `~/agent-os-v1` happen
  ONLY from the session currently holding shepherd duty. Everything the
  serve process runs (web assets, driver, brain) deploys atomically with a
  restart; an uncoordinated restart mid-verification is the #1 churn source.
  Deliberate exception, used twice on 2026-07-30: when serve is DEAD and the
  driver's own deferral blocks its respawn (the unbounded planning-jobs
  deferral deadlock), the shepherd may kill/start serve from the DEPLOYED
  checkout — never from a source checkout — and must hand back to the driver
  immediately; a bare spawn lacks the driver's env (no agent token), so it
  is a recovery bridge, not an operating state.
- **One merger.** PR merges go through the shepherd session. Other sessions
  deliver draft PRs and stop.
- **Attributed submissions.** Ideas/specs submitted outside the shepherd
  session carry a distinguishing actor (e.g. `claude-jamburgr`) so gating
  doesn't stall on provenance.
- **The graph is the coordination bus.** Missions/leases serialize file
  contention regardless of which session submits — trust it; never edit
  files under another mission's writable-path lease directly.
- **Anthropic quota awareness (standing, owner-reaffirmed 2026-07-30):**
  the weekly Claude cap is a real constraint. Sessions batch tool calls,
  avoid speculative sweeps, and delegate execution to pipeline missions on
  codex/grok/kimi wherever the work can be missionized; Claude stays in the
  engine rotation (owner ruling: login friction never removes an engine).
  The codex `execution_effort` passthrough (3105208) and the queued
  session-resumption mission (`7Z29AT`, ~6x reported output-token
  reduction on corrective runs) are the standing cost levers.
- **Envelope rule applies to every session:** ≤6 writable files, ≤1200 diff
  lines, one deliverable class per mission (empirical: merged median 4 files,
  churned median 8 — see the spec-authoring skill). Exception: move-only
  missions verified by the move-proof checker invert the envelope (files
  unbounded, novel lines capped) — see the spec-authoring skill's move-only
  section.

## This week's subsystems and invariants (updated 2026-08-26)

- **Adaptive routing program COMPLETE except one requeued flip**
  (owner-approved plan at
  `~/.claude/plans/review-this-and-propose-woolly-sunrise.md`; 11 of 12
  packages merged and deployed 2026-08-25/26): kimi/muse/grok adapters
  emit tokens/cost/effective-model on `run.usage` (567f8cb2); the rate
  card prices grok-4.6 (`estimated` basis) and claude by RECORDED model
  (bce7faa6); `resolve_routing` ranks each class on ONE shared basis —
  reported → imputed → tokens-per-merged-PR — with `usage-unmeasured` the
  only economics rejection (285218c8); scoreboard `routing_measurement`
  panel (b36da69d); every-5th-low-risk exploration to under-threshold
  engines (`routing.exploration_interval`, owner-approved); mission
  classes split 7 → 12 surface families incl. producible
  hardest-design/research (844b4912); fastlane defaults to auto-routing
  and refuses ineligible directed engines (d54a8f68); one-step escalation
  on real-failure successors (`winning_rule: escalation`); the
  engine-health re-route Decision door
  (`routing.reroute_decision_after_seconds`, fresh-approval semantics;
  gate-only proofs repaired by c71a046b — engine_capabilities takes a
  typed no-graph degradation for stub-built services); dead policy
  fields/doctrine demolished (e2be6378). OUTSTANDING: the slots-authority
  flip was REVERTED (d0a05975) after shipping with proof scoped to the
  posture module while TEN gate modules pin the old default — requeued as
  Idea `01M0YP7VXJCGB6QF27QR4H3W6X` carrying the flip WITH all ten
  consumers in one change. Success metric is the routing_measurement
  panel over the coming weeks, not shipped machinery. Recurring hazard
  (4x on 2026-08-25): missions whose contained lanes are hermetic-only
  can ship changes to gate-only modules unproven — name gate-only
  modules as executor-evidence proofs in the spec, or the deploy gate is
  the first proof.
- **Best-of-N execution** (`agentos/best_of_n.py`, 4dbe84c1): a mission
  with `execution_effort: high` or payload flag `best_of_n: true` runs
  up to 3 parallel candidates in isolated worktrees (`xhigh` is
  forward-compatibility in the sizing module only — the payload validator
  does not accept it yet), same approved engine/model, logprob
  grade-scorer selection against the success criteria, winner-only
  contained verification and binding review; scorer-unavailable falls back
  to ordinary single-candidate execution. The five-candidate widening
  applies to ANY mission with exactly one prior real candidate failure,
  hard-flagged or not. Its launch-week cancel/interrupted-supervisor
  regression was repaired same-day by 2961fbbb: cancel kills every
  candidate group, and a candidate whose supervisor is lost before any
  terminal outcome interrupts the WHOLE cohort to RECOVERY_REQUIRED
  (`cohort_interrupted`/`CohortInterrupted` in `agentos/best_of_n.py`;
  proofs in tests/test_best_of_n.py + tests/test_recovery.py) — the
  zero-valid-candidates ordinary-failure rule never fires on an
  interrupted cohort.
- **Observe-only trajectory prefix scores** (46dd3cdf): at the existing
  40%/75% RUNNING checkpoints, at most one grade-scorer attempt per (Run,
  threshold), recorded as durable Evidence; explicitly no Decision, no
  notification, no state change, no abort. Stage-2 (a Decision-raising
  door) is evidence-gated in the superseding Idea, never a mechanical
  abort.
- **Review model floor + one eligibility authority** (81b18c71): claude
  review transport defaults to claude-opus-5, codex to gpt-5.6-sol;
  `REVIEW_INELIGIBLE_ENGINES` in `agentos/mission.py` (grok, opencode,
  kimi, muse) is the single authority for validation, discovery, and the
  runtime chain; the recorded same-vendor last-resort tail was restored by
  2961fbbb (`same_vendor` tail in `agentos/service.py`) after the
  unification briefly dropped it.
- **Risk-selected review lenses** (`agentos/review_lenses.py`, 46c92fe9):
  six fixed lenses, deterministic selection from risk tier + changed
  surfaces, executor-contamination guard, binding-verdict-preserving
  combiner, evaluated against the reviewer-calibration golden set
  (`agentos/calibration.py` split-2, b1db59ae: readiness/reports/CLI/
  scoreboard all derive from one validated corpus + digest-bound reviewer
  config; unready states stay visibly unready).
- **Recovery-hint truthfulness** (1214fbeb): an explicit executor
  `Incomplete:` admission yields `recommended_action: null` with the
  admission reason (retry_pipeline replays the stored admission and can
  never succeed for this class); a retained candidate whose exact patch
  (`git patch-id --stable`, bounded 200-commit probe) matches a post-base
  origin/main commit reports the outcome as already delivered by that
  commit; inconclusive evidence changes nothing.
- **App icon authority**: the icon's `#6d7a66` connector is a named
  icon-specific authority row in `docs/design/DESIGN_SYSTEM.md`
  (owner-approved 2026-08-25); `tools/gen_ios_icon.py` parses that block
  and fails closed on drift — no hardcoded hex, pixels unchanged.
- **Backlog hygiene 2026-08-25**: the 37-idea market-gap program plus the
  routing-program Ideas were reviewed and requeued with normative
  correction sections and bare-ULID `## Dependencies` (prose entries can
  self-resolve via the unique-substring fallback in
  `agentos/brain_delegation.py` and permanently block Brain planning —
  mechanization Idea queued). Planning jobs die on a stale canonical
  checkout whenever main moves (three occurrences); self-refresh
  mechanization Idea queued.

## Prior week's subsystems (recorded 2026-08-24)

- **Binding review is scorer-derived and fail-closed** (landed via the
  scorer foundation + cutover pair, deployed b0d79eea). The reviewer
  transport receives ONE analysis prompt and supplies findings as
  evidence; Agent OS derives the approve/block verdict mechanically from
  continuous logprob-expectation scores over the twenty grade tokens A-T,
  with NaN/infinity rejection and a validated grade_value_map
  (`agentos/overseer.py` gate_verdict, `agentos/oracle/transport.py`
  GradeScorer). `<state-root>/review_scorer.json` (endpoint, model,
  credential_path to a 0600 single-line token, grade_token_ids) is the
  only way to configure it; absence is `ScorerUnavailable` and every
  review blocks with `overseer.review_scorer_unavailable` — never a silent
  fallback. The model-authored gate survives only as the explicit owner
  override `review.verdict_mode=model_authored` (79c611e6, for Claude-only
  setups whose API exposes no logprobs); default `scorer_derived`.
  Configured-but-invalid
  credentials fail at SERVICE CONSTRUCTION, never at review time. Tests
  exercising review inject `FakeGradeScorer` from `tests/support_scorer.py`
  (a flat module — `tests/support.py` must stay importable by literal
  path, so never create a `tests/support/` package).
- **Software Quality Bench** (`tools/software_eval.py`, plan authority
  `corpus/notes/2026-08-13-software-quality-bench-plan.md`): prepare +
  loopback broker, paired direct-vs-AgentOS execution arms with resume,
  hidden-test + blinded-Grok grading, immutable
  software_eval_experiment/cell/run Evidence in the production graph.
  Real dataset facts the fakes cannot teach: SWE-bench-Live/MultiLang has
  one split PER LANGUAGE (go/js/rust/ts/...), upstream field names
  (instance_id, problem_statement, patch, test_cmds, log_parser,
  FAIL_TO_PASS), and pass/fail is decided by parsing test logs, not by
  container exit codes. Qualification and the 96-cell pilot are OPERATOR
  actions on a Docker host (colima profile `sweqb`), never missions.
- **Dependencies between Ideas**: a `## Dependencies` section naming
  graph ids or WP labels gates Brain planning
  (`agentos/brain_delegation.py`). Evidence-retired prerequisites count
  as delivered; retired-without-evidence blocks with a named
  contradiction; three consecutive rejections raise one acknowledgeable
  `operator_brain.dependency_blocked` Decision.
- **Brain planning is durable**: the Brain submits `plan_queued_idea`
  jobs through the persistent planning_jobs queue (restart-reconciled),
  never synchronous service calls (`agentos/brain.py`).
- **Corrective replans anchor on surviving candidates**: after a
  binding-review block, `service.reply()` injects the retained candidate
  commit + findings + minimal-delta directive into the reply prompt
  (`oracle.reply` template v2). recovery_hint distinguishes substantive
  review blocks (replan) from infrastructure failures (retry_pipeline).
- **Testing discipline**: ALWAYS run suites under a fresh
  `AGENTOS_STATE_ROOT` sandbox — the live state root carries
  `workflow.mode=fast`, which silently skips verification/review in
  ad-hoc runs and produces phantom results in both directions. The deploy
  gate sandboxes every shard this way; while heavy host work runs
  (Docker qualification), gate shards can wedge from starvation and
  produce false 15-30-module reds that clear on re-gate.
- **Pinned pixel sources**: `agentos/brain.py` and
  `tools/verify_work_browser.py` are capture sources for the iOS
  simulator proofs; ANY change to them requires re-running the named
  XCUITests and rebinding `docs/design/ios-proof/current/manifest.json`
  in the SAME landing (procedure in the auto-memory). Missions cannot do
  this (no simulator in the sandbox) — it is operator work.

## Current-state notes for a fresh session

Read the auto-memory (`agent-os-v1-project-state`) for live state and open
problems before acting; trust files and the graph over any conversation
summary. Check `python3 tools/mcpcall.py doctor` and the missions list before
assuming anything about pipeline health; engine availability is guarded by
watched startup CLI canaries and cached health rather than a durable promise
that any provider is currently healthy (`agentos/engine_health.py`,
`agentos/service.py`, `agentos/doctor.py`).

- Owner-tunable gates, limits, timeouts, admission, delivery, and
  autonomy settings come from the typed registry and state-root override, not
  scattered constants. Inspect or change non-floor values through `/settings`;
  immutable safety floors remain visible but unwritable (`agentos/policy.py`,
  `agentos/server.py`, `docs/OPERATIONS.md` § Policy registry).
- Oracle planning may ask one bounded batch of up to five questions, accepts
  one owner answer, and must then propose; sufficiently specified work skips
  the interview (`agentos/oracle/planner.py`, `docs/AGENT_API.md` § Planning
  jobs). A failed execution, verification, or review effort stops; only an
  explicit owner recovery action can start further work (`agentos/service.py`,
  `docs/AGENT_API.md`).
- Same-repository work is optimistically admitted into isolated worktrees up
  to cap K by default; enforcement-layer overlaps and empty writable paths
  still serialize (`agentos/service.py`, `agentos/policy.py`). Merge-time base movement uses
  owner-invoked mechanical redelivery only when reviewed artifacts remain
  equivalent; Driver observation creates one exact choice and never repeats delivery work
  (`agentos/runner/worktrees.py`, `agentos/runner/deliver.py`,
  `agentos/service.py`, `docs/INVARIANTS.md`).
- GitHub secondary-limit observations pause affected observation/delivery
  stages durably. When the recorded capacity window ends, the watchdog opens
  one **Resume once / Keep paused** Decision; it never replays the GitHub action
  automatically (`agentos/runner/deliver.py`, `agentos/service.py`,
  `agentos/build_product.py`, `agentos/doctor.py`). Authenticated App webhooks and
  repository-scoped token
  minting have landed as a foundation (`agentos/github_app.py`,
  `agentos/server.py`, `docs/OPERATIONS.md`), but they have **not** replaced
  `gh` authentication, Driver polling, quota deferrals, delivery observation,
  or delivery itself.
- Successful missions have explicit merge and referenced-supersession exit
  doors; recurring housekeeping finalizes observed merges, reclaims eligible
  worktrees, withdraws stale decisions, and idempotently closes superseded PRs
  when policy and grant allow (`agentos/transitions.py`, `agentos/service.py`,
  `docs/OPERATIONS.md` § Supersession cleanup). `MERGED` is a canonical terminal
  state in `agentos/transitions.py` `FINAL_STATES`; `SUPERSEDED` remains an
  operator-facing ledger projection over referenced `CANCELLED` close-outs in
  `agentos/projections.py`. The permanent append-only pre-#330 legacy tail
  remains canonically `CANCELLED` with a merge Receipt and displays its
  canonical `CANCELLED` — `SUPERSEDED` only for referenced close-outs, never
  `MERGED`, because `agentos/projections.py` computes the merged flag as
  `state == "MERGED"` only (forensics 2026-08-09).
