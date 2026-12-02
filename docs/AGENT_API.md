# Agent API v1

## Protected acceptance checks

An owner can register a private, immutable set of black-box Python CLI checks.
The trusted harness compares exact output with owner-provided expectations;
candidate code never imports the checking code or receives the expected output.
This is opt-in and does not replace ordinary tests or the existing reviewer.

- `GET /api/agent/v1/protected-acceptance/suites` returns metadata only, never
  check inputs or expected outputs. The browser counterpart is under `/api/v1`.
- `POST /api/agent/v1/protected-acceptance/suites` requires an owner credential
  and current project-owner membership. Supply `checkout` (from Library's
  registered repository choices), `name`, the exact mission `outcome`,
  `authoritative_tests` (repository-relative paths), and `checks`. Each check
  has `id`, `argv: ["python3", "app.py", ...arguments]`, `expected_stdout`
  (including exact whitespace) and `expected_exit: 0`. The response includes
  `suite_id` and `digest`. Browser writes require CSRF; Agent API writes use the
  normal Idempotency-Key replay contract. Suites are immutable; register a new
  version and obtain fresh approval to change expectations.
- `POST /api/agent/v1/protected-acceptance/suites/{suite_id}/revoke` accepts an
  empty object and requires the same owner authority. Revocation blocks later
  approval, checks and delivery; retained results are not deleted.
- `GET /api/agent/v1/missions/{mission_id}/protected-acceptance` returns the bound
  suite, recorded head, per-check results, test-mutation obligations, and current
  binding availability. Missing or revoked protection is not a passing result.

Add `protected_acceptance: {"suite_id": "…", "digest": "sha256:…"}` to an
owner-authored `spec` submitted through the existing `/specs` API. This reference
is inside the complete Mission digest. Approval checks the private suite's
bytes, project, repository and exact outcome. Such a mission always takes the
guarded verification/review path, including a no-change result. The approval
specification and shared Build proof display disclose the protected requirement.

Initial qualification is for network-disabled candidate execution and an
independent macOS Seatbelt verification boundary. Inherited outer sandboxes and
machine-cell verification do not establish this private-file boundary and are
refused. A profile that would allow reading the suite directory is refused
before candidate execution. Other engines/placements are not automatically
certified by this feature. Suites are stored in a private per-project directory
under the host state root; graph records expose only metadata. Do not place the
private store inside a candidate repository.

The harness runs ordinary checks and protected checks separately. A wrong
expected result fails protection even if the process exits successfully. A
missing binding, invalid execution receipt or unavailable containment stays
unavailable. Named authoritative test changes add a digest-bound obligation to
the existing review criteria; an omitted cited confirmation blocks delivery.
Prospective merge paths rerun protection on the exact composed revision and
require review of any newly changed authoritative tests. Revocation is checked
again before the provider mutation. Results for an old candidate cannot be
reused as proof for a changed candidate.

`python3 -B tools/protected_acceptance_pilot.py --output <directory>` runs a
disposable PostgreSQL/Git/contained-verification/local-HTTP repair pilot. It
does not contact production or call a model provider. It retains rejected
weak-test and memorized-example results alongside the correct repair and exact
local release observation; it is not a public-hosting or model-speed benchmark.

This is the Agent API endpoint contract: bearer token authentication, planning
jobs, submit-spec requests, Missions, and Decisions. Agents use `/api/agent/v1`;
browser clients use the separate `/api/v1` surface.

Approval specifications and approval evidence packs expose `proof_requirements`
for each success criterion. These use the completion certificate's obligation
resolver: an explicitly authored proof type takes precedence; otherwise mapped
verification commands require command proof and unmapped criteria require
independent review. The executor receives the same checklist. Intent-trace rows
expose `proof_requirement` while work is underway as well as after completion.
Requirements are not evidence, and an executor's final message cannot mark them
passed.
The planner can author these obligations in its structured proposal. Its probe
JSON text is decoded before the Mission digest is computed; owner-authored
specs may continue to supply probe objects directly. Unknown or duplicate
criterion references and non-boolean required/advisory flags block approval
instead of silently changing the proof requirement.
Every required command-proof criterion must map to a configured verification
command. Approval refuses an unmapped command requirement; the read projection
also states when its command mapping is absent.

A browser criterion can declare an approved probe such as
`{"kind":"browser","target":"phone","path":"/","click":"#update","selector":"#result","text":"Updated"}`.
`click` is optional. The target must match a repository-local route declared in
`.agentos/visual-capture.json`. The existing contained Chromium runner performs
the click, requires the result to be visible, and compares its trimmed visible
text exactly. The candidate's capture manifest cannot supply criterion checks.
The observer uses isolated Python imports. Assertion results travel through its
harness-owned output stream, and captured files must match hashes from that
stream; candidate-written scratch results are not accepted as observations.
The execution host needs the `browser` package extra and its matching Playwright
Chromium headless shell. Missing setup remains unavailable proof.

The harness records a `criterion.browser_observed` event tied to the approved
Mission, Run, candidate commit, changed-file manifest, and approved probe.
Changed or dirty checkouts, mismatched results, and missing containment are
refused. Required false observations remain failed, and stale observations
cannot satisfy another candidate. The independent reviewer receives the
observation packet. In the guarded lane, failed or unavailable required browser
proof blocks before independent review; a reviewer cannot waive that result.
Fast-path delivery can collect the same observation at its
existing capture boundary; this does not invent an independent review.
Browser observation does not record personal owner acceptance. Device and owner
proof retain their existing owner-observation requirements; a phone-sized
browser viewport is not a physical-device observation.

Optional Mission `criterion_obligations` can require `required_proof_type: live`.
Proof requirements can also carry an explicit `stage` and `environment`:
`candidate` with `contained`, `browser`, or `review`; `pre_landing` with
`host`; `post_deploy` with `deployed`; or `owner_acceptance` with `owner`
or `device`. The proof type must match that placement. Later evidence remains
required for completion; candidate review does not claim it already exists.

Host command proof supplies an exact `command`, for example
`["python3","-B","-m","unittest","tests.test_planning_interview_host","-v"]`.
Only registered test modules and disposable native proof scripts are supported.
The existing prospective landing gate runs these with a disposable home and
state root, without ambient credentials. This is not an OS sandbox. Missing,
skipped, empty, failing or timed-out proof blocks landing. The completion
certificate accepts only the native gate receipt bound to this Mission, Run,
candidate, composed commit and exact required commands; executor claims cannot
substitute for it. Arbitrary shell commands and Python snippets are refused.
`landing_capabilities()` in `agentos/proof_stages.py` lists each host check
some landing host cannot run, the hosts that can, and why. When the landing
host cannot run a listed module and the merge gate can (Mac-pinned modules off
a Mac; `test_brain`, `test_brain_autopilot`, `test_fly_verify` and every test
module whose source starts Node.js (`node_test_modules()`) on the Linux core),
the merge gate runs it on the exact
composed commit and its receipt is the proof. Approval refuses a host proof no
landing host can run, such as a contained-verification proof off a Mac
(`CONTAINED_VERIFICATION_CHECKS`), and names the reason.
Plain `python` and `python3` select the qualified host release interpreter.
Permitted absolute interpreter paths are honored exactly, and the receipt
records the actual interpreter and worker arguments. Other paths are refused.

Each live requirement names an approved success criterion and a `probe`, for example
`{"kind":"http","method":"GET","path":"/api/v1/example","expect":{"status":200,"json_path":{"enabled":true}}}`.
Only loopback GET feature observations are supported. A status alone or the
readiness endpoint cannot prove a feature. Probes carry no credentials, follow
no redirects, and retain neither response bodies nor raw errors. Protected
endpoints therefore remain unavailable; this feature grants no new access.

The existing infrastructure watchdog rotates through at most eight registered
checks per tick. It checks only canonically merged Missions for its repository,
requires the merge commit to be an ancestor of the exact ready deployment, and
binds each feature response to its `X-AgentOS-Commit` header. Changed results
become append-only `live.probe` Events. A changed deployment invalidates prior
passes until rechecked. These are recorded observations, not a guarantee that
the feature stayed healthy between checks.

The shared completion certificate leaves these criteria unobserved before
deployment: `candidate_ready` can be true while `complete` remains false.
Only a matching passed live observation satisfies them. A failed feature
assertion is violated; missing identity or transport evidence stays unobserved.
There is no required failing baseline, automatic rollback, new release gate,
automatic Mission, or change to the meaning of historical Missions that lack
live obligations. Existing clients and reports consume the same certificate.
The scoreboard JSON (also printed by `agentos scoreboard`) adds `live_outcomes`:
required, verified and failed probe counts; merged-but-unobserved and
merged-live-failed Mission counts; and a nullable verified rate. This rate
describes recorded proof, not uptime. Historical Missions without live
obligations retain their existing classification.

Mission and Decision projections add typed `mission_ref` and `decision_ref`
objects shaped as `{id,type,label}` while retaining identifiers, graph payloads,
and `blocked_reason`. Mission list/history/detail and open decisions expose an
additive `admission` object: status/kind, provisional, repository position,
durable `entered_at`, nonnegative `wait_age_seconds`, reason, and `holder_ref`.
History results include `mission_ref`.

Admission kinds: `repo_capacity` (optimistic per-repo concurrency cap, AR-2 —
the default mode; K is `admission.max_concurrent_per_repo` in the policy
registry, default `3`, live-adjustable via `/settings` without a restart —
`AGENTOS_REPO_SLOTS` is a bootstrap-only override for one named repository,
not for the baseline), `writable_path_lease`
(protected enforcement prefixes or empty writable_paths; under
`AGENTOS_ADMISSION=pessimistic` any same-repo overlap), `engine_capacity`
(per-engine cap is `admission.engine_slots.<id>` in the policy registry,
default `1`; an engine with no such key gets zero capacity),
`engine_unhealthy`, and `repository_queue` (legacy head-of-line — blocking only
in pessimistic mode). A merged mission is closed out automatically
(`merge_finalized`): its canonical state becomes `MERGED` and its worktree is
reclaimed. Because the graph is append-only, missions merged before this
lifecycle transition was introduced remain canonically `CANCELLED` with a
merge Receipt; their `displayed_state` is `MERGED` (the Receipt outranks that
legacy state; see below).

Admission kind `engine_unhealthy` is primarily driven by the latest CLI
canary Event for that engine (kind `engine.canary`). Serve startup runs one
watched concurrent canary per configured `codex` / `claude` / `grok` /
`kimi` / `opencode` adapter (Hermes and unconfigured engines are skipped),
opens the `startup_canaries_ready` barrier only after every configured
engine has an actual terminal provider result, and only then calls
`service.reconcile()` followed by the existing explicit
`service.dispatch_queued()`. The barrier begins closed on `MissionService`
(vacuously open only when no canary-eligible engines are configured);
`reconcile()` itself refuses with `startup_canaries_not_ready` while the
barrier is closed so callers cannot bypass the serve gate. Reconciliation
can complete a run and dispatch via transition effects, so it must never
run against engines that still lack a terminal canary result. The resident driver also schedules at most one non-overlapping
refresh per engine when its latest result is ≥24 hours old, without
blocking the poll loop. A failed canary immediately parks with reason
`queued: engine <id> unhealthy (<sanitized canary error>)`; a later passing
canary releases the block automatically. When no canary result exists yet
(outside the startup-gated serve path), the previous fallback remains: three
consecutive recorded provider/transport/authentication/supervisor/spawn/
timeout failures park with `queued: engine <id> unhealthy (<fix command>)`,
and a later successful run or authenticated readiness probe releases that
episode. The kind retains normal repository position and queue age and has
no fabricated `holder_ref`; ordinary capacity, repository, and writable-path
blockers still apply after release. Canary Events store only engine,
pass/fail, nonnegative latency, observation time, and a bounded
secret-sanitized error — never raw stdout, credentials, or environment
values. Latest results are hydrated once into a per-graph cache so admission
and fleet projections do not rescan Event history on every request.

The Agent API is a raw JSON interface at `/api/agent/v1`. It is separate from
the browser cockpit API at `/api/v1`; none of the cockpit contracts or CSRF
rules are changed.

Creator-facing control is also available through authenticated twins:

- `GET /brain/status`, `GET /brain/thread`, and `POST /brain/message` expose
  the hot-configured Brain team. Every message names an explicit `agent_role`.
  `assistant` is the default interactive experience: it answers owner questions
  with `mode=message`, can inspect full planning/evidence records, and can hand
  a work request to Operator with `request_operator`. The handoff retains the
  original owner turn and is a suggestion, not new authority. `operator` owns
  the durable Goal Thread and accepts `/goal`, `/pause`, `/resume`, `/complete`,
  `/supersede`, `/delegate-approvals`, `/autopilot`, and `/repo` as explicit
  Goal Thread commands.
  Native Brain controls require an owner credential and owner membership in
  the resident Brain's project. Other callers receive `403 brain.owner_required`
  or `403 brain.repository_project_mismatch`; these are access failures, not
  an indication that the Brain is disabled.
  The Goal contract and fresh delegation workflow are detailed below. Grants
  are revalidated from graph facts before each effect and expire when the
  Goal pauses, completes, or is superseded. Resume is legal only from paused;
  completion is terminal, so continuing the same work
  requires a new assignment;
  Brain's sensed state includes `agentos_runtime`, the verified Agent OS
  process-startup commit and tree shared with readiness. This is separate
  from the target repository HEAD or deployment. Missing, dirty, or
  mismatched identity reports `exact: false` with no claimed runtime commit.
  A changed build is authoritative progress, so an active Goal gets a fresh
  model turn after restart even when its last blocker report was settled.
  Identity alone neither proves readiness nor authorizes or retries work.
  An Operator investigating an active Goal keeps the eight-read limit per
  turn. It can return `continue_investigation` with the next `sense`/`args`
  target; an unexecuted ninth sense has the same meaning. The controller
  records sanitized observations and a pending read, then resumes across
  yields or restart without an owner prompt. This is read work, not an
  operational action or a completed Goal. Repeated unchanged investigation
  waits for new facts; ordinary `report_only` still permits genuine waiting.
  A lost paged snapshot is explicitly refused and must be reopened at page
  zero. Current Goal, generation, read scope, and effect authority still apply.
  `{"mode":"follow_up"}` (or the operator-only `/follow-up …` shorthand)
  requires an active assignment and records an append-only follow-up. It is
  ready immediately when no assigned Build is active, otherwise Brain waits
  until every current Build settles. `{"mode":"steer"}` (or `/steer …`) records a
  distinct approach change at the same conservative safe boundary; it cannot
  mutate an approved Mission or expand authority, and any resulting
  operational proposal always requires a Decision. A steer may include
  `parent_turn_id` to branch explicitly from a prior Goal Thread message or
  proposal (the TUI shorthand is `/steer-from TURN_ID …`). The append-only
  activation occurs only after the safe boundary;
  `active_branch` then exposes the branch id, origin id, activation time,
  proposal digest, and observed state digest without rewriting the source
  turn or approved Mission. Status exposes `has_active_mission`,
  `queued_follow_up_count`, `queued_steer_count`, `open_decision_count`, and
  the bounded `first_open_decision` identity so clients never infer queue or
  owner-attention state from prose. The shared dashboard projects a real
  repository-scoped open Decision as `Needs you` for both Brain roles.
  `brain.autonomy` is a presentation preference and grants no authority.
  Operator proposals use the durable repository/action-class trust ledger;
  uncertain, ungraduated, and permanently privileged classes ask first.
  Assistant requests pass through Operator goal, scope, and authority checks.
  Both interactive and background turns can investigate with bounded read tools.
  Historical planning and review performance is available through `oracle_gap`
  when requested; routine observation does not rebuild that repository-wide report.
  `gate_diagnostics` reads release failures for an exact candidate commit with
  optional character-offset paging. The receipt must bind the repository and
  verdict digest. Older receipts expose their recorded summary and explain
  why detailed evidence is unavailable. This read cannot launch or retry a gate.
  `reconcile_planning` records native evidence for an exact job version; it never
  retries a provider, approves a plan, or starts execution. The authenticated
  API exposes the same operation at `POST /jobs/{id}/reconcile` with
  `expected_version`. The original job principal or an existing project owner
  may reconcile it; other project writers cannot. Native claim history binds
  the recovered publications. A fully recorded structured amendment blocked
  by readiness can be recovered as `PLANNING`, with its recorded blockers and
  controls; an incomplete or mismatched publication remains refused.
  Failed-attempt history remains intact. The roles
  use independent drivers and provider sessions, so an
  Operator turn cannot satisfy or contaminate an Assistant turn. Current
  Events are stamped with `brain_epoch` and `agent_role`; `thread.roles`
  separates the live Assistant and Operator streams, while `thread.previous`
  preserves older Brain activity as bounded read-only history.
- `GET /repos` lists canonical linked and safe graph-discovered repositories.
  Recognized Agent OS-managed paths and alternate checkouts whose live GitHub
  identity positively matches a linked repository are omitted as separate
  choices and appear under the owning row's additive `aliases` field. Work,
  Idea, and Backlog creation and repository-scoped Mission reads repair a
  submitted alias to that canonical root; unresolved managed paths return
  `400 repository.managed_alias_unresolved`.
  `GET /repos/github` lists repositories visible to the existing `gh`
  identity, and `POST /repos/link` starts a bounded clone/register job.
  `GET /repo-jobs/{id}` reports `queued`, `cloning`, `linked`, or `failed`.
  New clones land under `~/Agent OS Repositories/<owner>/<repo>`; an existing
  matching clone is registered and every other collision fails without
  overwriting files.
- Mission detail, evidence-pack, and replay responses include the same
  additive `outcome_receipt`. Its claim statuses are `confirmed`, `failed`,
  `not_recorded`, or `not_applicable`; merge never implies deployment or owner
  acceptance.

The browser product endpoint `GET /api/v1/builds/{mission_id}` expands that
same evidence into a consumer-facing Build detail projection. `specification`
always contains the canonical Mission outcome, included and excluded scope,
success criteria, writable paths, verification commands, network setting,
limits, approval digest, and planned base commit; it remains present after
approval and through every later Build state. During an open approval decision,
the same value is also exposed as `approval_specification`, with `complete` and
`problems` controlling whether approval is available.

`proof_spine` is ordered and presentation-ready: Requested outcome, Build
specification, Verification, Independent review, Delivery, Merge, Deploy, then
Unresolved risk. Each stage uses only `confirmed`, `failed`, `not_recorded`, or
`not_applicable`. Missing evidence remains an explicit `not_recorded` stage;
delivery or merge never implies verification, review, deployment, or safety.
The final stage combines recorded `unresolved_work`, `residual_risk`, blocked
or recovery guidance, and a plain list of missing verification, review, merge,
or deploy evidence. Delivered-change URLs are exposed where recorded
(symbol: `_proof_spine`), while
internal graph evidence references remain excluded from these primary consumer
fields. Raw lifecycle events remain available only in the disclosed
`operator` detail.

The browser-only read projection `GET /api/v1/cockpit/fleet` supplies the web
command center with engine health and capacity, slot-consuming running
missions, ordered delivery stages, autonomy, burn, and doctor state. Mission
engine attribution uses the canonical Mission node and an execution-mix
fallback; missing attribution is returned explicitly as `unknown`. For each
configured canary-eligible engine the fleet row’s `health` is canary-primary
(`available`, `unhealthy`, or `unobserved`) and, when a canary exists,
includes additive `canary_latency_ms`, `canary_observed_at`,
`canary_passed`, and (on failure) sanitized `canary_error` /
`canary_failure_kind`. Failed or unobserved configured canary engines are
never labelled `available`.

The browser-only cockpit refresh transport consists of
`GET /api/v1/cockpit/snapshot` and `GET /api/v1/cockpit/changes`; neither is
part of `/api/agent/v1`, MCP, or the native client contract. A snapshot returns
an opaque `cursor`, an `observed_at` timestamp, and independently observed
resources named `director`, `jobs`, `backlog`, `conversations`, `decisions`,
`missions`, `activity`, and `fleet`. Each resource contains `value`,
`observed_at`, `available`, `stale`, `error`, and
`bounds:{cap,truncated}`. Caps are respectively 25 director thread entries, 50
jobs, 100 queued Ideas, 50 planning conversations, 50 open decisions, 50
mission heads, 25 activity entries, and 20 compact Fleet findings. Collection
caps and truncation are response facts, not claims that the lifetime graph was
enumerated.

Resource reads are failure-isolated. A failed read retains its last successful
value and original observation time with `stale:true` and a bounded error. A
cold failure is explicit (`available:false`, `value:null`,
`observed_at:null`) rather than an empty successful collection. Mission detail,
conversation detail, streams, history, graph windows, doctor, scoreboard,
replay, and evidence remain separate demand-driven resources. In particular,
the snapshot and Fleet resource exclude full doctor output, lifetime usage,
skill candidates, process data, raw nodes, and live health probes. Fleet
findings are compact facts derived only from canonical graph presence, cached
engine capabilities, cached GitHub quota, and already-recorded host parking.

`GET /api/v1/cockpit/changes?cursor=<opaque>&wait=<seconds>` long-polls for at
most 25 seconds. It returns only `cursor`, `invalidated` entries (each a
resource name and observation timestamp), and `timed_out`. The cursor must be
treated as opaque. Its wait loop compares bounded current graph mutation and
planning-job state; it does not scan event or historical graph rows. A client
must obtain a new snapshot for invalidated values. The production cockpit
serializes snapshots, coalesces invalidations received during a refresh,
maintains one visible-page change wait, pauses both transports while hidden,
and uses a 90-second safety refresh. `/api/v1/doctor` and
`/api/v1/scoreboard` are fetched only through the guarded System-surface
diagnostic cycle.

Snapshot decision rows contain exactly `decision_id`, `kind`, `title`,
`why_now`, `options`, `option_effects`, `default`,
`consequence_if_ignored`, `mission_id`, `mission_goal`, `pr_number`, `pr_url`,
`created_at`, and `recovery_hint`. `recovery_hint` is always present: it is
`null` when no hint was recorded, otherwise exactly
`{recommended_action, reason}`, with `reason` capped at 240 characters.
`title` is capped at 160 characters, `why_now` at 200,
every `option_effects` value at 160, `default` at 120,
`consequence_if_ignored` at 160, and `mission_goal` at 120. Full evidence,
diagnostics, conflicts, changed files, gates, limits, rationale, full recovery payloads,
cost, routing, execution metadata, and raw payloads are excluded. The compact
row remains answerable. Opening its detail disclosure performs the browser-only
`GET /api/v1/decisions/{decision_id}` read; that route returns the authoritative
full projection only while the decision remains open, otherwise a
`404 decision_detail_unavailable`.

Snapshot backlog rows contain exactly `idea_id`, `text`, `status`,
`repository_root`, `tags`, and `created_at`; `text` is capped at 200
characters and `repository_root` at 120. Planning payloads, engine mixes, and
full repository objects are excluded. The complete encoded snapshot response
is capped at 96 KiB and is measured against the unchanged legacy read fan-out;
warm cache reads are independent of lifetime history.

The browser read projection `GET /api/v1/readiness` is the bounded deployment
health contract. It returns `200` only when the running process has an exact
clean-checkout Git commit and tree matching its expected deployment commit, the
current hot-reloaded effective policy values and all declared enforcement
semantics have a SHA-256 identity, the graph schema matches this build, and
startup canaries have completed with at least one configured execution-capable
engine healthy. A failed peer leaves `critical_dependencies.engine_canaries`
`"degraded"` without making the process globally unready; only missions
selecting that peer remain health-gated. A future or malformed graph schema is
rejected before Graph initialization can rewrite it.
Otherwise readiness returns the same compact payload with `503` and
`status:"not_ready"`.
The response includes `build`, `policy`, `state`, `critical_dependencies`,
`observed_at`, local `elapsed_ms`, `healthy_execution_engines`, and a compact
`engine_canaries` row for every configured canary engine. Each row names its
`readiness_source`. An `engine_canary` row carries its real provider-canary
state, pass boolean, observation time, latency, and sanitized failure. A
`fly_host_registry` row reports execution availability from the current scoped
registry and parking state, with `availability_state` and
`availability_observed_at`. Its provider `observed_at` and `latency_ms` are null;
`canary_observation` preserves the separate actual provider observation, which
remains unobserved/false when expired. Registry availability does not establish
fresh provider qualification. The legacy `healthy_execution_engines` name counts
execution-ready rows from these explicit sources and agrees with their presented
states. Missing, parked, or stale availability cannot qualify an engine. Rows
never include credentials, environment, stdout, or other probe artifacts. Readiness never
runs doctor, host probes, live canaries, or network checks. Graph-lock
acquisition is bounded; contention reports
`state.status:"busy"` instead of exceeding the 100 ms release SLO while
claiming ready. In a served process the graph schema and admission reads run
on a background tick (every 2.5 s), not on the request: the route serves the
latest snapshot and reports it under `probe` (`source`, `status`, `fresh`,
`observed_at`, `age_ms`, `max_age_ms`, `probe_ms`) with
`critical_dependencies.probe` `"fresh"` or `"stale"`. A snapshot older than
30 s no longer proves a live service, so the route answers `503` with
`probe.fresh:false`. Local candidate deployment proof independently derives the candidate
commit, tree, current policy identity, and supported graph schema, binds the
expected commit into the child environment, and requires every identity and
critical status to match before recording deployment. It also requires
well-formed, fresh `engine_canary` evidence whose explicit healthy count is positive and
matches the healthy rows, accepting partial health and rejecting missing,
malformed, or all-unhealthy capacity. A Fly registry row cannot satisfy that
provider-canary proof, even with a fresh-looking timestamp. The hosted core
readiness check retains its explicit Fly execution-availability contract.
Policy remains
hot-reloadable: readiness derives its current identity on each request, and a
deployment proof compares that identity with the same current state-root
policy rather than pinning steady-state health to a launch-time setting.

MCP clients can reach this same API through the stdio MCP server described in
[MCP.md](MCP.md); it is a pure transport over the routes below and holds no
authority of its own.

## Standing Goal contract and authorization

Send Goal commands to `POST /api/agent/v1/brain/message` with bearer-token
Agent API access, or use the authenticated cockpit, which sends browser
`POST /api/v1/brain/message` under the browser identity and CSRF rules.
Both handlers require a nonempty `message` and explicit `agent_role`;
use `"operator"` for these commands and `mode: "message"` (the default).
Read `GET /api/agent/v1/brain/status` for current per-role status and
`GET /api/agent/v1/brain/thread` for the Goal Thread. The `/brain/thread`
suffix also has browser twin `GET /api/v1/brain/thread`, alongside browser
`GET /api/v1/brain/status`; it is not a standalone unprefixed API route.
The thread returns the 60 newest entries per role; `limit` (1-500), `role`
(`assistant` or `operator`) and `before` (an entry id, for the page older than
it) page further back, and a bad value answers 400 `brain.thread_query_invalid`.
Status is reused for up to 5 s while neither the configuration nor the graph
changed.
Reading or submitting through the Agent API does not confer owner delegation
authority.

The resident Brain can use `browser_open`, `browser_observe`, `browser_page`
and `browser_close` senses to inspect the serving Work interface. Each
observation binds the active Goal, project, principal and serving commit.
Screenshot bytes enter supported model transports as image inputs; a path or
text description is not image evidence. Page text remains untrusted input.

`browser_act` admits a durable native Job for each gesture, including typing
and scrolling. The gesture names an observed control and the exact observation.
A stale control requires a fresh observation. Writes require an existing
authorized native intent; browser access adds no approval authority. Personal
acceptance, credentials, grants and settings do not become browser permissions.
Uncertain effects are reconciled from native history and are never replayed.

The browser uses an isolated profile and the actual serving handlers. It
receives no owner cookie or token, and cannot access arbitrary origins. This
proves the deployed handler and rendered interface, not the external proxy or
a physical phone. A qualified Chromium host with macOS containment is required;
an unavailable host is reported rather than replaced with an uncontained one.
The release proof uses disposable native state and scripted model responses.
Live model use and the complete request-to-result journey require separate
evidence from the deployed build.

The native Brain has one active repository. An owner can switch it with
`/repo <registered repository>` in Operator message mode. The caller must
own both the destination project and the original control project. The
resident identity must also own the destination. The old generation stops
before the service, graph, jobs and both roles bind to the destination.
Goals and approval grants stay in their original project. The assignment
is journaled and restored on service startup. Brain routes without an
explicit project select this active project; an explicit inactive project
is rejected. The owner's cockpit snapshot, change stream, and open
decisions list follow the active project too; an explicitly selected inactive project's snapshot
shows its Brain as inactive. Owner membership and credential authority are checked again
on every request, including cached contexts.

A statement can contain these exact headings, each at most once:

- `## Acceptance`: each nonblank line is one nonempty JSON argv array of
  nonempty strings without NULs. Do not put code fences inside this section or use shell
  command lines instead of arrays. Existing verification preflight applies;
  no-op, negated, GUI-launching, or blocked commands are invalid.
- `## Budget`: exactly one `derived_ideas N` line, where N is an integer
  from 0 through 20 (at most two decimal digits). This counts derived Ideas,
  not dollars or retry attempts.
- `## Derivation paths`: repository-relative file or directory prefixes,
  separated by commas or newlines. Absolute paths, `..` traversal, globs,
  backslashes, NULs, the repository root (`.`), and protected enforcement
  paths or prefixes reaching them are invalid. Use concrete narrow paths.

Omitting Acceptance or Derivation paths projects an empty list: no acceptance
checks are queued, and no derived work is permitted through empty paths.
Omitting Budget defaults to 0. A present but empty heading is invalid; remove
it to use the default. An unrecognized Markdown heading ends the current
section. Parsing grants no execution authority.

`standing_intent.scope.contract` projects `acceptance` (arrays of argv
strings), `derived_idea_budget` (integer), `derivation_paths` (strings), and
`findings` (objects with `code`, `line_number`, `line`, and `detail`). Findings
use `goal_contract.statement_invalid`, `goal_contract.duplicate_section`,
`goal_contract.empty_section`, `goal_contract.acceptance_invalid`,
`goal_contract.budget_invalid`, `goal_contract.path_invalid`, or
`goal_contract.enforcement_path`. Message validation rejects any findings as
`brain.goal_contract_invalid` before replacing the Goal; valid statements
project `findings: []`.

For example, first identify the existing documentation Idea in this repository.
Replace the illustrative Idea ID below with its actual graph ID. The complete
statement is everything after `/goal `; the outer documentation fence is not
part of the message:

```text
/goal Deliver documentation Idea 01M1W000000000000000000000 and repair evidence-backed documentation regressions within the paths below.
## Acceptance
["python3", "-m", "unittest", "tests.test_docs_consistency", "-v"]
## Budget
derived_ideas 2
## Derivation paths
docs/AGENT_API.md, docs/GLOSSARY.md, docs/OPERATIONS.md
```

Paste that message into the cockpit's Operator Goal Thread, or submit this
JSON body to the supported message route above, with the same ID substitution:

```json
{
  "agent_role": "operator",
  "mode": "message",
  "message": "/goal Deliver documentation Idea 01M1W000000000000000000000 and repair evidence-backed documentation regressions within the paths below.\n## Acceptance\n[\"python3\", \"-m\", \"unittest\", \"tests.test_docs_consistency\", \"-v\"]\n## Budget\nderived_ideas 2\n## Derivation paths\ndocs/AGENT_API.md, docs/GLOSSARY.md, docs/OPERATIONS.md"
}
```

Setting any Goal opens its delegation Decision (Delegate card) at once, and the
response carries `delegation_decision_id`. Goals naming exact Idea and/or Mission
IDs get exact scope. A plain-text Goal gets `goal_bound` scope, adding the
`submit_idea` class and covering only work the Brain binds to that Goal through
`operator_brain.goal_target_added`: its submitted Ideas, their planning and
planner answers, Missions planned from them, and budgeted retries. Unbound work,
another repository's work, and enforcement paths still ask. Sending
`/delegate-approvals` as an Operator message reuses that Decision or opens it for
an older Goal. Brian reviews that Decision and authorizes it in the cockpit.
Contract version remains **2**: fresh Decisions bind `goal_id`, `goal_digest`,
`repo_root`, `repository_identity`, `brain_epoch`, scope, and explicit
`action_classes`. Exact and repository grants keep their five classes:
`mission_approval`, `plan_queued`, `retry`, `planning_answer`, `derived_idea`, and `planning_retry`. A historical
version-2 grant retains its original classes; it does not acquire
`derived_idea` or `planning_retry` automatically. Requesting `/delegate-approvals` again creates a
fresh Decision when the recorded classes differ; an identical Decision is
reused. Authorize the fresh Decision, not the historical one.

Operator `plan_queued` accepts optional `execution_engine` and `review_engine`
controls. These selections are bound to the exact Idea revision and carried
into the durable planning request. Omitted values retain structured owner
`planning_controls` or explicit `engine_mix` pins when present; a conflicting
selection is refused. Existing engine qualification, coding model floors,
and reviewer separation still apply.

Operator `retry_planning` takes `job_id` and `expected_version`. It reuses the
native job's stored request and requires a settled failure, exact current
version, and association with the active Goal. An uncertain attempt must be
reconciled first. In-flight and permanently invalid jobs cannot be retried.
Newly issued Goal grants explicitly allow at most two planning retries per job
for that Goal. Retry accounting and the new attempt commit together and survive
restart. Old grants require a normal owner authorization for this new action.

A structured scope amendment can use the existing `plan_queued` grant when
it strictly reduces an unapproved draft's writable paths or resource limits.
The exact Conversation and Mission must still be current, `SPEC_READY`,
version zero, and covered by that Goal. Outcome, success criteria, proof
commands, phase choices and runtime permissions remain unchanged. Recorded
owner scope descriptions and all prior exclusions remain binding.

This records a native admission before the reply Job, then rechecks the
current grant, draft and Job lease before publishing the revised draft.
An existing pending amendment card can therefore resume without another
owner answer when these conditions hold. Expanded scope, changed execution
controls, already approved work and protected code still require their
ordinary authorization. A refused publication does not credit the old draft
as a new result.

A completed native planning Job can also bind an audited derived Idea's
draft to this planning grant. The exact source Idea and planning result
must belong to the same Goal. Its audited planning action must match the
immutable Job request and exact published Mission. Native journal order
must prove the planning decision and its authority existed before admission;
tags, direct Mission claims and later authorization links are not enough.
This permits a draft scope reduction and does not grant execution approval.
The original planning action may use delegated or graduated planning authority.
Graduation is reconstructed at its historical cutoff from the native trust
ledger and sufficient consecutive owner-backed credits; a copied trust count
does not authorize a reduction. The new reduction still needs the current
Goal planning grant.

Authorization requires exactly one Answer linked to the Decision, with
`choice: "authorize"`, matching approver and creator, and an owner channel
recorded by the route: `browser` from the cockpit, or `native` from the Agent
API when the bearer principal is one the owner marked as their own device on
the host (`agent-os principal owner <principal_id>`; `--clear` removes it).
An ordinary agent API token cannot self-authorize, even if its identity names
Brian: without the owner mark the route records no channel, and the caller
cannot supply one. A goal ratification card
(`operator_brain.goal_ratification`) is the owner's browser call only: an
owner-marked device that answers one through
`POST /api/agent/v1/decisions/{id}/answer` gets `403` with
`{"error":"decision.browser_only","detail":"…","answer_at":"the owner's browser"}`,
nothing is recorded, and the card stays open. An unmarked token answering any
owner-only card still gets the `decision.owner_channel_required` refusal.

For an existing Agent OS repair, the owner can send
`/delegate-maintenance <Mission ID> [<Mission ID> ...]` as an Operator
message. Its separate authorization card lists each named Mission's exact
paths and resource limits. After authorization, Operator can correct,
approve, run, retry with a recorded diagnosis, and land those Mission families
while the same Goal remains active. Corrective successors must retain their
family, repository, runtime authority, and approved path and resource bounds.
Protected code edits still require the guarded verification and review path.
Landing uses the existing exact-head delivery checks and release service.

A completed native corrective reply can establish family ancestry even when
its delivered predecessor remains retained. This requires the exact Job,
published Mission, request and audited maintenance action. A queued or
clarifying reply, an unlinked result, or model narration is insufficient.
Discovering this ancestry does not cancel a Build or write a supersession
edge. The original path, resource and runtime bounds still apply
(symbol: `agentos.brain_maintenance_lineage.ancestors`).

This grant can cover an already-pending routine action card; Operator checks
the current target before continuing, without another owner message. An
amendment changes only structured phase or scope controls. A substantive
correction still needs a following plain `reply` through the planner.
`/revoke-maintenance <Decision ID>` revokes the grant. Pausing, completing, or
superseding its Goal also stops its authority. Ordinary Goal grants do not
gain these permissions. Overrides, credentials, new access, destructive
actions, unrelated work, and personal acceptance remain excluded.

The `/autopilot` command is an alias in the delegation command grammar with
repository-specific behavior: it creates or reuses a tagged Goal covering
Ideas the authorizing owner queues in this repository, then requests its
repository grant. It does not preserve a custom exact-scope Goal when creating
that Goal; its built-in statement has budget 0 and no derivation paths.
A paused repository Goal must be resumed by the owner, and a rejected grant
causes a fresh Goal on the next `/autopilot`. Use `/delegate-approvals` for the
custom statement above. Neither command grants overrides or unrestricted
Decision answers, and protected files need the consent recorded on the card. A
repository (`/autopilot`) card also lets the Brain cancel Builds another Build
of the same Work replaced; one asked for in the autonomous decision mode
(`brain.decision_mode`, see OPERATIONS.md) also lets it land the goal's Builds
and retry their delivery, with the merge gate deciding every merge. Covered
planner clarifications and diagnosis-backed budgeted retries have their own
checks; delegation earns no trust credit or ratification.

The Operator assignment projection includes `derivable_evidence` (up to ten
eligible uncited rows with `id`, `kind`, `mission_id`, and `summary`) and
`derived_budget` with `limit`, `consumed`, and `remaining`. Consumed counts
audited derived submissions for the Goal across grants; remaining is clamped
to zero. If a successful submission cannot be audited, `unaccounted_actions`
lists its Event ID, remaining is zero, and fresh derivations refuse. Missing
audit evidence cannot refund the budget. Eligible evidence is a recorded failed Goal acceptance Event or
covered recovery-diagnosis Event, created after the owner authorization and
bound to this Goal or its covered Mission. Passed or unavailable acceptance
is not derivable evidence.

A derived `submit_idea` proposal carries one `target.evidence_id`, not an array.
Its text should state the fix, file, and regression test; cite that ID under
`## Evidence` and declare paths under `## Writable paths`. All declared paths
must stay within the Goal's derivation prefixes and outside enforcement paths,
and the submission must fit the remaining budget. Graph provenance retains
the evidence, Goal, grant/Answer binding, submitted Idea, and subsequent Mission
lineage; free-form claims cannot substitute for these facts.

For an existing Goal, the current protection inventory excludes each whole
protected derivation prefix. Its raw finding stays visible. Historical audits
and new derivations require exact Idea paths within the remaining permitted
prefixes and outside current protected paths. All grant, evidence, digest,
ordering, and budget bindings remain required. An unrelated excluded prefix
does not block the unchanged acceptance commands, which retain current
preflight and Goal/Mission/merge authorization. Every other contract finding
still blocks use. Creating or replacing a Goal requires no contract findings.
This preserves the original Goal and grants; it does not complete the Goal.

With an active authorized Operator Goal, `operator_brain.derived_budget_exhausted`
asks only when `remaining` is 0 **and** derivable evidence exists. It records
one escalation per Goal digest/evidence pair, reuses that record on later
turns, asks Brian to revise the Goal budget, and defaults safely to idle.
Revise through the supported `/goal` replacement or `/supersede` message
workflow, then request and authorize a fresh grant for that revision. There
is no separate Goal budget or acceptance endpoint.

Acceptance jobs bind canonical MERGED settlement to the exact recorded merge
SHA in a disposable checkout with contained, network-disabled verification.
`goal_acceptance` exposes the latest `passed`, `failed`, or `unavailable`
signal, or `not_recorded` when configured checks have no recorded result;
it is null when no checks are configured. Interrupted jobs retain their
request and require explicit retry. Checks neither complete the Goal nor
prove live model success; see the operations walkthrough for report details.

## Security and common protocol

Every request must pass the server's existing loopback/Tailscale identity
check. When a configured Tailscale login header is present it must equal the
server's configured identity. Direct loopback access remains accepted by that
check.

Create a named principal and send the token printed once by the command:

```sh
python3 -m agentos principal create automation-name --scope full
```

```text
Authorization: Bearer <principal token>
```

The operational principal table stores only a SHA-256 token digest, principal
id, scope, optional expiry, and create/rotate/revoke timestamps. `full`
principals may read and mutate; `read-only` principals may use GET routes but
receive `403 insufficient_scope` on POST. Manage the table with `agentos
principal create`, `agentos principal list`, `agentos principal rotate`, and
`agentos principal revoke`. Listing never returns a token or token hash.

`agentos principal rotate <principal_id>` replaces one principal's token,
printing the new raw token exactly once (the same shape as `create`'s
response); the previous token stops authenticating immediately. Principal id
and scope are unchanged. Omitting `--expires-at` preserves the principal's
current expiry; passing a timezone-qualified `--expires-at` replaces it.
Rotating an unknown or already-revoked principal fails with stable
`principal_not_found` or `principal_revoked` errors and replaces no
credential.

At server startup the existing `<state-root>/agent-token` credential is
enrolled once as full-scope principal `legacy-agent`. This migration keeps MCP,
TUI, and other existing clients working, but the single anonymous token model
is deprecated; new automation should use a named principal. Rotating or
revoking `legacy-agent` is not undone by later startups.

If no principal or legacy token exists, every Agent API route returns `503`
with `agent_api_disabled`. A missing, malformed, or unknown credential returns
`401 unauthorized`. Known expired and revoked credentials return `403
credential_expired` and `403 credential_revoked`, respectively. Identity
failure is evaluated first and returns `403 identity_required`. Authenticated
Agent API POSTs do not require the browser CSRF cookie or header. Cockpit POSTs
continue to require both.

For every mutating `/api/agent/v1` route, the authenticated principal id is the
recorded actor (including creator, approver, and transition provenance).
Top-level request-body `actor` fields are deprecated and discarded; they can
never override the authenticated identity. Browser `/api/v1` actor rules are
separate and unchanged.

Requests and responses use JSON. POST bodies must be JSON objects no larger
than 1,000,000 bytes. All command responses are the direct JSON result returned
by the named `MissionService` method.

Errors have this shape:

```json
{"error":"stable_machine_code","detail":"human-readable detail"}
```

Statuses and codes are: `400 invalid_request` for malformed bodies; `401
unauthorized`; `403 identity_required`, `credential_expired`,
`credential_revoked`, or `insufficient_scope`; `404 not_found` for routes or
graph objects that do not exist; `409 service_conflict` for rejected service
operations (also includes the original `service_code` field); `500
internal_error` for unexpected failures; and `503 agent_api_disabled`.

## Raw objects

A raw graph node has the exact shape:

```json
{
  "id":"ULID", "type":"Mission", "schema_version":1,
  "payload":{}, "provenance":{}, "digest":"content digest",
  "created_at":"ISO-8601 timestamp"
}
```

No payload or provenance fields are removed or humanized.

## GET routes

### Work product projection

The Work API projects the existing append-only graph. It does not
add a `Work` or `Build` node type.

`GET /api/v1/work?limit={n}` returns a bounded envelope. `limit` defaults to 50
and must be from 1 through 100:

```json
{
  "work": [{
    "work_id": "idea-01...",
    "title": "Improve the first run",
    "repository": {"root": "/repo", "slug": "repo"},
    "status": "note",
    "status_label": "Note",
    "updated_at": "2026-07-26T12:00:00Z",
    "source_ref": {"id": "01...", "kind": "idea"},
    "related_builds": [{
      "build_id": "build-01...",
      "title": "Improve the first run",
      "status": "building",
      "status_label": "Building"
    }]
  }],
  "pagination": {"limit": 50, "returned": 1, "total": 1, "truncated": false}
}
```

Stable `work_id` prefixes are `idea-`, `conversation-`, and `build-`.
For editable Idea-backed Work, canonical `status` remains `note` so handoff and
suggestion eligibility do not change, while `status_label` reflects the saved
primary view (`Note` or `Canvas`). A current Build still overrides both with
its six-state product status.
Idea-backed Work keeps the `idea-<root Idea id>` identity across every saved
revision and its later Conversation and Mission. `source_ref` binds the
projection to its current existing record. Product statuses are
`note`, `planning`, `building`, `needs_you`, `ready_to_review`, `finished`,
`couldnt_finish`, and `stopped`; `status_label` carries the canonical Work
product language.

`GET /api/v1/work/{work_id}` returns the same fields plus normalized Note
content:

```json
{"revision":{"id":"01…","digest":"…","number":2,"updated_at":"…"},
 "content":{"format":"note","sections":[
  {"heading":"What we’re working on","body":"…"},
  {"heading":"What’s happening","body":"…"},
  {"heading":"What must stay true","items":["…"]}
 ],"draft_question":"…","constraints":[],"accepted_suggestions":[],"references":[]},
 "suggestions":[],
 "handoff":{"eligible":true,"revision":{"id":"01…","digest":"…","number":2}}}
```

Unknown or type-mismatched IDs return
`404 {"error":"work.not_found","detail":"Work does not exist"}`. Invalid list
limits return `400 work.limit_invalid`. Both reads are graph-read-only.
`GET /api/agent/v1/work?limit={n}&cursor={opaque}` and
`GET /api/agent/v1/work/{work_id}` are the bearer-authenticated twins for
Agent API clients. They need no CSRF cookie or header and return the same
payloads, statuses, and error codes as the browser reads.
On PostgreSQL, a cold or evicted Work snapshot returns `503 work_refresh_pending`
while it is prepared in the background. Retry the same request and cursor.
Unrelated graph history does not invalidate Work membership. Selected mission
details and access permissions are read afresh.
Suggestions are bounded, deterministic projections of real prior Mission
evidence. Every suggestion carries an exact source node id and digest.

### Visual history product API

`GET /api/v1/work/{work_id}/visual-versions` returns the bounded append-only
Visual History projection used by Canvas. It never synthesizes Versions from
chat text. The latest 200 `Evidence` nodes whose payload carries
`kind: "visual_version"` are returned oldest to newest with stable number,
status flags, preview reference, exact source/view/runtime facts, replay
strength, attribution basis, and legal actions. The envelope also identifies
the current owner-designated Known Good Version and whether older Versions are
truncated:

```json
{
  "contract_version": 1,
  "mode": "live",
  "work": {"id":"idea-01…","title":"…","repository":{"root":"/repo"}},
  "versions": [{
    "id":"01…","number":12,"label":"Version 12",
    "is_current":false,"is_known_good":true,"was_restored":false,
    "preview":{"digest":"sha256:…","mime_type":"image/png",
               "url":"/api/v1/visual-artifacts/sha256:…"},
    "source":{"repository_root":"/repo","commit":"40-hex",
              "paths":["agentos/web/work.js"]},
    "replay":{"key":"runtime_replayable","rank":3,
              "label":"Runtime-replayable","reason":"…"},
    "attribution":{"basis":"exact","summary":"…","steps":[]},
    "actions":{"compare":true,"mark_known_good":false,
               "restore":true,"why":true}
  }],
  "selected_version_id":"01…",
  "known_good_version_id":"01…",
  "pagination":{"limit":200,"returned":1,"total":1,"has_more":false}
}
```

Replay strengths are ordered `visual_reference`, `code_restorable`,
`runtime_replayable`, and `visually_reproduced`. They are computed from
recorded evidence rather than accepted as a caller claim. Attribution bases
are `exact`, `associated`, `possible`, and `unknown`; model prose cannot
upgrade them. Missing preview bytes produce a visible degraded projection and
do not erase source or lineage facts.

`GET /api/v1/visual-artifacts/{sha256_digest}` dereferences immutable PNG,
JPEG, or WebP preview bytes from the private content-addressed state-root
store. The response is identity-gated and cacheable by digest. Unknown bytes
return `404 visual_history.artifact_not_found`; digest mismatch or an unknown
file type returns `503 visual_history.artifact_corrupt`.

### Builds product API

`GET /api/v1/builds?limit={n}&cursor={opaque}` returns a bounded product
envelope. Pass `pagination.next_cursor` unchanged to retrieve the next page:

```json
{"builds":[{"id":"01…","title":"Improve the first run","repository":{"slug":"acme/app","root":"/repo"},"state":"Building","state_detail":"Agent OS is moving this Build forward.","needs_you":false,"updated_at":"2026-07-26T12:00:00Z","source_work_id":null}],"pagination":{"limit":50,"returned":1,"total":1,"has_more":false,"next_cursor":null,"truncated":false}}
```

The six and only six product states are `Building`, `Needs you`,
`Ready to review`, `Finished`, `Couldn’t finish`, and `Stopped`.
`GET /api/v1/builds/{mission_id}` adds `goal`, `source_work`,
`current_action`, `result_action`, `chronology`, `proof`, `recovery`,
`stage_progress`, and `operator`. It also adds `intent_trace`, a derived
read-side projection that connects the accepted Mission criteria to the
recorded intent source, affected files, verification, independent review, and
outcome evidence.
`intent_trace.version=2` uses the canonical completion certificate. Its status
is `complete`, `incomplete`, or `superseded`. Each criterion names its proof
type and classification: verified, review-supported, owner-observed, unobserved,
violated, or invalidated. Failed binding review blocks completion. Missing
required evidence carries an explanation in `missing_links`; optional evidence
and absent optional owner confirmation do not prevent required proof completing.
`source_refs` use the approved Work revision, and `criterion_evidence_refs` link
to immutable proof. `affected` reads the digest-validated manifest for that exact
candidate; `status=recorded` with an empty file list means no files changed.
Delivery and owner confirmation appear separately in `delivery` and
`owner_acceptance`. The projection is read-only and does not replace approval.

`POST /api/agent/v1/missions/{id}/accept-result` (MCP `accept_result`) and the
CSRF-protected browser twin `POST /api/v1/missions/{id}/accept-result` take
`{"result_digest":"…"}` from `intent_trace.owner_acceptance`. They record an
explicit personal confirmation of a current MERGED or ALREADY_SATISFIED result.
Agent API callers must have an owner-marked principal with owner project access;
body identity fields grant no authority. The event records authenticated actor,
Mission digest, Run, and candidate binding atomically. Repeated confirmation
returns the same event. A stale digest returns `acceptance.result_changed`;
non-owners receive `acceptance.owner_required`, and unfinished results receive
`acceptance.ineligible`. The response is `{event_id, already_recorded}`.
This action does not merge, deploy, approve execution, or fabricate device/browser
proof. Explicit owner-proof criteria can consume the recorded confirmation.

Finished is a lifecycle label, not a claim that every requested behavior has
current proof. Build and Work detail explain outstanding required criterion
evidence from the completion certificate. The Build risk section cannot claim
an all-clear while that evidence is missing, stale, or failed. Mission-level
verification and Library proof levels use the same candidate identity as the
certificate, so an earlier candidate's passing tests cannot verify a newer one.

For a finished result with missing required proof or a missing deployment receipt,
`intent_trace.verification_followup`
contains a label, description, repository root, and Work-note text. Web and native
clients offer **Create verification follow-up** through the existing Work-create
API. It creates a note for normal planning and approval; it does not execute,
change old criteria, or overwrite historical proof. The note identifies the
original Build, candidate, missing criteria, and required proof types. A later
successful check of current code does not retroactively verify the old candidate.
`current_action` is non-null only when an unanswered durable Decision targets
the Build. `result_action` is the separate, non-mutating
`open_delivered_change` action for a `Ready to review` Build only when delivery
and due-now proof are confirmed; it does not set `needs_you` or change lifecycle
state. `stage_progress` is display-only current-stage elapsed time plus
historical p50/p90 for the same `(stage, engine, risk_tier)` bucket, computed
from a bounded window of the last N terminal missions in the same repository
(never a deadline or verdict input). Shape when the mission is in an active
pipeline state and the bucket has samples:

```json
{
  "stage": "RUNNING",
  "elapsed_seconds": 120,
  "historical": {
    "sample_size": 12,
    "p50_seconds": 90.0,
    "p90_seconds": 240.0
  }
}
```

`stage_progress` is `null` when the mission is not in an active pipeline state
or the historical bucket has zero samples. Raw lifecycle state, event payloads,
and the operational story are contained under `operator`; chronology uses
product language. Unknown Builds return `404 build.not_found`; invalid limits
or cursors return `400 build.limit_invalid`.
`GET /api/agent/v1/builds?limit={n}&cursor={opaque}` and
`GET /api/agent/v1/builds/{mission_id}` are the bearer-authenticated twins for
Agent API clients. They need no CSRF cookie or header and return the same
payloads, statuses, and error codes as the browser reads.

`GET /api/agent/v1/search?q={text}&repository={root}&state={state}&type={type}&offset={n}&limit={n}&selected={id}`
is the bearer-authenticated search over Work, Builds and Library
(`agentos/findability_http.py`). It returns the matching items with their
group, state and freshness, plus a coverage list naming any source that could
not be scanned (the Library reports `unavailable` when its configuration
cannot be read, and Work and Builds still answer). A malformed parameter
returns `400` with the product error code.

### Agent-assisted Library review

Browser routes use `/api/v1/library`; Agent API counterparts use
`/api/agent/v1/library` with existing bearer identity, project selection and
request replay. Agent routes expose material list/read and the following jobs:

`GET /api/agent/v1/library/materials` lists or searches authorized materials.
`GET /api/agent/v1/library/materials/{id}?digest={digest}` reads an exact version.
`GET /api/agent/v1/library/materials/{id}/agent-review` reads review-job state.
`POST /api/agent/v1/library/materials/{id}/agent-review` starts a bounded review.
`POST /api/agent/v1/library/materials/{id}/agent-review/cancel` cancels one.

- `GET /materials/{id}/agent-review?scope={id}&job_id={optional}` returns the
  latest or exact retained job, scope IDs, registered repository choices, and
  provider availability. It does not enqueue a job or save an assessment.
- `POST /materials/{id}/agent-review` accepts exactly `request_id` (UUID),
  `source_key`, `source_digest`, `scope_id`, and an opaque registered `checkout`.
  An owner or writer may request a review. Exact request replay returns the same
  job; changed inputs under that request ID are refused. One active Library
  review per project prevents accidental parallel provider calls.
- `POST /materials/{id}/agent-review/cancel` accepts `scope_id` and `job_id`.
  It fences late results. The input-only provider checks its lease/authority
  during the call and stops when cancellation or revocation is observed.

The native job ledger stores accepted inputs, attempts and results. The review
uses the configured Claude subscription transport with tools, MCP, skills and
session persistence disabled in a disposable working directory. It receives
only a retained source scope, bounded committed repository excerpts, and scoped
work metadata. The bundle records the repository commit, inspected paths,
source digest, excerpt limits, and unavailable evidence. It is a review aid,
not a complete repository audit. A disappeared provider or expired worker
remains visibly incomplete; an explicit new review request can retry. No
automatic provider retry manufactures a completion verdict.

The result contains an agent-authored proposal, validated evidence IDs,
remaining scope, uncertainty and optional related-work suggestions. It never
writes a human review or creates an Idea. In the browser, Use proposal opens
the editable owner review. Its existing Save review command can include
`proposal_job_id`; the server verifies the job, material, scope, source and
completed result, and preserves agent provenance alongside the actual saving
owner. Explicit changed-source reconciliation uses `proposal_reconciled: true`
and retains the original proposal's source digest. The existing revision and
source checks still apply. Backlog promotion remains a separate owner action.

New agent-review proposals also contain `draft`: `fields` keyed exactly by
`title`, `outcome`, `success_criteria`, `included_scope`, `excluded_scope`,
`constraints`, and `dependencies`; `sources`, a list of `{field, evidence_ids}`;
and `unknowns`, up to 12 explicit unresolved questions. Every non-empty field
must cite IDs in the retained evidence bundle. Title is limited to 300 characters
and the other fields to 10,000 each. A Worth pursuing proposal must fill title,
outcome and success criteria. Unsupported details stay empty with explicit
unknowns. Retained older review results without `draft` remain readable and valid.

Saved proposals also bind the specific implementation files and work records
they cite. Reads report `evidence_freshness` as `current`, `changed`, or
`unavailable`, with affected citations. Cited files are compared with the current
committed Git blobs in an authorized registered checkout. Unrelated commits do
not stale unchanged cited files; this check does not inspect uncommitted edits.
Work record versions and cited Build status are checked separately. Saving an
agent-assisted review or promoting its draft requires current cited evidence;
otherwise the server returns `409 library.review_evidence_changed` or
`409 library.review_evidence_unavailable`. A new agent review supplies fresh
evidence. Existing proposals, human edits and review history remain retained.

### Retained Library sources and imports

The following Agent API routes have browser counterparts with the same suffix
under `/api/v1/library`. Reads use current project membership and source grants.
Writes require the owner identity and project-owner membership. Browser writes
use the existing CSRF checks; Agent API writes use `Idempotency-Key` replay.
None of these commands creates backlog work or grants execution authority.

| Route | Result or request |
| --- | --- |
| `GET /api/agent/v1/library/sources` | Current source coverage, registered repository choices, import capability and byte limits. |
| `GET /api/agent/v1/library/materials/{id}/history` | Retained versions and authorized saved review snapshots. |
| `GET /api/agent/v1/library/materials/{id}/original?digest={digest}` | Exact available original as an attachment. |
| `GET /api/agent/v1/library/imports/{id}` | Owner upload status and received chunk indexes. |
| `GET /api/agent/v1/library/sections` | Optional `q`, `include` (`superseded` or `all`) and `offset`; exact source sections with path, heading, freshness and superseded status. |
| `GET /api/agent/v1/library/sections/{id}` | One exact section with its current digest. |
| `POST /api/agent/v1/library/sources/refresh` | Optional `request_id`; capture or resume a bounded page of approved sources and recover review snapshots. |
| `POST /api/agent/v1/library/sources/snapshot` | `request_id`, registered `checkout`, `ref`, and `name`; resolve the Git ref to an immutable commit and capture it. |
| `POST /api/agent/v1/library/sources/record` | `request_id` and `record_id`; retain a visible Idea, Conversation, Decision or Memory record snapshot. |
| `POST /api/agent/v1/library/sources/{id}/remove` | Empty object; revoke a registered snapshot source without deleting its retained history. |
| `POST /api/agent/v1/library/sections/attach` | `request_id`, `section_id`, current `digest`, `target` Idea, Conversation or Mission ID, optional `note`; append a cited section reference to that Work. |
| `POST /api/agent/v1/library/imports/begin` | `request_id`, basename `name`, byte `size`, and SHA-256 `digest`. |
| `POST /api/agent/v1/library/imports/chunk` | `upload_id`, zero-based `index`, and `data_base64`. |
| `POST /api/agent/v1/library/imports/complete` | `upload_id`; check all chunks and full digest before retaining the material. |
| `POST /api/agent/v1/library/imports/cancel` | `upload_id`; close an unfinished upload. |

Imports accept originals up to 16 MiB in 256 KiB chunks; only the final chunk
may be shorter. The original is stored in the private content-addressed blob
store and referenced by append-only project evidence. Retries recover the same
upload and material. Reusing a request or chunk identity with different content
is rejected. Original downloads use `application/octet-stream`, attachment
disposition, `nosniff`, and `Cache-Control: no-store`. Active source content is
never rendered as an application page.

Markdown and UTF-8 text receive bounded text previews. PDFs, images and other
download-only documents expose their extraction limits; incomplete extraction
does not qualify as a fully reviewable text source. The current adapters retain
PDF and image bytes without OCR or PDF text extraction. Explicit imports can
still receive an owner-written whole-document review after the owner downloads
and inspects the exact original. The existing browser review request then
includes strict boolean `original_reviewed: true`; the server verifies original
bytes against the source digest and records `review_basis: original`. This
does not enable agent text review, apply to snapshot-only recovered text, or
accept an agent proposal for an unextracted source. Text reviews retain
`review_basis: text`. Explicit imports can
retain unsupported formats; automatic folder scans disclose skipped formats.

Capture preserves the first material identity and adds compatible same-grant
aliases for unambiguous exact copies or renames. Independently reviewed copies
are not collapsed. Diverging copies retain separate identities. Captured source
versions remain readable when a file changes or disappears, but current source
revocation or project access removal hides those retained versions. The original
file condition is reported separately from the retained content. Reads never
capture or mutate graph history.

Git snapshots are restricted to registered project checkouts and pin the
resolved commit, so later branch movement does not alter the captured content.
Removing a snapshot revokes its source access; it does not delete evidence.
Historical whole-document reviews can restore their saved text with
`snapshot_only: true` and partial-extraction disclosure. Such text may omit
original front matter and is never offered as an exact original download.
Section-only reviews remain section snapshots in history and are not presented
as complete recovered documents.

### Library Knowledge product API

The browser Library opens Materials at `#/library`. Existing Knowledge and
accepted Visuals remain at `#/library/knowledge`; the Knowledge payload below
and native clients retain their existing contract.

Browser-authenticated `GET /api/v1/library/materials` lists approved live and
retained materials. Parameters are `q` (at most 300 characters), `source` (configured ID),
`category`, `state`, `work`, `collection`, and `offset`. `state` accepts a review
disposition, `not_reviewed`, `partly_reviewed`, or `needs_recheck`. `work` accepts
`prepared`, `promoted`, `linked`, or `unlinked`. Pages contain at most 40 rows and return
`materials`, `sources` coverage, `collections`, `total`, and `next_offset`. The list searches
titles, source text, latest saved review notes, and Idea draft fields with FTS5,
then supplies a matched excerpt. Type is a
directory/configuration classification, not a review or backlog state.

`GET /api/v1/library/materials/{id}?digest={digest}` reads that exact source
version. `raw=1` returns plain text. Opaque IDs are resolved only through the
current authorized catalog: callers cannot supply filesystem paths. Captured
versions can be read after an original changes or disappears. An uncaptured
changed digest returns `409 library.source_changed`; unavailable content or a
revoked source returns `404 library.source_unavailable`. Reads append no graph
records and never queue or approve work. Agent API material list/read routes
are described above; native clients retain their separate existing contract.

### Library capture continuation and organization

`POST /library/sources/refresh` accepts optional UUID `request_id`. Each call
captures a bounded page per pending source (64 MiB originals, 5,000 entries).
The next distinct request resumes saved progress. Retrying an ID returns its
original receipt. A completed scan starts a fresh pass on the next request.
Source configuration changes reset that source's continuation; revoked sources
cannot be resumed. Coverage reports `remaining`, `next_after`, `observed_at`,
`last_complete_at`, cumulative examined/captured/excluded counts, and explicit
unavailability. Files added before a saved cursor are picked up on the next
full pass. Reads remain bounded and never advance capture. Retained entries
outside a read page report `original_status: not_checked`; opening one checks
that exact path before calling its original changed or unavailable.

The following routes exist under both `/api/v1/library` and
`/api/agent/v1/library`. Browser mutations require CSRF. Mutations require both
an owner credential and current native project-owner membership.

- `GET /api/agent/v1/library/organization`: authorized collections, principal/project namespace,
  and edit capability.
- `POST /api/agent/v1/library/collections`: `{request_id,id,base_revision,name,members,archived}`.
  IDs are UUIDs; a new collection has null `base_revision`. Each member contains
  `id`, `source_id`, and `source_key`. Saves are atomic, retry-safe revisions;
  stale revisions return `409 library.collection_changed`. Archiving preserves
  all materials and graph history. Revoked sources disappear from membership
  reads and cannot be saved as new members.
- `POST /api/agent/v1/library/candidates`: `{request_id,title,note,sources}` creates retained source
  evidence, an owner assessment, and an editable Idea draft. Each of 1–12 sources
  contains `{id,digest,scope_id,excerpt}`. An empty excerpt includes the selected
  section. Nonempty excerpts must match that section exactly. Download-only
  originals require strict `original_reviewed: true` and whole-document scope.
  Included text is limited to 200 KB. Derived Ideas remain separate even when
  their wording matches. No backlog Idea, Build, or execution authority is created.
- `POST /api/agent/v1/library/candidates/recheck`: `{request_id,id,digest}` refreshes cited sections
  into a new retained version. Old reviews and operator draft edits remain intact.
  Changed exact passages or unextracted originals require explicit reinspection.
  Changed evidence blocks acceptance, attachment, and promotion until reconciled.
- `GET /api/agent/v1/library/work-references?target={record_id}`: source links attached to visible
  work, subject to current source-project membership and source access.

The existing `idea-draft/link-existing` confirmation now accepts Idea, Work,
and Build records. It appends a source-reference receipt without editing the
target's scope or starting execution. Backlog promotion retains its separate
owner confirmation, current-evidence checks, and automation preview.

An operator configures owner-only `<state-root>/library-sources.json`:

```json
{"version": 1, "projects": {"<workspace-uuid>/<project-uuid>": [
  {"id": "repo", "name": "Repository", "root": "/approved/repository", "mode": "tracked"},
  {"id": "drafts", "name": "Local drafts", "root": "/approved/drafts", "mode": "folder"}
]}}
```

Native deployments key sources by the authenticated workspace and selected
project; disposable/legacy local services use key `local`. An absent key
exposes no configured filesystem roots. Native imports and separately registered
snapshot sources remain scoped to their project. Config files must be owned by the service user with no
group/other permissions (for example mode 0600). Invalid configuration is a
503, not an empty successful library. Configuration is reread per request.
The owner source operations above register snapshots only within existing
checkout authority. Review writes are separate from source reads and never edit source files.

`tracked` and `worktree` select supported Git-tracked files in `corpus/` and `docs/`.
`folder` selects supported documents recursively in that explicitly approved folder, excluding
hidden entries and symlink traversal. Source roots must be real directories.
Optional `category` sets one of Plan/Research/Review/Note/Design/Document for
that source. The catalog reports unavailable sources, skipped unreadable,
nonregular, symlinked or over-16-MiB originals, and partial/unsupported extraction.
Text previews stop at 512 KiB. The catalog stops at 5,000 material entries or
32 MiB of original bytes and reports incomplete coverage. Source freshness is rechecked on every read;
the catalog does not change automatic corpus/model-context eligibility.

For a read-only local review using real source files and disposable graph
state, use `python3 -B tools/preview_library.py --sources /private/config.json`.
This serves production assets/routes on loopback and refuses all POSTs. The
config for this preview uses `projects.local`. It is not a live deployment.

#### Operator reviews

`#/library?view=review` shows materials without a current whole-document review,
or with a saved scope whose source version changed. `review=1` applies the same
filter to the materials listing before pagination. A section review leaves its
parent material partly reviewed; it does not clear other scope.

`GET /api/v1/library/materials/{id}/reviews?scope={scope-id}` returns the current
source digest, whole-document and heading-section scopes, the saved review for
the selected scope, reviewed-section summaries, and the latest twenty review
versions. Removed/renamed sections retain their saved review and snapshot; they
are not silently retargeted. A source removed from the configured catalog makes
its review snapshots unavailable through these routes. Project, owner, and
source identity isolate browser draft namespaces.

`POST /api/v1/library/materials/{id}/reviews` requires the authenticated browser
owner and the existing CSRF cookie/header check. Its body contains:

```json
{
  "request_id": "<UUID generated once per save attempt>",
  "source_key": "<source grant identity returned with the material>",
  "source_digest": "<exact observed source digest>",
  "scope_id": "document",
  "base_review_id": null,
  "disposition": "worth_pursuing",
  "note": "What remains, and why.",
  "links": [{"id": "<authorized graph node ID>", "relation": "overlap"}]
}
```

Disposition is `worth_pursuing`, `deferred`, `already_covered`, `superseded`, or
`not_pursuing`. A note is required; it should explain the evidence for Already
covered or Superseded. Existing-work links remain optional. This is an operator
assessment, not a completion certificate. Relations are `reference`, `overlap`,
and `same_scope`. Link IDs
must resolve to an Idea, Conversation (Work), or Mission (Build) in the current
authorized graph project. Labels and reviewer identity are resolved by the
server, never accepted as caller authority.

The write appends an Evidence node of kind `library.review` and schema
`agentos.library-review.v1`, containing the reviewed scope snapshot, exact
source version, assessment, links, authenticated reviewer, and timestamp. A
revision supersedes the prior review without deleting history. The native
workspace transaction serializes the base-review comparison and append.

Repeating a request UUID with the identical actor/material/body returns the
original review even after a source change. Reusing it for a different request
returns `409 library.request_conflict`. A new save against changed source or
review state returns `409 library.source_changed` or `library.review_changed`.
No review write creates an Idea, changes a linked record, wakes the Brain,
approves work, or starts execution.

`GET /api/v1/library/links?q={title-or-id}&kind={Idea|Work|Build}&cursor={cursor}`
searches a bounded page of current-project graph metadata. A non-null
`next_cursor` allows searching older records; a page with no matches is not a
claim that no match exists anywhere. Superseded record identity remains visible.
No full Mission body is decoded merely to list a title.

The browser retains an unsaved draft on the current device, separately from a
saved review. Failed/uncertain saves retain the same request UUID until edited;
a confirmed response or matching saved receipt clears the draft. Changed source
or concurrent review state requires explicit comparison before adopting the
new base. Scoped drafts never carry over implicitly to a different section.

`GET /api/v1/library/materials/{id}/idea-draft?scope={scope-id}` returns the
latest durable preparation draft, its bound review, and destination projects
where the authenticated principal is an owner. A new draft requires a current
Worth pursuing review. `POST` on the same route takes `request_id`, `source_key`,
`scope_id`, `review_id`, `base_draft_id`, `project_id`, and `fields` (title,
outcome, success_criteria, included_scope, excluded_scope, constraints,
dependencies). Fields may be incomplete while drafting; title is bounded to
300 characters and each other field to 10,000. Existing browser CSRF and identity
checks apply, and source/destination ownership is checked again at commit.

Idea-draft saves also accept optional `proposal_job_id` and
`proposal_reconciled` (boolean). A proposal must come from a completed native
Library review job for this material and scope, with a validated draft and
current cited evidence. If the source digest changed, saving requires
`proposal_reconciled: true`; the original digest is retained. A fixture without
a native job ledger rejects a named proposal with
`409 library.review_proposal_invalid`.

The returned `draft.agent_proposal` is null for an owner draft without a
proposal. Otherwise it records `job_id`, `author`, `engine`, `source_digest`,
`reconciled`, `evidence_binding`, `proposed_fields`, `sources`, `unknowns`, and
`corrected_fields` naming every field whose saved value differs from the agent's
proposal. `draft.unknowns` exposes those retained questions and
`draft.evidence_freshness` reports the status of cited evidence. Each save with
a new request UUID appends a revision superseding the previous one.
`draft.revisions` lists all retained revisions of that draft in scope, oldest
first, with `id`, `saved_at`, `saved_by`, and `job_id` (null without a proposal).
Read an earlier revision using the same GET route with `scope` and
`revision={revision-id}`; its fields, citations and provenance remain available.

Preparation appends `library.idea_draft` Evidence in the source project,
retaining the exact reviewed section, source version, note, links, and actor.
The destination is an intent only: no source data is published into that project
and no Idea is created. Changed source/review flags preserve the historical
binding of an existing draft. They are not permission to promote stale content.
Repeated request UUIDs recover the same saved revision; conflicting bases return
`409 library.draft_changed`. Draft saves never queue, approve, or start work.
Draft saves additionally accept optional `related_work`: at most 12 distinct
`{id, project_id, digest, relation}` references in the draft's destination.
The server validates destination ownership and current record versions. Omitting
the field preserves saved selections for older clients. Reads resolve titles
and status under current permissions; foreign record bodies are not copied
into preparation evidence.

`GET /api/v1/library/materials/{id}/idea-draft/matches` requires `scope` and
`draft_revision`. It searches titles/IDs throughout the saved destination
project with optional `q`, `kind`, and `cursor`. Pages contain at most 100
matches. `record_id` (and optional expected `digest`) returns a bounded scope
inspection of that record instead. This is literal metadata search, not a
semantic similarity or implementation-completion verdict.

`POST /api/v1/library/materials/{id}/idea-draft/link-existing` accepts
`request_id`, `source_key`, `scope_id`, `base_draft_id`, `review_id`, `target`
(the four-field reference above), and a nonblank `note` of at most 3,000
characters. The target must be an existing, nonsuperseded Idea. Source,
review, draft, record version, and source/destination ownership are rechecked
inside the native transaction. Retired Ideas stay retired.

The command appends a `library.existing_idea_link` Evidence receipt tied to
the reviewed source and preparation draft. Identical requests and duplicate
logical bindings return the existing result. A fresh request that resolves to
an existing binding records its own `library.existing_idea_link_request`
receipt so it can still be replayed after a later draft edit. It never edits the review's
assessment or changes, creates, queues, resumes, or approves an Idea. The
review projection exposes the latest 20 link receipts with permission-checked
target details. Links from earlier review revisions are labeled as such.
These additive operations serve the Library browser workflow; native clients
and push do not consume these routes and retain their existing behavior.

`GET /api/v1/library/materials/{id}/idea-draft/promotion?scope={scope}&draft_revision={id}&checkout={id}`
previews the exact candidate, registered local-host repository choices,
required-field/dependency findings, and current Operator Brain policy,
planning trust, and applicable repository-grant facts. `checkout` may be
omitted when exactly one canonical registered choice exists. The returned
`preview_digest` binds these facts and the authenticated creator; unrelated
graph writes do not invalidate it. Preview creates no backlog data.

`POST` on that route requires `request_id`, `source_key`, `scope_id`,
`draft_revision`, `checkout`, and `preview_digest`. Only the existing owner
browser/device boundary may commit; ordinary agent credentials cannot promote.
The source, latest review, candidate, repository mapping, destination ownership,
selected references, and automation context are checked again. Title, outcome,
and success criteria are required. Work titles are limited to 160 characters
at promotion; a longer preparation title is retained for editing. The complete candidate must fit the existing
20,000-character Work document planning limit; oversized drafts are retained
and require explicit shortening or splitting. Dependencies retain the existing queue's
exact-ID/WP validation; invalid prose is not silently reclassified as a binding.

The transaction uses the existing Idea queue validation and payload contract,
creates one Idea in the destination, appends source-project `library.promotion`
and request receipts, and records an opaque `library.promotion_origin` in the
destination. Original source/review snapshots remain in the source project.
The actual authenticated principal is the creator, not the source author.
No execution grant is created. The normal Brain re-sense notification follows
a successful new commit; it is outside the atomic mutation and grants nothing.

Repeating a request returns the durable result. Distinct requests for the same
draft candidate and destination converge to one Idea family. A later draft
revision shows the existing Idea and requires its normal revision/follow-up
path; it does not silently create a duplicate. Lost responses recover through
the same request receipt, even after a later draft edit. A changed preview
returns `409 library.promotion_context_changed` for fresh confirmation.

Draft saves may explicitly set `rebind_review: true` after an operator compares
the latest Worth pursuing review. This preserves edited fields while binding
them to that current source snapshot; ordinary saves cannot silently change
the reviewed source. Existing Link instead decisions are shown in promotion
confirmation; creating a separate Idea remains an explicit owner choice.

Saved drafts reopen through their review across devices. Unsaved edits remain
device-local until the server confirms a save.

`GET /api/v1/library/knowledge?limit={n}&repo_root={absolute-path}` returns
current durable Knowledge from Memory records, newest first:

```json
{
  "knowledge": [{
    "id": "01…",
    "statement": "Deploys need a green gate.",
    "detail": "The release gate is authoritative.",
    "category": "Constraint",
    "repository": {"root": "/repo", "slug": "owner/repo"},
    "tags": ["release"],
    "recorded_at": "2026-07-26T12:00:00Z",
    "provenance": {
      "creator": "brian",
      "source_id": null,
      "source_type": "manual",
      "source_build_id": null
    }
  }],
  "pagination": {"limit": 50, "returned": 1, "truncated": false}
}
```

`limit` defaults to 50 and is bounded to 1–100. `repo_root` is optional and
matches the Memory repository scope exactly. Categories are the product
labels `Constraint`, `Decision`, and `What we learned`; unknown legacy kinds
fall back to `Knowledge`. Provenance reports only the source actually recorded
on the Memory, so manually recorded Knowledge does not claim an originating
Build or proof. Superseded Memories are excluded. Invalid limits return
`400 library.limit_invalid`.

This route is read-only. It does not attach Knowledge to Work and exposes no
`Use in Work` mutation.

### The mission collection (bounded page envelope)

The read-only portfolio report is available at
`GET /api/agent/v1/portfolio` and `GET /api/v1/portfolio`. Both use the same
server-owned envelope: `available`, `stale`, `observed_at`, `error`, and `value`.
The Agent API requires a valid bearer principal with at least read-only scope;
the browser API uses the existing loopback/Tailscale identity boundary.
With PostgreSQL selected, every report uses the authenticated principal's
project memberships. The default is the selected project. `project_id` selects
another authorized project; `workspace_id` without a project or repository
filter includes all projects readable by that principal. A repository filter
is resolved through the native checkout catalog and never grants access.

Optional parameters: `days` (1–365, default 7), `limit` (1–500, default 100),
and `repo_root` (an exact canonical repository filter). Invalid parameters
return 400. A failed database read returns 503 with `available=false` and
`value=null`, never a fabricated zero-work result. Success returns the
`agentos.portfolio.v1` value: current states, bounded active/attention details,
linked merge receipts, known cost and pricing coverage, and source/freshness
limitations. The response omits the database filesystem path. It starts no
jobs, changes no state, and does not redefine consumer Build states or push.
Native source metadata includes the workspace, covered project IDs, journal
position, observation time, and equal source/applied positions: this report
reads current authority in one snapshot, so it has no asynchronous projection
lag. It reports recorded state, not independently verified process liveness.

`GET /api/agent/v1/missions` returns a bounded, cursor-paginated **page
envelope** of mission *summaries* — not full-detail objects. `GET
/api/v1/missions` returns the identical envelope. The response is a JSON object
with three keys:

```json
{
  "missions": [ /* summary rows, newest first */ ],
  "integrity": {
    "chain_healthy": true,
    "checked_count": 1234,
    "grandfathered_count": 0,
    "first_break": null,
    "evidence_claim": {"level": "locally-integrity-checked", "chain_healthy": true}
  },
  "pagination": {
    "limit": 50,
    "returned": 50,
    "total": 250,
    "has_more": true,
    "next_cursor": "eyJ1IjoiMjAyNi0wNy0yMFQwMDowMDowMFoiLCJtIjoiTTEyMyJ9",
    "truncated": true
  }
}
```

**Summary rows** carry only the small fields a collection view needs:
`mission_id`, `mission_ref`, `state`, `displayed_state`, `superseded_by`,
`merged`, `blocked_reason`, `goal`,
`repository` (a bounded `{root, slug}`), `engine` (the resolved execution
engine — `Mission.engine`, falling back to the mix's `execution`, else
`unknown`), `execution_role`, `admission` (the queue/admission projection),
`event_count` (the "since you looked" delta ribbon), and `updated_at`. They
deliberately **omit** the full mission payload, the raw node, and every heavy
sub-resource — `mission`, `mission_node`, `events`, `evidence`, `review`,
`usage`, `preflight`, `replay`, `lineage`, evidence packs, and streams. Fetch
`/missions/{id}` for any of those.

**Pagination.** Pages default to `limit` 50 and never exceed 100. Rows are
ordered by `(updated_at, mission_id)` **descending**, a keyset that stays
deterministic even when timestamps collide. `next_cursor` is an opaque token;
pass it back as `?cursor=…` to fetch the next (older) page — it resumes
strictly after the last returned row, so traversing static data visits every
mission exactly once with no gaps or repeats. `has_more` is true when another
page exists beyond `next_cursor` (drive a "load older" control off it).
`total` is the full collection size; `returned` is this page's row count;
`truncated` is true whenever this response is a bounded window over a larger
collection (`returned < total`).

**Repository focus.** `?repo_root=/absolute/repository` restricts selection,
`total`, pagination, and cursors to missions whose recorded repository root
matches exactly. Filtering happens before the page limit, so a phone or other
compact client never mistakes a client-filtered partial page for the complete
project view. Omitting `repo_root` preserves the all-repositories collection.

**Compact phone projection.** Agent clients may request
`?projection=compact`. It retains the same envelope, pagination, integrity
evidence, ordering, and validation, but bounds labels and goals to 160
characters and blockage, admission, and recovery reasons to 240 characters.
Rows retain identity, canonical and displayed state, merge/supersession facts,
resolved engine and execution host, bounded repository identity, execution
role, event count, recency, and the admission/recovery facts used by Work and
History. The default projection and browser collection remain unchanged.

**Lean list fields.** Authenticated agent clients may request
`?fields=summary` when only a phone-sized mission list is needed. Pagination,
repository filtering, ordering, authentication, and the top-level envelope
remain identical to the default response, but every mission row contains
exactly:

```json
{
  "mission_id": "Mission ULID",
  "mission_ref": {
    "type": "Mission",
    "id": "Mission ULID",
    "label": "Short mission label"
  },
  "goal": "Mission goal",
  "state": "SPEC_READY",
  "displayed_state": "SPEC_READY",
  "engine": "codex",
  "updated_at": "2026-07-29T12:00:00Z",
  "blocked_reason": null,
  "needs_you": true
}
```

`needs_you` is true for displayed states `SPEC_READY` and
`RECOVERY_REQUIRED`. Heavy detail such as specs, runs, conversation bodies,
events, evidence, review, and usage is never included. Omitting `fields`
preserves the existing response byte shape.

**Integrity.** PostgreSQL summary collections consume a background integrity
observation. The response includes its availability, age, covered position and
staleness. `chain_healthy` is true only for an available, healthy observation
covering the current position. False can mean pending or stale verification;
inspect the accompanying integrity metadata before treating it as corruption.
Summary reads do not run a full graph audit. Execution ownership pages retain
their exact full verification and snapshot binding.
Native interactive transactions default to a five-second statement budget.
Trusted planning/Brain callers use the job profile (30-second statements,
20-second lock waits); report callers use 60-second snapshots that refuse
domain writes. An explicitly installed read deadline remains a stricter bound;
a nested caller cannot widen its enclosing transaction. A time or resource
budget failure never turns an incomplete authority check into a successful one.

**Execution ownership projection.** The authenticated agent collection also
accepts `GET /api/agent/v1/missions?projection=execution`. It keeps the same
100-row maximum, cursor contract, total, and one whole-chain verification per
page, adds top-level `"projection":"execution"` and
`"snapshot_token":"sha256:..."`, and replaces each summary row with only:

```json
{
  "mission_id": "Mission ULID",
  "canonical_state": "MERGED",
  "displayed_state": "MERGED",
  "repository": {
    "root": "/absolute/repository",
    "slug": "owner/repository",
    "base_branch": "main"
  },
  "runs": [{
    "run_id": "Run ULID",
    "execution_context": {
      "repository_root": "/absolute/repository",
      "base_commit": "40-hex",
      "branch_name": "agentos/...",
      "worktree_path": "/absolute/worktree"
    }
  }],
  "updated_at": "ISO-8601"
}
```

The projection includes every recorded Run allocation but none of the replay
timeline, retained files, events, evidence, reviews, or mission text. It exists
so authenticated resource reconciliation can gather complete ownership
evidence in bounded pages instead of fetching one full detail and one
multi-megabyte replay per mission. Supported authenticated projection values
are `compact` and `execution`; any other supplied value returns `400
mission_page.projection_invalid`. The browser collection remains summary-only.

`snapshot_token` is a deterministic identity for the complete ownership view,
not merely the returned window. It binds the verified node-chain result and
node contents, all asserted graph-edge topology, and the mission projection
and workflow rows that determine state and pagination. A reconciler must
require the exact same non-empty token on every page and restart discovery if
it changes. This detects edge-only ownership changes that do not change the
node-chain count. A native (PostgreSQL) page reads its rows, count, and
integrity proof inside one committed read snapshot; the token binds the graph
head positions and the mission rows at that snapshot, so unrelated workspace
journal traffic during pagination does not change it, and the page never
fails with a retry error on a busy workspace.

**Validation errors.** A `limit` that is not an integer in `[1, 100]` returns
`400 mission_page.limit_invalid`. A `cursor` that is not a token this server
issued returns `400 mission_page.cursor_invalid`. Only an **omitted** parameter
falls back to a default: an explicitly supplied but blank `?limit=` or
`?cursor=` is malformed input and errors like any other bad value — it is never
treated as absent. Neither ever silently restarts pagination from the top or
widens the page back to unbounded.

### Mission detail

`GET /api/agent/v1/missions/{mission_id}?view=summary` returns compact status:
state, merge status, goal, blocker, recovery hint, identifiers, and explicit
links to full detail, events, and evidence. It does not include the full
specification, events, review, or duplicated Mission payload.
Unknown or blank `view` values return `400 invalid_view`.

`GET /api/agent/v1/missions/{mission_id}` (or `?view=full`) returns one **complete** mission
object with the full operational detail fields (`mission_id`, `state`,
`displayed_state`, `superseded_by`, `merged`, `blocked_reason`, `goal`, `mission`, `mission_digest`,
`conversation_id`, `decision_id`, `run_id`, `events`, `evidence`, `review`,
`pull_request_url`, `usage`, `related_missions`, and `updated_at`) **plus**
`mission_node`, the raw Mission graph node above.

Full detail remains the HTTP default for existing native and API clients.
MCP `show_mission` explicitly requests `view=summary` unless `view="full"` is supplied.

Full mission detail also includes `context_bill`. It projects existing prompt
references and usage Events into planning, execution, and review accounting.
`context.sections` contains source references, content digests, UTF-8 byte
counts, inclusion decisions, and reasons. It contains no additional copy of
prompt text. Provider-reported tokens and cache counts remain separate from
these byte measurements. CLI-managed instructions, schemas, and session
compaction stay explicitly unknown when not exposed. Tool-result stream
samples are partial observations, not proof of the model's final input.
Summary requests do not compute this accounting.

Native full detail uses the existing background integrity observation instead
of running a workspace audit inside the request. `evidence_claim.chain_healthy`
is true for a current healthy observation, false for a recorded failed proof,
and null when proof is pending, unavailable, or a healthy observation is stale.
Cached details refresh that field even when no graph write occurs. Explicit
integrity audits and execution-ownership verification keep their exact checks.

`GET /api/v1/missions/{mission_id}` returns those same complete detail fields
**without** `mission_node` — the raw graph node is exposed only on the agent
API. Success is `200` for both, and neither detail route is changed by the
collection's pagination.

The browser detail route and the agent `view=full` detail, including MCP
`show_mission(view="full")`, include the same additive `story`
array. It contains exactly six lifecycle-ordered objects:
`{"at":"<ISO-8601 timestamp or null>","text":"<one plain sentence>"}` for
planning, approval, execution, verification, binding review, and
delivery/current or terminal outcome. The projection reads only authoritative
linked graph evidence: the Mission; an approval transition or approval Answer;
the selected Run and run-start event; Evidence; the binding (never shadow or
checkpoint) Review; PullRequest and merge Receipt; and failure/recovery
transition detail. The operational `run_id` selects the current run when it
exists; otherwise the latest artifact by `(created_at, id)` wins, and the same
stable ordering resolves multiples within a stage.

Missing evidence is not inferred from lifecycle state. Its sentence says the
stage or reason is unknown and its `at` is `null`; clients must preserve that
wording rather than synthesize a local claim or timestamp. On the fast lane
the verification and binding-review entries are routinely unknown; that is the
expected projection, not missing evidence. Story projection is
read-only: repeated detail reads over an unchanged graph return identical
entries and append or mutate nothing.

`GET /api/agent/v1/missions/{mission_id}/stream` returns a JSON array of
human-readable strings: the tail of the executor's engine stream for the
mission's run, rendered by the same server-side projection the cockpit's run
log shows, so every surface reads identical lines. A mission with no run yet
returns `200 []`; an unknown mission is `404 not_found`.

`GET /api/agent/v1/decisions` returns an array of open decisions. Each entry
contains `decision_id`, `mission_id`, `title`, `why_now`, `options`, `default`,
`consequence_if_ignored`, `created_at`, and `decision`, the complete raw
Decision node. Success is `200`.

`GET /api/agent/v1/decisions/{decision_id}/packet` returns the risk packet
for one open decision (`agentos.decision-packet.v1`): `action` (the mission
digest and base commit the answer binds), `affected` (repository, writable
paths, network, engine, limits), `rule` (lane and the guarded paths that
matched), `consequence`, `evidence` (the spec readiness verdict), `expiry`
(`expires_at`, and `answerable` false once the binding expired), `recovery`,
and `risk_flags` (agent-instruction, enforcement-core and credential-shaped
paths, network access, unusually large limits, unbounded scope). A decision
that is missing or no longer open is `404 decision_detail_unavailable`.

The packet's `product_intent` section describes the bound mission's product
requirements. `requirements` has one row per success criterion, with its exact
`criterion` text and `proof_type` from the outcome obligation reader (browser,
command, or review). Browser rows also carry `acceptance` (`passed`, `failed`,
or `unobserved`) and `head_commit` (`null` when unobserved). Only a recorded
`criterion.browser_observed` Event connected by the mission's `produced` edge
and matching its mission digest supplies browser acceptance; the latest
matching per-criterion check supplies the status and commit.

`product_intent.omissions` names `ui_behavior_unproved` for UI writable paths
without any browser or command criterion, and `error_state_unstated` when no
criterion mentions error, empty, fail, invalid, or offline behavior. UI paths
include `agentos/web/`, `apps/ios/`, and `.html`, `.css`, `.js`, or `.swift`
files. `dropped_requirements` lists exact criterion texts omitted since the
nearest earlier proposed Mission in the same planning Conversation lineage,
walking at most 50 `supersedes` parents. `reference_images` lists writable
`.png`, `.jpg`, `.jpeg`, `.webp`, and `.gif` paths as
`{"path": "…", "counts_as_evidence": false}`. Reference images never count as
tested evidence and cannot set browser acceptance to `passed`.

Every entry also carries the two fields that make a card answerable by someone
who has never seen the mission: `mission_goal`, the mission's goal one-liner
(`null` when the mission is unreachable), and `option_effects`, a map from each
string in `options` to one line describing what answering it does.

An auto-merge-blocked entry additionally reports `kind: "auto_merge_blocked"`,
`pr_url`, `pr_number`, `repository`, `blocker`, `conflicts` (the conflicting
file paths, empty when the blocker was not textual conflicts), `gate_command`
(the canonical gate that ran), and `diagnostic` (a bounded excerpt of the gate
output). Decisions raised before these fields were stamped reconstruct them
from the title and the pull request's receipts, so an old card reads the same
as a new one. Such an entry disappears from the listing once the pull request
is observed `MERGED` on GitHub, whoever merged it; a pull request whose state
cannot be observed is never treated as merged.

A GitHub capacity hold never replays itself when its recorded window ends.
The watchdog instead appends one `kind: "github_quota_recovery"` Decision for
that exact run, stage, and capacity-window episode. Supported stages expose
`options: ["resume", "defer"]`: `resume` records the Answer first and performs
one stage-specific GitHub action; `defer` records **Keep paused** and performs
nothing. Legacy or unsupported stages expose only `defer`. Ignoring the card
leaves the Build paused. The open Decision is the sole fact that projects the
Build as **Needs you** across web and native clients.

### Raw lifecycle versus displayed settlement

Mission summary, detail, and history projections derive one canonical
`displayed_state` while retaining compatibility fields `state` and `merged`.
Precedence is: any durable merge receipt displays `MERGED`; otherwise a
referenced `DRAFT_READY`, `FAILED`, or `RECOVERY_REQUIRED` close-out displays
`SUPERSEDED`; otherwise the raw
lifecycle `state` is displayed. Newly merged missions are canonically
`MERGED`; `SUPERSEDED` remains presentation truth rather than a lifecycle
state. Historical missions merged before canonical `MERGED` was introduced
remain canonically `CANCELLED` with a merge Receipt and display as `MERGED`;
the append-only graph does not rewrite that legacy tail. `superseded_by` is
the normalized Mission ID or absolute GitHub pull-request URL recorded by the
close-out, else `null`.

`POST /api/agent/v1/missions/{mission_id}/cancel` and the matching browser API
accept optional JSON `superseded_by` and `reason`. `superseded_by` is required
only when the mission is `DRAFT_READY` and its pull request cannot be freshly
confirmed closed and unmerged. An unreferenced cancel settles a confirmed
closed, unmerged pull request as `CANCELLED` with `close_out=closed_unmerged`,
including after a failed merge attempt. A reference may be an existing Mission
ID or an absolute `https://github.com/{owner}/{repo}/pull/{number}` URL.
For a `DRAFT_READY` Build, `superseded_by` may also be a full 40-character
hexadecimal commit. The service reads the GitHub default branch head and
accepts the commit only if GitHub reports it as contained in that head. This
settles the Build as `MERGED` with `close_out=merged` and the named commit as
its SHA, using the normal merge close-out for its origin Idea and Decisions.
This commit reference needs no respin cause; an optional string `reason` is
recorded with the merge Receipt. Abbreviated SHAs, branch names, tags, and
commit URLs are refused with `supersession.reference_invalid`.
`supersession.commit_not_on_default_branch` includes `commit`, `default_branch`,
and `head` when the commit is not contained.
`supersession.commit_unverifiable` means the GitHub read failed or no delivered
pull request was available. Both refusals append nothing. Commit references
are invalid in other states. Validation failures also use
stable service codes `supersession.reference_required` and
`supersession.reference_invalid` and do not change the ledger. A Mission
successor also creates the existing graph-native `supersedes` lineage edge.
`reason` is required for `FAILED`, `RECOVERY_REQUIRED`, and `RECOMPOSE_BLOCKED`; it must be a
string containing non-whitespace text. Those states may also supply
`superseded_by`, with the same normalization, lineage, self-reference, and
cycle validation as `DRAFT_READY`. The service trims the reason, records it as
the public `blocked_reason`, and preserves both values in the append-only
cancellation transition detail. Invalid reasons use stable code
`cancel.reason_required`; invalid references use the supersession codes above.
Validation failures append nothing.

When a Mission ID or PR URL `superseded_by` is supplied for an `APPROVED`, `SPEC_READY`, `RUNNING`,
`VERIFYING`, `REVIEWING`, or `DRAFT_READY` mission, `reason` must be a
structured respin cause object `{"tag": …, "note": "…"}` whose `tag` is one of
`base_moved`, `environment_defect`, `other`, `owner_pivot`, `policy_block`, or
`spec_defect`. A plain string `reason` is refused with stable service code
`cancel.respin_cause_required` and appends nothing. Example:

```json
{"superseded_by": "01ABCDEF", "reason": {"tag": "spec_defect", "note": "Outcome named the wrong file."}}
```

Stuck-mission cancellation is a synchronous close-out: after committing the
transition and optional Mission lineage, the service appends one `withdrawn`
Answer carrying the close-out reason to every unanswered Decision targeting
the mission. Repeating the service close-out helper after a restart repairs
any remaining lineage or open cards without duplicating the transition, edge,
or existing Answers.

Symbol: `AgentOS.observe_draft_ready` asks GitHub for every delivered PR's state and merge
commit even when its repository is outside the active merge grant. An observed
`MERGED` PR appends one idempotent merge receipt with repository, PR URL,
observed merge commit, `gh` provenance, and `read_only: true`. Missing/quota or
observation failures append nothing and remain retryable. For a repository
outside the grant, OPEN and unavailable observations are strictly read-only:
no ready-for-review conversion, redelivery, push, prospective gate, or merge is
invoked. For an exact reviewed OPEN pull request inside the active repo-scoped
grant, observation is still read-only: it appends one `delivery_recovery`
Decision for that run and reviewed head. A clean pull request offers **Merge
once / Keep open**; a behind or conflicting pull request offers **Recover once
/ Keep open**. Ignoring or deferring the card leaves GitHub unchanged, and the
ordinary observation never repeats a consumed attempt. An explicit positive
answer revalidates the mission, run, PR URL, and reviewed head before making
one merge or mechanical-recovery attempt. An exact-head `CLOSED` observation is
confirmed a second time, appends
one idempotent read-only closure receipt, and locally settles the Mission as
`CANCELLED` with `close_out: closed_unmerged`; it never mutates GitHub, invents
a superseding Mission, creates a Decision, or sends a notification. A changed
state or head appends nothing and remains retryable.

Ideas created through audited, evidence-bound derivation remain in their exact
Goal's assignment targets and queued-work progress, including when the Goal
names a closed cohort. A tag or target-added Event alone cannot add work.
Creation history remains visible after authority changes; planning still checks
the current Goal/grant and the exact Idea revision before admitting a Job.

Operator Mission rows include `observed_claim_assessment`: current Mission
version and Conversation, separate `reply` and `land` claim blockers, and direct
read links to exact claim and settlement evidence. A settled landing refusal
can therefore stop blocking a scoped correction while unchanged red landing
remains blocked. This is an observation of existing claims, not authorization
or an instruction. Dispatch still checks current Goal, grant, Conversation,
scope and action. Incomplete or unavailable assessments never infer clearance.

Resident Operator `land` admits a durable native Job and returns its handle. The
Mission claim, admission Event and exact Job request commit together. Repeated
admission returns that handle. The original native principal, active Goal,
owner grant, Mission version, Run and reviewed head are checked again when the
worker starts and before provider mutation. The Operator can inspect or work
on disjoint items while delivery runs. Job acceptance is not a merged result;
Goal completion requires the exact native merge Receipt and `MERGED` state.
The normal service/browser merge API remains synchronous. `planning_job` reads
landing Job details; `reconcile_planning` may settle a fenced landing from exact
native facts but never replays delivery. Generic planning retry refuses landing
Jobs. A proven no-effect outcome permits only the fresh authorized operation
allowed by the existing native delivery fences; issued uncertainty remains held.

A fresh explicit native `land` request may retry an operational preflight
refusal only when the recorded attempt was aborted without ever being issued.
The new one-use Decision binds that exact attempt and its operational-failure
gate Receipt. It preserves history, reacquires the normal locks and runs all
required gates, even if main has not changed. A matching recorded no-effect
Brain landing claim does not block that request. Automatic sweeps, completed
red tests, issued or unknown effects, and unrelated action claims gain no retry
right. Current Goal authority, reviewed head and repository checks still apply.
Each old landing claim is checked against its own recorded outcome, so later
attempts cannot change what that claim proves. A scoped corrective planning
reply may follow a settled, never-issued landing failure, including a completed
red gate, when it names the current canonical Conversation. The red candidate
cannot be landed again through this correction. Unknown effects and prior
approval, start or reply claims remain fenced. Duplicate refusals include a
`node_detail` inspection pointer for the claim; it does not assert that the
claim belongs to a Mission artifact bundle or widen read access.

`GET /api/agent/v1/backlog` returns only actionable queued ideas as complete
raw Idea nodes. A queued Idea disappears once a newer planning Idea supersedes
it, a planning Conversation derives from it, or its lifecycle is retired.
No node from a retired lifecycle is returned. This read never changes graph
state. Each node's payload is:

```json
{"text":"…","repository_root":"/repo","tags":["docs"],"status":"queued"}
```

Its provenance includes the queueing `creator`; `created_at` is the graph
append time.

An Idea's scope is a numbered requirements list. A caller may fix it when it
queues the Idea (`requirements`: `R1`..`Rn` objects with `id` and `text`, or a
plain list of strings numbered in order); otherwise the first planning
proposal records it. Every Mission names the requirements it delivers in
`covers`. When a Mission merges and requirements remain open, the Idea is not
retired: it returns to the queue with `requirements`,
`delivered_requirements`, `open_requirements`, `delivery_source_mission` and a
plain `delivery_note`, and the next plan covers only open ones. The Idea
retires when the last requirement is `delivered`. A requirement that cannot
be delivered may be deferred with a reason (`/backlog/{idea_id}/defer`); it is
listed in `deferred_requirements`, never counted as `delivered`, and no longer
holds the Idea open (symbol: `agentos.idea_queue.IdeaQueue._record_delivery`,
`agentos.idea_queue.IdeaQueue._append_defer`).

A large project is defined up front with `POST /api/agent/v1/projects`. With
only a `brief`, the brief is queued as an Idea tagged `project` and the
planner plans the whole project: it answers `kind="project_plan"` with the
complete requirements and the groups, Agent OS checks the plan (and gives the
planner up to two correction turns), then writes the project and every child
in one transaction. The planner may also plan any queued Idea larger than
about three Builds this way. With `requirements` and `groups` the caller's
own plan is checked and written at once: a brief, its whole requirements
list, and the groups that build it. `requirements` without `groups` is refused
with `project.invalid`, because the planner writes its own requirements. A group
names its requirements, the earlier groups it waits for (`depends_on`, group
indexes) and any outside Ideas it waits for (`after_ideas`, exact Idea ids);
each group may hold at most 8 requirements. The project Idea has status `project` and is
never planned as a Build. Each group becomes a queued child Idea with its
requirements fixed, a `derived_from` edge to the project and a
`## Dependencies` section naming the child Ideas it waits for. The project
retires when every child has retired; `GET /api/agent/v1/projects/{id}`
reports progress per requirement.

`GET /api/agent/v1/projects/{project_id}` and its browser twin
`GET /api/v1/projects/{project_id}` serve the same body. An unknown id is
`404` `{"error":"not_found","service_code":"project.not_found"}` on both.
`counts` (`delivered`, `open`, `deferred`, `unknown`) and each requirement's
ledger `status` (the same four words) are unchanged. Each requirement row
also carries:

- `progress_status`: one of the nine values below. The server owns this
  mapping, the same way it owns the six Build states; clients never compute
  it.
- `detail`: one plain line of at most 160 characters.
- `build_id`: the Mission id of the Build that covers the requirement (the
  newest of the child's listed Builds whose `covers` names it, a merged one
  first for a `delivered` requirement), or `null` when none does.

| `progress_status` | When | `detail` |
| --- | --- | --- |
| `done` | The requirement is in the child Idea's `delivered_requirements`. | "Delivered by Build *title*, merged *date*." (symbol: `agentos.project_plan._Progress.requirement`) |
| `landing_next` | Open, and the child's current Build covers it and is Ready to review. | "Draft PR #*n* is waiting to land." |
| `in_progress` | Open, and the child's current Build is Building, or the child is planning. | Stage and elapsed time, for example "Running checks, 12 min." or "Planning, 5 min." |
| `needs_you` | Open, and a question blocks the child: an open Decision on its current Build, or a planning question waiting for a reply. | The question's title. |
| `waiting` | Open, and the child waits for another group or Idea to land. | "Waits for *group title*." |
| `blocked` | Open, nothing is running and no question can move it: the current Build could not finish, or the last planning turn failed. | The short failure reason. |
| `not_started` | Open, the child is queued, and nothing it waits for is pending. | "Queued." |
| `deferred` | In the child's `deferred_requirements`. | The recorded reason. |
| `no_record` | The child retired and the requirement was neither `delivered` nor `deferred` (ledger `status` `unknown`). Counts as not done. | "Closed without a delivery record." |

The checks run in that order of precedence for an open requirement: a
question first, then landing, running, waiting and blocked, then queued.
Each child adds `waits_for`, the Idea ids it still waits for (its group's
`depends_on` children and `after_ideas` that have not landed, then any other
unmet `## Dependencies` entry), and `builds`, its latest three Builds newest
first, each `{build_id, title, state, updated_at, covers}` with `state` one of
the six Build states. The read is bounded: at most 40 children, 40
requirement rows and 3 Builds per child; `bounds` reports those limits and
`truncated` is true when a list was cut. `counts` always cover every
requirement.

`GET /api/agent/v1/projects?limit=25&cursor=…` lists projects, and its browser
twin `GET /api/v1/projects` serves the same body; an agent bearer alone does
not reach the browser route. Both read only the summary rows the worker
stores (symbol: `agentos.project_plan.list_page`), never a child Idea, a
Build or the graph, so a page costs the same however much history the graph
holds. The body is `{"projects":[…],"next_cursor":"…"}`. Each project is
`{project_id, title, repository, status, counts, open_question_count,
active_build_count, last_change_at}`: `status` is `open` or `closed` (the
project retired), `counts` holds all nine `progress_status` values below,
`open_question_count` counts children with a question waiting, and
`active_build_count` counts Builds in the Building, Needs you or Ready to
review state. Open projects come first, then the newest `last_change_at`, then
`project_id`. `limit` is 1 to 50 and defaults to 25. `next_cursor` is opaque;
pass it back as `cursor` for the next page, and it is `null` on the last
page. A `limit` outside 1 to 50 or not an integer, or a cursor this route did
not issue, is `400` `{"error":"project.limit_invalid","detail":"…"}` on
both routes. A project appears once the worker has stored its summary; there
are no filters, sort options or total counts.

`GET /api/agent/v1/jobs` lists current planning jobs. Every projection includes
`retry_available` and `dismiss_available`. Failures with exactly
`queued_idea.not_found` or `queued_idea.already_planned` report Retry unavailable
and Dismiss available; all other currently retryable errors, including
`planning.interrupted_restart` and `oracle.turn_failed`, retain Retry. A failed
Idea-associated job whose current Idea head is retired reports Retry unavailable
and `retry_unavailable_reason: "idea_retired"`. Dismissed permanently invalid
jobs leave this list immediately; undisposed ones leave it when `finished_at` is
at least 24 hours old. Listing is read-only. `GET
/api/agent/v1/jobs/{job_id}` returns the complete record, including its stored
request, association, attempt, timestamps, typed error, and result, even after
dismissal or list expiry. While a job is running, list and detail projections
include a bounded `events` tail when stream capture was configured. If that job
fails, both projections instead retain the exact `stream_path` to its JSONL
evidence; jobs without configured stream capture omit both fields. Completed
jobs do not expose a stream path. The detail projection's `attempts` list
gives each FAILED historical attempt its own transcript pointer: an attempt
entry carries its own `stream_path` when the job had stream capture
configured, that attempt ended in error, and its JSONL transcript exists on
disk — so a job that errored, was retried, and later succeeded exposes the
exact oracle transcript of every failed attempt, not only the latest.
Non-error attempts never carry the field (routine projections do not name
internal stream locations, mirroring the job-level rule above). Attempts on
jobs without configured stream capture never gain the field, and an attempt
whose transcript file does not (yet) exist omits it. A
dismissed detail includes its non-null
`dismissed_at` timestamp. Missing IDs return `404
planning.job_not_found`.

Native `kind: "land"` Jobs also expose an `outcome` object on list and detail
reads: `required: "merged"`, the associated `mission_id`, and `satisfied`.
Only a receipt-proven merged result satisfies this outcome. Attempt `status`
remains separate: a finished attempt can leave the outcome unmet.
`follow_through` describes the next action. A proved temporary no-effect wait
is `state: "waiting"`, `next_action: "land"`, with `not_before`, `deadline`,
`attempt_limit` and a typed reason. Due attempts resume under the original
acceptance principal and authority without another Brain/model turn. An
uncertain issued outcome is `reconciling`; it is never blindly replayed.
Terminal refusals are `blocked`, with `owner_decision` and the recorded reason
plus a bounded `blocker` summary when composition-gate evidence is available.
The same fields are carried into Brain `landing_jobs` projections. Read routes
never trigger the continuation; the resident worker owns scheduling.

`POST /api/agent/v1/jobs/{job_id}/dismiss` with `{}` idempotently dismisses an
eligible permanently invalid failure without deleting its job, stored request,
attempts, error, or failure-accounting record. Unknown jobs retain the existing
404 behavior. Active, completed, retryable, and all other ineligible jobs return
`409 planning.dismiss.ineligible` without lifecycle changes.

`GET /api/agent/v1/memories` returns current durable memories as complete raw
Memory nodes, newest first. Optional `repo_root` restricts the result to one
repository; optional `limit` caps it (default 100, maximum 500). Superseded
memories are never returned — a correction is a new Memory, so the stale
statement must not read back as if it still held. Each node's payload is:

```json
{
  "scope":{"repo_root":"/repo","slug":"owner/name or null"},
  "kind":"failure",
  "statement":"one durable sentence",
  "detail":"longer context, may be empty",
  "tags":["…"],
  "source":{"node_id":"ULID","node_type":"Mission","mission_id":"ULID or null"}
}
```

Memories are recorded automatically when a mission enters `FAILED` or
`RECOVERY_REQUIRED` and when an open Decision is answered, at most once per
source node. See [notes/memory-artifact.md](../corpus/notes/memory-artifact.md).

`GET /api/agent/v1/doctor` and browser `GET /api/v1/doctor` return the same
bounded shallow health projection with status `200`. The projection includes
version/install paths, state-root presence, executable availability,
graph-database identity and size, and a fixed-size engine capability projection
built from resident configuration and bounded in-memory authentication
observations. Canary health is explicitly unobserved rather than hydrated from
historical Events. GitHub health comes from its singleton cached quota
observation. Neither route performs a live host, engine-authentication, or
network probe. The GitHub deferral count and next retry are `null` with
`deferrals_status: "deferred"` because calculating them requires reading the
growing deferral table; no observation is reported as `status: "unknown"`
rather than as healthy or zero.

`POST /api/agent/v1/hosts/{host}/engines/{engine}/requalify` releases one
durable (host, engine) park that `remote_pool_health.parked_pools` reports,
under the current `hosts.json` registry identity, so the next placement runs
the pair's launch canary again. It takes no body and returns `{host, engine,
registry_identity, released}`; an unknown host or engine is `remote.host_unknown`
or `remote.engine_unknown`. Capacity refusals (`fly_exec.volume_below_floor`,
`fly_exec.host_busy`) never park a pair durably: the worker housekeeps its own
volume first, and the pair clears on its next successful probe.

The response identifies itself with `projection: "shallow"` and
`complete: false`. `integrity_deferred` is true, and `chain`, `usage`,
`lifetime_usage`, `node_counts`, `processes`, `orphans`,
`dispatch_failures`, `skill_candidates`, `backups`, and
`worktrees_on_disk` carry `status: "deferred"` rather than fabricated empty
or successful values. `hosts` likewise has `status: "deferred"` and nullable
configuration validity because even enumerating `hosts.json` is outside the
size-independent request boundary. Neither route traverses graph nodes,
backups, mirror snapshots, or worktree directories, and both routes are
read-only.

The explicit local `agentos doctor` CLI remains the deep diagnostic entry
point. It retains complete chain verification, lifetime and burn usage,
skill-candidate mining, node/process/counter information, backup and mirror
enumeration, restore-drill state, worktree enumeration, and requested live host
diagnostics.

`GET /api/agent/v1/burn` returns the existing read-only burn-report object. Its
`engines` map has one entry per recorded engine, each containing `all_time`,
`last_5_hours`, and `last_7_days` windows. The bearer and identity rules above
apply; the read appends no graph artifacts.
On PostgreSQL, `observation` records availability, age, source position, current
position and staleness. Totals update from new usage records; rolling windows
also expire as time passes. Cold reads return 503 with
`usage_observation_pending` until the first background observation is ready.
These usage observations do not authorize spending or execution.

Open Decision projections add nonnegative `age_seconds` and a human-readable
`age_label`. The recurring service watchdog durably queues one attention
reminder when a Decision remains unanswered for two hours. It also warns once
per state episode when queued-APPROVED or REVIEWING reaches 30 minutes,
WAITING reaches two hours, or RUNNING reaches 80% of that mission's own timeout.
Queued age is always the durable `mission_queue.entered_at`; admission retries
do not reset it. Engine-health alerts and overdue reminders use the existing
Notifier/Receipt delivery and deduplication contract.

`GET /api/agent/v1/scoreboard` returns the graph-derived engine cutover
report: per-engine mission outcomes, fix/verification/review rates, approval
latency, and cost; per-reviewer block rates; per-repo outcomes; and the
flakiest verification commands. Computed on demand from the graph. Since
2026-08-25 it also carries `routing_measurement`: trailing-14-day per-engine
mission share, `winning_rule` distribution, and ledger qualification
coverage (cells with missions vs qualified cells, with per-reason rejection
counts) — the routing program's success metric.

Command flakiness is the only bounded scoreboard calculation. Its observation
window is the newest 50 non-cancelled Mission nodes created within the trailing
seven days (relative to `generated_at`), ordered newest-first by Mission
creation timestamp and ID. `command_window` reports `trailing_days` (7),
`mission_limit` (50), the actual selected `mission_count`, `cutoff_at`, and the
selected `newest_mission_at` and `oldest_mission_at` (the timestamps are `null`
when the window is empty). Cancelled missions neither occupy the limit nor
establish current commands nor contribute observations. These bounds do not
apply to any engine, mission outcome, reviewer, repository, cost,
approval-latency, verification-pass, or routing-ledger calculation.

`flaky_commands` contains current, actionable commands with at least one failed
observation in that window. `banned_fixed_commands` has the same row shape but
contains current commands for which `verification_preflight` returns any
blocking finding; these rows are historical failures now prevented by approval
preflight and never also appear in `flaky_commands`. Each row contains
`command`, `runs`, `failures`, `failure_rate`, `mean_duration_ms`, and
`failure_mission_ids`. The mission IDs are distinct, deterministically sorted,
and include only missions with a counted failed observation, never missions
that only passed that command. A timeout or non-zero integer exit code is a
failure; rates are rounded to three decimal places and mean duration to one.

Current-command eligibility comes from verification commands present in at
least one non-cancelled Mission spec in the operational registry. An observed
command absent from every such spec is retired history and is omitted entirely.
Commands containing the `docs/notes/.heal` acceptance-probe path are excluded.
Missions tagged `synthetic`, and missions whose originating Idea is tagged
`synthetic`, establish no current command, occupy no command window slot, and
contribute no command runs, failures, rates, or provenance links. The response
limits each classification to the 20 highest-ranked rows, ordered by descending
failure rate, descending runs, then command text.

The `totals` object and every engine's `missions` object include
`infra_failures`, `mission_failures`, `infra_failure_rate`,
`mission_failure_rate`, and `unattended_rate`. Existing `missions`, `merged`,
`draft_ready`, `failed`, `cancelled`, `recovery_required`, `active`, and
`other` fields remain raw mission/state counts: in particular, classifying a
failed or recovery-required mission as infrastructure does not remove it from
its raw state bucket.

Let `successful = merged + draft_ready`, `MF = mission_failures`, and `IF =
infra_failures`. Rates are rounded to three decimal places and are computed as:

- `unattended_rate = successful / (successful + MF)`;
- `mission_failure_rate = MF / (successful + MF + IF)`; and
- `infra_failure_rate = IF / (successful + MF + IF)`.

Each rate is `null` when its denominator is zero. Merged and draft-ready are
the only unattended successes. Active, waiting (reported in the raw `active`
bucket), other, operator-cancelled, and infrastructure-only outcomes are not
in the unattended denominator. Thus an infrastructure incident remains
visible without making unattended mission reliability look worse.

Classification is conservative and centralized in the scorer. The mission
operational row's current `run_id` identifies the authoritative terminal run.
Classification uses two explicit, non-interleaved phases. Phase 1 scans all
terminal-attempt infrastructure sources first: Run status and codes, every
relevant Event status and code, the current structured operational failure
code, and every Review's reviewer, transport, fallback, and error fields.
Positive spawn/provider/authentication/transport/supervisor/restart evidence
has precedence over review, verification, blocker, or drift artifacts. A
Review that simultaneously records drift, no reviewer, and a provider or
transport failure is therefore infrastructure, regardless of field, artifact,
or iteration order. Only after the complete Phase 1 scan finds no positive
infrastructure signal may Phase 2 inspect substantive evidence. Verification
failures, substantive review blockers or drift, writable-path violations,
exhausted fix runs, and other positive mission-caused evidence are mission
failures only when they belong to that terminal attempt. Evidence-free terminal
attempts and operational rows whose current `run_id` matches no Run remain
unclassified rather than being presumed mission-caused. Earlier-run artifacts
remain included in historical run, review, verification, fix, and cost metrics,
but are never causal for terminal failure classification. When no Run was
created, a positively identified infrastructure code in the current
operational failure evidence supplies the pre-run classification. This
boundary is applied only to terminal `FAILED` and `RECOVERY_REQUIRED` missions;
it does not alter state or retry behavior.

Durable errored planning-job attempts with `planning.interrupted_restart` or a
positively identified provider/authentication/transport error are counted as
infrastructure failures and attributed to their recorded planning engine,
even if planning produced no Mission or a later retry succeeds. Such
planning-only incidents increment
neither `missions` nor `mission_failures`, and never enter the unattended-rate
denominator. Unknown planning error codes are not guessed to be infrastructure
and are omitted because no mission outcome exists to classify.

`GET /api/agent/v1/nodes/{node_id}/impact` returns the asserted-edge,
dependency-direction forward closure from any artifact. The bounded response
includes downstream artifacts with their depth and reaching edge, counts by
type, version-head and prior-version diff information, digest-bound approval
invalidation, delivery and merge receipts, explicit truncation metadata, and
a one-line blast-radius summary. An unknown node returns `404 not_found`.

`GET /api/agent/v1/nodes/{node_id}/diff?against={node_id}` returns a compact
field-level payload diff with changed, added, and removed fields. It marks
authority-bearing Mission changes as `consequential`; unlike artifact types
are compared structurally and report `type_mismatch`. A missing or unknown
`against` returns `400 invalid_against`; an unknown primary node returns `404
not_found`.

`GET /api/agent/v1/missions/{mission_id}/evidence-pack` returns the mission's
self-contained evidence pack — spec, planning conversation, digest-bound
approval, runs with verification observations and review verdicts, delivery
receipts, cost, and per-node chain hashes with a whole-chain attestation plus
a `pack_digest` fingerprint. `mission.canonical_state` preserves reducer truth,
while `mission.displayed_state` uses the same merge/supersession settlement
projection as mission list and detail. Mission-produced workflow Events appear
in `events`; `settlement.proof` identifies the merge Receipt or historical
close-out Event and its recorded supersession, request-digest, and
failure-evidence binding. Missing IDs return `404 mission.not_found`.

`GET /api/agent/v1/builds/{mission_id}/explanation` and browser
`GET /api/v1/builds/{mission_id}/explanation` return one read-only account of
a Build. `timeline` orders the recorded steps: created, approved, each run
(engine, model, host, duration, tokens, cost), checks, binding review verdict
and reviewer, pull request, pre-landing gate result with failed modules, the
newest merge-attempt phase, any automatic re-drive, and merged, closed, or
blocked. A value no record holds is `{"status":"not_recorded"}`, never zero.
`now` names the last confirmed effect, what the Build waits on, and the next
action taken only from the open decision or the recovery hint. `cost` sums
reported usage per phase and engine and counts records without cost. `state`
is the Build detail state. An unreadable or unknown Build returns
`404 build.not_found`.

`GET /api/agent/v1/builds/{mission_id}/authority` and browser
`GET /api/v1/builds/{mission_id}/authority` say why a Build merged on its own,
why it waits, or why the Brain refused to act on it. The response is
`{mission_id, effects}`; each effect is `{effect, verdict, basis}` with
`verdict` `allowed`, `held` or `pending` and `basis` `{kind, id, detail}`.
The `merge` effect is allowed by `merge_grant` when the merge Receipt's
`delegated_by` is the attribution of the owner's merge grant (`id` is that
grant's owner record, `detail` names `granted_by`, `repos` and the Build's
`repository`), or by `owner_answer` for an explicit owner merge. An unmerged
Build lists each hold: `hard_constraint` with `id` and `detail.code`
`automerge_disabled` (`github.automerge` is off), `grant_scope` (no active
grant names the repository) or `automatic_merge_not_allowed` (the recorded
lane profile forbids it), and `guarded_path` with the matched `paths` when no
approving binding review names the delivered head. With no hold the merge is
`pending` under the covering `merge_grant`. Each `operator_brain.action` Event
for the Build adds a `brain_action` effect with its `action`, `event_id` and
`status`: `autopilot_grant` names the goal-delegation Decision id,
`approval_rule` the approve-and-remember rule id that ratified it,
`owner_answer` the owner's answer on its authorization or ratification card
(`pending` while unanswered), and `hard_constraint` `enforcement_floor` with
the floor `paths` for a denied action. Reading writes nothing. An unknown
Build returns `404 build.not_found`.

`GET /api/agent/v1/missions/{mission_id}/replay` returns a deterministic
reconstruction of the ordered mission artifact timeline, recorded execution
contexts, retained run-file metadata, per-node digest verdicts, whole-graph
chain verdict, and stable `replay_digest`. Mission-produced workflow Events are
part of the timeline. `canonical_state` and `displayed_state` use the same
reducer and settlement authorities as mission list and detail; the legacy
`mission_state` field remains a canonical-state alias. It performs no
state-root writes. Missing IDs return `404 mission.not_found`.

`GET /api/agent/v1/policy` returns the full typed owner-policy registry as a
JSON object keyed by policy key. Each entry carries the effective `value`,
`default`, `type`, JSON-safe `bounds`, `category`, `description`, `risk_note`,
`requires_restart`, `safety_floor`, a boolean `modified` (value differs from
default), and `last_changed` — either `null` or
`{"actor":"…","at":"ISO-8601","old":…}` from the newest `policy.changed`
Event for that key. When the loaded policy file contains a rejected
constitutional override, that entry's `risk_note` includes the stable
`policy.safety_floor:<key>` or `policy.safety_ceiling:<key>` diagnostic.
Safety-floor keys are present and readable but refuse writes. They include
disabled load scaling, the closed tool-pollution allow-list,
writable/protected-path enforcement, independent review, and the original
product-identity floors; the review floor prevents waiving cross-vendor
selection, not the fast lane's skipping of the review phase; see
`workflow.guarded_paths`. `workflow.mode=fast` is the explicit owner-controlled
reduced-ceremony path; `gate.wall_clock_seconds` controls explicitly requested
full gates and accepts `0` for no arbitrary deadline. The browser route
`GET /api/v1/policy` returns the identical projection.

`GET /api/agent/v1/events?since={cursor}&limit={n}&mission_id={id}&kind={kind}`
returns a bounded page envelope in ascending Event ULID order. `since` is
exclusive; omit it (or use an empty value) to begin at the oldest available
mission-associated Event. `limit` defaults to 100 and must be between 1 and
500. The optional `mission_id` and exact Event-payload `kind` filters are
applied before the limit. Each entry is:

```json
{"cursor":"Event ULID","mission_id":"Mission ULID","event":{<raw Event node>}}
```

Association is resolved through asserted `Mission --executed_as--> Run
--produced--> Event` relationships. The complete response shape is:

```json
{
  "events": [ /* entries shown above */ ],
  "pagination": {
    "limit": 100,
    "returned": 100,
    "has_more": true,
    "next_cursor": "Event ULID",
    "truncated": true
  }
}
```

`truncated` and `has_more` are true only when another matching Event exists
beyond this page. `next_cursor` is the last returned Event cursor even when
`has_more` is false, because it is also the continuation cursor for a later
long poll. If no Event is returned it repeats the supplied `since` cursor, or
is `null` when no cursor was supplied. Pass it back as `since` to page or poll
without gaps or repeats. Event type, cursor, filters, ascending order, and the
bounded truncation probe execute in SQLite against the `(type, id)` index; the
server does not load Event history into Python.

If matching later events already exist the request returns immediately.
Otherwise it polls for approximately 25 seconds using an adaptive backoff,
then returns the same envelope with an empty `events` array. ULID lexical
ordering defines “later.”

## POST routes

Success responses have status `200` unless specified otherwise. Planning
submissions return a durable
`{"job_id":"…","status":"queued"}` acknowledgement immediately.
Agent API mutations derive their actor from the bearer principal. Any top-level
`actor` member is discarded as described above.

`POST /api/v1/work` is the browser Work-creation command. It uses the existing
durable queued-Idea path rather than adding a graph type:

```json
{"text":"Improve the first run","repo_root":"/repo","tags":["onboarding"],"actor":"brian"}
```

It returns status `201` with the normalized Work detail shape documented
above. Shared browser identity and double-submit CSRF checks run before this
command. Validation retains the durable Idea errors
`idea.text_required`, `idea.repo_root_required`, and `idea.tags_invalid`.

`POST /api/agent/v1/work` is the bearer-authenticated native twin. It accepts
the same `text`, `repo_root`, and optional string `tags`, ignores any supplied
`actor`, derives provenance from the authenticated principal, and returns the
same normalized Work detail with status `201`. `Idempotency-Key` replay binds
retrying clients to one append-only Work identity; changing the route or body
under the same key returns `409 idempotency_key_conflict`. Empty text or
repository and malformed tags return `400 invalid_request` without appending
an Idea.

`POST /api/v1/work/{work_id}/visual-versions` captures one immutable Visual
Version as an existing `Evidence` node and links it by `derived_from` to the
current Work source. The CSRF-protected body accepts bounded `title`, `summary`,
`source`, `view`, `preview`, `runtime`, `attribution`, and `structure` objects.
`source`
records the repository-relative paths and optional 40-hex Git commit;
the commit and every supplied path must exist in the Work repository at
capture time before the Version can claim code-restorable strength.
`preview` accepts at most 700,000 base64-decoded PNG, JPEG, or WebP bytes and
stores only their content-addressed descriptor in the graph. The response is
the normalized Version with status `201`. Optional `structure` accepts bounded
DOM, accessibility, and console text; Agent OS redacts secret-shaped values,
compresses the bytes into private content-addressed storage, and retains only
their descriptors in the graph. Repository mismatch, absolute or
parent-traversing paths, malformed view geometry, invalid runtime argv, and
unverified attribution shapes return typed `400 visual_history.*` errors.

Repositories may opt into automatic post-delivery capture with a tracked
`.agentos/visual-capture.json` manifest. Contract version 1 declares one
bounded preview-server argv containing an optional `{port}` placeholder and
one to six repository-local routes, viewports, readiness selectors, color
schemes, and reduced-motion preferences. When a Work-bound Build reaches a
stable reviewable delivery boundary, Agent OS starts the preview server and
Chromium inside verification containment: candidate and Git state are
read-only, only per-run scratch is writable, TCP is loopback-only, Unix IPC is
scratch-scoped, and external egress remains denied. Each successful target
appends an idempotent Visual Version linked to the exact Mission, Run, delivered
commit, changed-path evidence, browser identity, screenshot, DOM,
accessibility snapshot, and console output. A missing manifest is a constant-
cost no-op. Capture failure appends a bounded `visual_capture_failed` Receipt
and never demotes or fails the delivered Build
(symbol: `agentos.visual_capture.capture_build_visuals`).

`POST /api/v1/work/{work_id}/visual-versions/{version_id}/known-good` takes an
empty body and appends an owner-created `Receipt`. Changing the designation
appends a new Receipt linked to the selected Version and `supersedes` the
previous marker; it never updates either Visual Version. Repeating the current
designation is idempotent. The response is the refreshed history envelope
with status `201`.

`POST /api/v1/work/{work_id}/visual-versions/{version_id}/restore` accepts a
required, client-stable `restore_token` of 1–200 visible ASCII characters. A
visual-only Version returns `409 visual_history.not_code_restorable`; an exact
commit missing from the recorded repository returns
`409 visual_history.source_unavailable`. Neither case deletes or rewrites
evidence. A valid request:

1. appends a restore-request Receipt bound to the Version and deterministic
   restore specification;
2. calls the existing owner-spec path against the currently observed
   repository identity;
3. creates a normal digest-bound `SPEC_READY` Mission/Build with only the
   recorded paths writable and with reset, rebase, force-push, and deletion of
   later history explicitly excluded;
4. appends a restore-started Receipt linked to both Version and Build.

The response has status `201` and includes the six-state Build projection plus
`next_action: "Review the new Build specification before it runs."` Restore
does not auto-approve or auto-run the Build. Replaying a successful token
returns the same Build with `idempotent: true`; a token whose prior attempt did
not finish returns `409 visual_history.restore_already_recorded`. Planning or
provider failure appends a failure Receipt and returns
`503 visual_history.restore_failed`.

`POST /api/v1/work/{work_id}/revisions` appends a successor Idea linked to the
current revision by `supersedes`; it never updates or deletes a graph node:

```json
{"base_revision_digest":"…","title":"Optional title",
 "content":{"sections":[{"heading":"…","body":"…"}],
            "draft_question":"What should stay true?"}}
```

It returns status `201` with the full Work detail. A stale digest returns
`409 work.revision_conflict` with the current revision. Repository changes are
not accepted, and Work that has begun planning returns `409 work.read_only`.

`POST /api/agent/v1/work/{work_id}/revisions` is the bearer-authenticated
native twin. It accepts the same revision digest, optional title, and bounded
Note/Canvas content, derives the actor from the authenticated principal, and
returns the same normalized Work detail with status `201`. It preserves the
same optimistic-conflict and read-only responses without requiring browser
cookies or CSRF state.

`POST /api/v1/work/{work_id}/suggestions/{suggestion_id}/accept` accepts
`{"base_revision_digest":"…"}`. The server recomputes the real suggestion,
appends an Idea revision containing its exact source reference, and returns
status `201` with `{"work":{...},"undo_available":true}`. Unknown or no-longer
available suggestions return `404 work.suggestion_not_found`.

`POST /api/agent/v1/work/{work_id}/suggestions/{suggestion_id}/accept` is the
bearer-authenticated native twin. It accepts the same revision digest, derives
the actor from the authenticated principal, and preserves the browser route's
append-only result and typed conflict, read-only, and not-found responses.

`POST /api/v1/work/{work_id}/undo` accepts
`{"base_revision_digest":"…"}` immediately after suggestion acceptance. It
appends another Idea revision restoring the preceding Work content; history is
not moved or deleted. An intervening edit or non-reversible head returns
`409 work.undo_unavailable`.

`POST /api/agent/v1/work/{work_id}/undo` is the bearer-authenticated native
twin. It derives the actor from the authenticated principal and returns the
restored normalized Work detail with status `201`.

`POST /api/v1/work/{work_id}/handle` is the shared Work product-action
boundary. Browser clients use shared identity and double-submit CSRF checks;
native clients may instead use a full-scope Agent API bearer credential. For
bearer requests, the actor is always derived from the authenticated principal
and any caller-supplied actor is discarded. For queued, Idea-backed Work it
requires the exact current `revision_digest`, starts the existing durable
`plan_queued_idea` job, and
returns status `202`:

```json
{"revision_digest":"…"}
```

```json
{"status":"planning_requested","job_id":"…","work_id":"idea-01…",
 "revision":{"id":"01…","digest":"…","number":2}}
```

The exact Work binding is copied into the Conversation and canonical Mission,
so the existing Mission digest and approval Decision bind the Work revision.
Stale revisions return `409 work.revision_conflict`.
When the Work already has a related Build it returns status `200` with
`{"work_id":"…","build":{"build_id":"build-01…","title":"…","status":"building","status_label":"Building"}}`
and does not start another job. Unknown Work returns `404 work.not_found`.
Work with no server-authoritative action returns the stable
`409 work.handle_not_actionable`. Decision choices continue to use the
existing Decision answer route; clients do not infer actions from lifecycle
state.

`POST /api/agent/v1/work/{work_id}/handle` is the Agent API twin of that
action. It takes the same body and returns the same payloads and statuses,
records the authenticated principal as the planning job actor, and runs inside
the Agent API idempotency envelope: repeating it with the same
`Idempotency-Key` replays the original response without starting a second job.
Typed errors also carry `service_code`.

### Semantic notification contract

`GET /api/agent/v1/notifications/preferences` requires bearer authentication
and returns the same preferences JSON as `GET /api/v1/notifications/preferences`
in the browser cockpit. It includes effective quiet hours and their current
boundary, delivery channels and registered push-device count, summary limits,
and event-tier behavior. Missing or invalid bearer tokens return `401`.

`GET /api/agent/v1/notification-targets/decision/{id}` and
`GET /api/agent/v1/notification-targets/build/{id}` require bearer
authentication and return the same status and JSON as the browser twin
`GET /api/v1/notification-targets/{decision|build}/{id}`. A notified client
asks either one why a Decision is closed before it shows the card. The read
writes nothing and resolves against current graph facts:

```json
{
  "build_id": "01KZMISSION…",
  "decision_id": "01KZDECISION…",
  "route": "/work#/builds/01KZMISSION…/decision/01KZDECISION…",
  "open": false,
  "state": "answered",
  "answer": {"choice": "approve", "approver": "owner", "channel": "ios",
             "answered_at": "2026-10-29T00:00:00.000Z"},
  "expiry": null
}
```

`state` is `open`, `answered` or `expired` for a Decision and `null` for a
Build, whose `decision_id` is also `null`. The earliest Answer closes the
card: `answer` names its choice, approver, channel and time. An Agent OS
withdrawal, or an unanswered card whose bound deadline passed, is `expired`
with `expiry` `{expires_at, withdrawn_at, reason}` (`reason` is
`expires_at_passed` for a passed deadline). `open` is false once any Answer
exists. An unknown id, or an id of the other kind, returns
`404 notification_target.unknown`; a Decision with no Build returns
`404 notification_target.unbound`. Missing or invalid bearer tokens return
`401` before the target is read.

Every Decision and routine attention payload built by
`agentos/attention.py` carries the server-owned semantic notification
contract. Channels project it; they do not invent copy. Contract version 2
adds a blockage-truth `tier`:

```json
{
  "contract_version": 2,
  "tier": "NEEDS-YOU",
  "action": "Review the decision",
  "reason": "A decision is waiting.",
  "consequence": "Work on the affected goal remains blocked until it is resolved.",
  "recommendation": "Review the evidence and choose.",
  "affected_goal": "Ship the hold-down",
  "controls": ["Review", "Revise", "Defer"],
  "title": "Approve mission scope",
  "decision": "01KZDECISION…",
  "mission_id": "01KZMISSION…",
  "surface": "builds"
}
```

`tier` is one of `BLOCKED` (recovery-kind Decisions:
`github_quota_recovery`, `pipeline_recovery`, `delivery_recovery`),
`NEEDS-YOU` (other open Decisions), or `FYI` (routine/terminal
`notify_state` members, queue-groom retirement Decisions, and digests). FYI
Decisions stay answerable in-product and enter the routine digest instead of
an immediate push. APNs priority follows the per-channel
tier table (`BLOCKED`→`10`, `NEEDS-YOU`→`10`, `FYI`→`5`). Decision
pushes are scheduled with a tier-dependent hold-down (BLOCKED effectively
immediate; NEEDS-YOU uses `notify.needs_you_hold_down_seconds`, 120–300s)
and re-checked at fire time so an answered Decision never pages. Push
title/body are brevity-budgeted; the full five-field document remains on
the in-app card and in `notification_payload`.

### Operator attention (`POST /api/agent/v1/attention`)

An out-of-process pager (the infra watchdog) raises one BLOCKED-tier
`operator_attention` acknowledge Decision per condition. Body:
`{"condition": "<[A-Za-z0-9_.-]{1,64}>", "message": "...", "title": "...",
"source": "...", "state": "tripped" | "cleared"}`. `tripped` (the default)
returns `{"status": "paged", "condition", "decision"}` and re-uses the open
card for the same condition; `cleared` withdraws the open card without a
push and returns `{"status": "clear", "condition", "withdrawn"}`.

### Consumer deep-link target contract

Decision notification payloads built by
`build_decision_notification_payload` (symbol:
`agentos.attention.build_decision_notification_payload`) carry flat deep-link
fields next to `tier` and `decision` — not a nested target object. The
owning mission id is resolved from the Decision payload or provenance in
`_decision_mission_id` (agentos/attention.py:329), and both recovery and
default branches set `mission_id` plus `surface: "builds"` through the
shared `target_context` dict (agentos/attention.py:345).

Pushes deep-link to `agentos://decision/<id>` or `agentos://mission/<id>`;
digests and review batches open the native app root.

The Work app route for a decision-targeted link is matched in
`route` (symbol: `route`) before the bare Build route
(agentos/web/work.js:1796). Loading that hash calls `loadBuildDetail` with
the decision id (agentos/web/work.js:1815). When the linked decision is
still the Build's open `current_action`, `buildDetailMarkup` marks the
action section `deeplinked` and sets `id="decision-target"`
(agentos/web/work.js:1030); `loadBuildDetail` scrolls that section into
view (agentos/web/work.js:1195). When the linked decision no longer
matches the open action, the same markup shows an explicit
already-resolved notice (class `build-action-resolved`, copy
"Already resolved") instead of silently omitting the action section
(agentos/web/work.js:1022). The operator cockpit's `#decision-<id>` /
`#mission-<id>` handling in `agentos/web/app.js` is left for direct
operator visits and is not the consumer landing path.

### Native push-device registration exception

`POST /api/v1/push/devices` is the one bearer-authenticated route outside the
`/api/agent/v1` namespace. It exists for the native app and does **not** use
cockpit cookies or CSRF. It requires the same `Authorization: Bearer
<AGENTOS_AGENT_TOKEN>` header and honors `Idempotency-Key` replay semantics.
The JSON body is:

```json
{
  "device_id": "ios-<stable client UUID>",
  "token": "<hex APNs device token>",
  "bundle_id": "com.btm.agentos",
  "environment": "sandbox"
}
```

`device_id` is 8–128 safe identifier characters, the token is bounded even-
length hexadecimal, `bundle_id` is a bounded reverse-DNS identifier, and
`environment` is `sandbox` or `production`. Missing/invalid authentication is
`401 unauthorized` (`503 agent_api_disabled` when the server token is not
configured); malformed input is `400 invalid_push_registration`.

Registration stores the normalized raw token only in
`<state_root>/operational.db`. It appends an `Event` with kind
`push.device_registered`, but immutable graph provenance contains only the
one-way token fingerprint, platform, and registration time. Operational rows
may be rotated or deleted independently of that fingerprint-only history. An
unchanged repost returns the existing current registration; rotation appends a
new Event connected to the old Event by the existing `supersedes` edge and
removes the prior raw-token row. The response contains registration ID, device
ID, bundle ID, environment, and a `created` boolean, but no token or token
fingerprint. Registration alone does not send notifications.

### GitHub webhook ingress exception

`POST /api/v1/github/webhook` is the sole public ingress and is not an Agent
API bearer-token route. It requires `X-GitHub-Delivery`, `X-GitHub-Event`, and
`X-Hub-Signature-256: sha256=<hex>`; the signature is a constant-time HMAC-SHA256
comparison over the exact request bytes using
`AGENTOS_GITHUB_WEBHOOK_SECRET`. Missing server configuration returns `503
github_webhook_not_configured`; missing or invalid authentication returns `401
github_webhook_signature_invalid`. Missing/malformed metadata, malformed JSON,
empty bodies, and bodies over 1,000,000 bytes return bounded `400` errors.

Authenticated `pull_request`, `check_suite`, `installation`, and
`installation_repositories` events are accepted. Each unique delivery appends
one sanitized `github.webhook` Event and atomically stores one mutable
operational delivery containing the normalized event/action, installation,
repository identity, and bounded raw JSON for a later consumer. The raw payload
is not placed in the immutable graph. The delivery ID is a durable unique key;
replays return success with `duplicate: true` without another delivery or
Event, including after restart. Authenticated unsupported event names return
success with `ignored: true` and are not persisted, avoiding GitHub retries.

Installation history is also the token-eligibility projection. Repository
adds/installation creation link numeric repository IDs to an installation;
repository removals and installation suspension/deletion make them ineligible.
There is deliberately no route here or elsewhere that returns an installation
token. Consumer-specific issuance and webhook-driven state changes are deferred
to the approved cutover mission; existing GitHub polling remains authoritative.

| Route | JSON request | Service operation |
| --- | --- | --- |
| `GET /api/agent/v1/roles` | — | List configured presets (read-only) |
| `GET /api/agent/v1/engine-mix` | — | Discover configured phase choices |
| `GET /api/agent/v1/policy` | — | Full typed policy registry projection |
| `GET /api/agent/v1/notifications/preferences` | — | Effective notification preferences (same as the browser read) |
| `POST /api/agent/v1/notifications/preferences` | `quiet_hours`, `quiet_hours_timezone`, `digest_max_count`, `digest_max_age_seconds` | Full-scope bearer saves caller/workspace overrides; omitted fields inherit installation policy until saved. Returns preferences with per-field `sources`: `person` or `installation`. Policy validation/refusal codes apply. |
| `GET /api/agent/v1/notification-targets/decision/{id}` | — | Current state of a notified Decision: `open`, `answered` with who and when, or `expired` with its deadline or withdrawal (same as the browser read `GET /api/v1/notification-targets/decision/{id}`) |
| `GET /api/agent/v1/notification-targets/build/{id}` | — | Route for a notified Build (same as the browser read `GET /api/v1/notification-targets/build/{id}`) |
| `POST /api/agent/v1/policy/{key}` | `{"value":…}` | `policy.set_value` |
| `GET /api/agent/v1/brain/status` | — | Current Brain epoch and per-role status; Operator includes its scoped assignment dashboard |
| `GET /api/agent/v1/debug/threads` | — | Live thread stacks of the serve process (read-only diagnostics; `kill -USR1` writes the same dump to `logs/thread-dumps.log`) |
| `GET /api/agent/v1/brain/thread` | — | `roles.assistant` conversation, `roles.operator` Goal Thread, and bounded read-only `previous` history |
| `GET /api/agent/v1/brain/ratification-grants` | — | `grants`: every approve-and-remember rule with action class, repository, use limit, uses, expiry, `active`, `invalidation_reason`, and `revoke_route`; browser twin `GET /api/v1/brain/ratification-grants`. Revoking is owner-only on the browser surface (`POST /api/v1/brain/ratification-grants/{grant_id}/revoke`) and records a permanent `owner_revoked` invalidation |
| `GET /api/agent/v1/delegations` | — | Read-only list of every delegation in force now: `delegations` rows for the authorized repository Autopilot grant, the non-manual `brain.decision_mode`, the active merge grant while `github.automerge` is on, each active approve-and-remember rule and each active or paused Brain goal. Each row carries `kind`, `id`, `scope`, `expires_at` (null when it never expires), `uses`, `use_limit` when one exists, and `revoke` `{method, route, body}` naming the existing owner route that withdraws it (rule revoke, merge-delegation `active: false`, policy `brain.decision_mode` `manual`, or the Brain message `/pause`, `/complete` for a paused goal). `learned_guidance` lists ratification streaks per repository and action class with `grants_authority: false`; they never appear as delegations. Browser twin `GET /api/v1/delegations` |
| `GET /api/agent/v1/questions` | — | Read-only list of every open owner question: `{questions, total, truncated}` with at most 50 `questions`, ordered BLOCKED, then NEEDS-YOU, then FYI, oldest `created_at` first within each group. Open Decision cards are `kind: "choice"`, grouped by `attention.notification_tier_for_decision`; planning conversations with no mission whose latest turn is a planner question batch are `kind: "text"`, in NEEDS-YOU. Each item carries `id`, `kind`, `tier`, `title`, `question`, `why_now`, `blocks` (the Build, project and Idea references it holds up), `options` (`id`, `label`, `effect`; empty for text), `suggested` (the card default), `consequence_if_ignored` and `created_at`, plus `decision_id` and `mission_id` or `conversation_id`. Every item also carries `can_answer` (boolean): whether this viewer's own answer route would accept an answer, by `questions.answer_refusal(kind, channel, writable)`. A read-only token, or a browser bearer without full scope, gets `false` on every item; a token without the owner mark gets `false` on owner-only Brain cards (`decision.owner_channel_required`); an owner-marked device gets `false` on goal ratification cards (`403 decision.browser_only`); planning items need only write access. When `can_answer` is false the item gives a plain `can_answer_reason` and `answer_at`, where to answer instead ("the owner's browser", "the owner's browser or a device the owner marked", or "the browser or a full-scope token"); both are `null` when it is true. `total` counts every open question and `truncated` is true when it exceeds 50. Browser twin `GET /api/v1/questions` |
| `GET /api/agent/v1/brain/grades` | — | Pure graph-derived mission grades recorded in the trailing seven days |
| `POST /api/agent/v1/brain/message` | `{"message":"…","agent_role":"assistant|operator","mode":"message|follow_up|steer","parent_turn_id":"optional prior Operator turn"}` | Record an Assistant question, Operator follow-up, append-only Operator branch steer, or Operator Goal command, including `/delegate-approvals` for a scoped grant and `/autopilot` for repository-owner-queued scope (planning, covered planner answers, ready Mission approvals, diagnosis-backed budgeted retries, and explicitly granted evidence-bound derived Ideas; delegation contract 2). Assistant requires `mode=message`; Operator does not accept casual Assistant chat. |
| `POST /api/agent/v1/brain/missions/{mission_id}/grade` | `{"verdict":"keep|reject","reasoning":"one sentence","delegated_by":"brian"}` | Record one append-only delegated-principal grade for a terminal mission; replay by the same authenticated grader returns the existing grade |
| `GET /api/agent/v1/repos` | — | Canonical linked and safe discovered repositories, with verified checkout aliases |
| `GET /api/agent/v1/repos/github` | — | Repositories visible to authenticated `gh` |
| `POST /api/agent/v1/repos/link` | `{"slug":"owner/repo"}` | Start clone/register job |
| `GET /api/agent/v1/repo-jobs/{id}` | — | Repository-link job status |
| `POST /api/agent/v1/ideas` | `{"text":"…","repo_root":"…","engine":"codex","execution_engine":"auto","review_engine":"claude","role":"docs-upkeep"}` | `new_idea` — repository refresh/refuse/staleness-unknown semantics below apply here too |
| `POST /api/agent/v1/specs` | `{"spec":{…complete mission body…},"repo_root":"…","execution_engine":"auto","review_engine":"claude","role":"…","allow_stale_base":false,"origin_idea":"optional Idea node ID"}` | `submit_spec` — owner-authored spec straight to SPEC_READY; repository identity is re-observed, never taken from the caller; no Oracle turn |
| `POST /api/agent/v1/work` | `{"text":"…","repo_root":"…","tags":["…"]}` | Create one append-only Work revision and return its normalized Work detail |
| `POST /api/agent/v1/work/{work_id}/revisions` | `{"base_revision_digest":"…","content":{"canvas":{"view":"canvas","items":[{"id":"section-0","x":24,"y":24}]}}}` | Append one optimistic Work revision with bounded Note/Canvas content |
| `POST /api/agent/v1/work/{work_id}/suggestions/{suggestion_id}/accept` | `{"base_revision_digest":"…"}` | Accept one current prior-art suggestion as an append-only Work revision |
| `POST /api/agent/v1/work/{work_id}/undo` | `{"base_revision_digest":"…"}` | Append one restoring Work revision immediately after suggestion acceptance |
| `POST /api/agent/v1/work/{work_id}/handle` | `{"revision_digest":"…"}` | Start planning for queued Idea-backed Work, or return its current Build or planning state |
| `GET /api/agent/v1/work` | — | Bounded Work product list (same as the browser read) |
| `GET /api/agent/v1/work/{work_id}` | — | Work product detail (same as the browser read) |
| `GET /api/agent/v1/builds` | — | Bounded Builds product list (same as the browser read) |
| `GET /api/agent/v1/builds/{mission_id}` | — | Build product detail (same as the browser read) |
| `POST /api/agent/v1/backlog` | `{"text":"…","repo_root":"…","tags":["…"],"requirements":[{"id":"R1","text":"…"}]}` | `queue_idea` (no Oracle call); `requirements` is optional |
| `POST /api/agent/v1/backlog/{idea_id}/plan` | `{"engine":"codex","execution_engine":"claude","review_engine":"auto","role":"compliance"}` | `plan_queued_idea` |
| `POST /api/agent/v1/backlog/{idea_id}/retire` | `{"reason":"delivered elsewhere"}` | `retire_idea` |
| `POST /api/agent/v1/projects` | `{"brief":"…","repo_root":"…","requirements":[{"id":"R1","text":"…"}],"groups":[{"title":"…","requirements":["R1"],"depends_on":[],"after_ideas":[],"text":"…"}],"tags":["…"]}` | `queue_project`: checks that every requirement is in exactly one group and each group depends only on earlier groups, then queues the project Idea and one child Idea per group |
| `GET /api/agent/v1/projects?limit=25&cursor=…` | — | Stored project summaries only, open first then newest `last_change_at`: `{projects, next_cursor}`; `limit` 1–50 (default 25); a bad `limit` or `cursor` is `400` `project.limit_invalid`; browser twin `GET /api/v1/projects` |
| `GET /api/agent/v1/projects/{project_id}` | — | `project_progress`: each child Idea with `waits_for` and its latest three Builds, and every requirement's ledger status (`delivered`, `open`, `deferred`, `unknown`) plus `progress_status`, `detail` and `build_id`; browser twin `GET /api/v1/projects/{project_id}` |
| `POST /api/agent/v1/backlog/{idea_id}/defer` | `{"requirements":["R3"],"reason":"…"}` | `defer_requirements`: a queued Idea's open requirements become deferred with the reason; the Idea retires as "Delivered except deferred requirements" when none stay open (symbol: `agentos.idea_queue.IdeaQueue._append_defer`) |
| `GET /api/agent/v1/conversations/{id}/readiness` | — | the readiness-correction record of a planning conversation, newest first: blocking checks, corrective instruction, restored fields, outcome |
| `POST /api/agent/v1/conversations/{id}/reply` | `{"message":"…","expected_conversation_id":"optional exact current head","amendments":{"phase_controls":{"review_engine":"codex"}}}` | `reply`; structured controls publish a revised proposal or record a readiness continuation without a provider call |
| `POST /api/agent/v1/jobs/{job_id}/retry` | `{}` | retry the stored request |
| `POST /api/agent/v1/jobs/{job_id}/reconcile` | `expected_version` | settle fenced planning output without replay or execution |
| `POST /api/agent/v1/jobs/{job_id}/dismiss` | `{}` | dismiss a permanently invalid failed job |
| `POST /api/agent/v1/missions/{id}/approve` | `{"digest":"…","base_commit":"…","override_preflight":false,"preflight_override_reason":"…"}` | `approve` |
| `POST /api/agent/v1/missions/{id}/run` | `{}` | `start_run` |
| `POST /api/agent/v1/questions` | `{"title":"Which storage?","context":"The export needs durable storage.","blocks":{"mission_id":"Build node ID","idea_id":"Idea node ID"},"options":[{"label":"Existing storage","effect":"Keep exports together in the existing store.","suggested":true},{"label":"New storage","effect":"Keep exports in a separate new store."}]}` | Full-scope write: `201 {decision_id, options: ["option_1", "option_2", …]}`. Creates one `owner_question` Decision in NEEDS-YOU. Title, context and every option's label and effect must be non-empty strings; 2 to 4 options, at most one with boolean `suggested: true`. `blocks` must name at least one existing Mission (`mission_id`) or Idea (`idea_id`); both may be supplied, and every supplied reference must have the right type. The context becomes `question`; the suggested option id becomes `default`, or null. Records `decides` edges to the named nodes and notifies. Invalid bodies return `400 owner_question.invalid` without writes. No browser raise route. |
| `GET /api/agent/v1/decisions/{id}` | — | Shared browser decision detail: an open card returns `open: true` and its packet; an answered card returns `open: false` and `settlement`, including `choice`, `note`, approver and time. Missing cards return 404. |
| `POST /api/agent/v1/decisions/{id}/answer` | `{"choice":"…","note":"optional answer note","override_preflight":false,"preflight_override_reason":"…"}` | `answer_decision`; raised owner questions record the offered choice and note. Repeated answers are refused with `decision.already_answered`, and unoffered choices with `decision.choice_invalid`, without another Answer. A goal ratification card from an owner-marked device is refused first with `403 decision.browser_only` and nothing recorded |
| `POST /api/agent/v1/missions/{id}/cancel` | `{"superseded_by":"…","reason":"…"}` (state-dependent optional fields; with `superseded_by` from a non-terminal state, `reason` is `{"tag":"…","note":"…"}`) | `cancel` |
| `POST /api/agent/v1/missions/{id}/retry-run` | `{}` | `retry_run`, or raises one `kind: "recovery_unpark"` Decision if the mission is parked |
| `POST /api/agent/v1/missions/{id}/retry-pipeline` | `{}` | `retry_pipeline`, or raises one `kind: "recovery_unpark"` Decision if the mission is parked |
| `POST /api/agent/v1/missions/{id}/retry-delivery` | `{}` | `retry_delivery` |

Both idea and spec submission refresh the registered canonical checkout
selected from the repository registry before repository identity/base is
stamped — a checkout that is not a registered, linked clone passes through
untouched. Refresh is a bounded `git fetch origin <default-branch>` followed
by a fast-forward-only update, with three outcomes: a clean fast-forward (or
an already-current checkout) lets the submission proceed on the refreshed
head; a fetch that succeeds but cannot fast-forward means the checkout has
diverged from its origin default branch, and the request fails with
`repository.submission_base_diverged` — `detail` names the canonical path,
the local head, and the origin head, and the checkout is left exactly as it
was; a fetch that fails (network or credential trouble, including an
unconfigured or unreachable remote) never blocks submission — GitHub
availability must never stall it — and the response instead carries
`"staleness_unknown": true` to record that freshness could not be proven. For
spec submission only, set `allow_stale_base` to the boolean `true` to skip
the refresh entirely and deliberately submit against the checkout's current
(possibly older) base.

For an owner-authored Codex run, set `execution_engine` to `codex` and
`spec.model` to an explicit model such as `gpt-6.1-sol`. The model is included
in the routing decision and approval digest and passed to the executor.
Malformed model names or a model pin without explicit Codex selection are
rejected before graph writes. Omitting the model preserves policy routing;
model-generated proposals cannot set this owner override. Model availability
still depends on the installed CLI and account.

### Named execution hosts

An owner-authored spec may pin execution to a declared host with
`spec.execution_host`. For example, this otherwise complete submission requests
`jamburgr` for its approved execution:

```json
{
  "spec": {
    "goal": "Document the widget",
    "outcome": "The widget contract is documented",
    "why": "Keep clients aligned with the widget contract",
    "included_scope": ["Add the widget contract to docs/widget.md"],
    "excluded_scope": ["No runtime changes"],
    "success_criteria": ["docs/widget.md describes the widget contract"],
    "writable_paths": ["docs/widget.md"],
    "verification_commands": [["python3", "-m", "unittest", "tests.test_docs_consistency", "-v"]],
    "limits": {"timeout_seconds": 900, "max_files": 2, "max_diff_lines": 100},
    "execution_host": "jamburgr"
  },
  "repo_root": "/absolute/repository",
  "execution_engine": "codex",
  "review_engine": "claude",
  "role": "docs-upkeep",
  "allow_stale_base": false
}
```

The pin is part of the approved Mission. The named host must be declared for
the selected execution engine, must advertise the spec's platform requirement,
and must have a matching native catalog checkout binding for this repository.
If the host is missing, ineligible, unavailable, or lacks that native binding,
the Mission remains `APPROVED` and queued with its admission reason; placement
does not silently fall back to another host.

If `execution_host` is omitted, empty, or `"local"`, placement is automatic:
local and every declared host advertising the selected engine and platform are
scored by current load. Local receives the bounded warm-affinity preference;
a genuinely less-loaded remote can still win. Remote candidates must also pass
their probe and launch-canary gates. Thus `"local"` means automatic placement,
not a hard local-only pin.

The spec's `execution_host` is the requested host. Only the observed Run's
`execution_host` together with its native `placement` binding proves where
execution happened. A pre-run display value, or CI merely running on that
machine, is not execution evidence. Host selection grants no approval,
credential access, delivery, or merge authority.

`origin_idea` is optional on `submit_spec`. When present, it may name any
revision in one append-only Idea lifecycle; Agent OS resolves the canonical
root and current queued revision, records the standard `work_binding`, and
claims that revision with the planning Conversation instead of creating a
synthetic owner-spec Idea. Missing and non-Idea references return
`origin_idea.not_found` and `origin_idea.wrong_type`; retired, non-queued, or
live-claimed lifecycles return `origin_idea.retired`,
`origin_idea.not_queued`, or `origin_idea.already_claimed`. Validation and
claiming are atomic, so a rejected or losing concurrent submission appends no
Mission, Conversation, Decision, or synthetic Idea. A successful merge
retires the bound Idea lifecycle and cites both its Mission and merge memory.
Omitting `origin_idea` preserves the synthetic owner-spec Idea behavior.

An owner-authored spec can set `delivery.integrate_upstream: true` before
approval. This permits one supervised local integration continuation when
upstream changes conflict with the completed candidate. The flag is part of
the approved mission digest; omission grants no continuation. The continuation
uses the original engine/model, writable paths, limits and local capacity
checks. It cannot change the goal, widen scope, replay an uncertain launch, or
reuse a review of the old commit. Upstream changes outside the declared paths,
rewritten history, a second base change, missing approval, or unresolved
conflicts stop for recovery. Clean integration needs no extra model call.
Every resulting candidate receives fresh verification and review.

Temporary SSH observation and return failures retry with durable backoff for
up to five minutes without restarting the executor. Mission events show the
wait and recovery. Authentication, commit identity and Git rejection failures
remain explicit stops. Return first imports the exact candidate into a private
local Git reference; normal reviewed delivery remains the publication boundary.

A submitted spec body may declare `"deliverable_class": "move-only"` alongside
a `move_map` — `{"moves": [{"old_module":"…","new_module":"…","symbols":["…"]}],
"allowed_path_rewrites": [["…","…"]], "max_novel_lines": …}`, the same shape
`agentos/move_proof.py` consumes — to mark the mission as a mechanical code
relocation rather than an ordinary diff-judged deliverable. Preflight checks
this fail-closed: at approval time, before any candidate exists, only
base-tree violations (a declared old module or symbol missing from the
current tree) can block; a missing or malformed `move_map` on a `move-only`
spec blocks immediately. After the mission runs, the full move-proof verdict
applies against the candidate — smuggled content, an undeclared file change,
or a moved symbol that changed anything all block delivery.

Brain turns carry a standing persona and graph-side memory: every prompt includes the standing goal, a bounded tail of the owner<->brain thread, recent brain provenance, and a bounded mission projection, so conversation continuity survives provider and model switches. Responses may include an optional bounded `message` field (owner-facing prose, <=1200 chars) that is rendered as the Brain's reply and carried on authorization cards. While an authorization is pending, `report_only` conversation continues; operational proposals are held with a truthful reply. An answered (rejected or executed) proposal may be proposed again once the observed state digest changes.

Mission list and detail projections include `recovery_hint`, with exactly
`recommended_action` (`retry_run`, `retry_pipeline`, `retry_delivery`,
`continue`, `replan`, `close_out`, `cancel`, or null) and a human-readable `reason`.
Mission-backed fix-exhaustion decisions expose the identical contract. Clients
must render and execute only the single recommended action; they must not derive,
offer, or duplicate additional recovery controls. `continue` and `replan`
answer the projected recovery decision. `close_out` uses the existing mission
cancel operation with its projected, graph-validated `superseded_by` reference
(and a reason). A parked or unsafe recovery returns null while
retaining a useful reason. Two further null classes exist since 2026-08-25:
a run that ended on an explicit executor `Incomplete:` admission returns
null carrying the admission reason (replaying the stored result cannot
succeed for this class), and a FAILED mission whose retained candidate's
exact patch (`git patch-id --stable`, a bounded read-only probe of recent
`origin/main`) matches a post-base commit returns null reporting the
outcome as already delivered by that commit; inconclusive origin/main
evidence leaves the hint unchanged and raises no error
(symbol: `agentos.recovery_policy.recovery_eligibility`).

Before `POST /api/agent/v1/missions/{id}/retry-pipeline`, recovery also inspects
the latest verification evidence for the retained candidate. An unchanged
candidate that failed its commands returns `retry.verification_unchanged` and
a diagnosis explaining what must change. A repaired candidate returns through
the normal scope, verification, review, and receipt checks. Missing dependency
failures are rechecked against the selected verification runtime; a dependency
that remains unavailable cannot be treated as fixed. A later successful
verification supersedes an older failure for this diagnosis. Existing owner
approval, finality, and native recovery claims remain required.

A mission whose run succeeded on a remote host (SSH or Fly) and then parked
in `RECOVERY_REQUIRED` because the artifact sync or the candidate handoff
failed keeps its candidate: the poll that saw the run succeed had already
fetched it into the core's repository (`refs/agentos/incoming/<run>`) and
recorded that on the run (`candidate.collected`). For such a mission
retry-pipeline re-adopts the collected candidate when the ref still names
the recorded head (the mission moves `RECOVERY_REQUIRED -> RUNNING` on the
same run, then adoption and verification follow) and the engine does not
run again; the worker's artifacts are synced when it still answers. Without
a matching collected ref the command refuses as before and retry-run is the
route.

### Recovery from RECOMPOSE_BLOCKED

For `RECOMPOSE_BLOCKED`, `retry_pipeline` requires a retained, clean candidate
at its independently reviewed HEAD, with valid verification receipts. A changed
or dirty candidate is rejected with `retry.recompose_candidate_changed`.
The existing retry-pipeline endpoint transitions it to `DRAFT_READY` and
requests at most one fresh composition attempt under the delivery lock and
workflow version check. Existing delivery authority and provider fencing still
apply. Verification and independent review of the candidate are not replayed.
An unsuccessful attempt parks again in `RECOMPOSE_BLOCKED`; reads, polling,
and hints never authorize another attempt. Another attempt requires another
explicit request, even if the composition inputs have not changed.

A missing or unverifiable candidate is rejected with `recovery.action_ineligible`.
Its detail contains the requested action and a
`recovery_hint` explaining the observed problem and the required superseding
mission. Rejection changes neither the candidate nor its recorded evidence.
Changed content must be handled in that successor, not reverified in the blocked
mission. `cancel` remains available: provide a non-blank `reason` to the existing
cancel endpoint (MCP: `cancel_mission`), optionally with a validated
`superseded_by` reference. Close-out preserves recorded evidence and retires
open decisions through the existing cancellation transition.

The shared `recovery_hint.recommended_action` is `retry_pipeline` when eligible
and `cancel` otherwise, never null for `RECOMPOSE_BLOCKED`. The reason also
explains cancellation and manual-only recovery. Mission detail, compact API/MCP
responses, and the Build recovery projection used by Needs You and iOS retain
this recommendation and explanation. Existing retry controls use retry-pipeline;
consumers without a cancellation recovery control retain the explanation and
can use the existing cancel operation. No new client-specific operation exists.

If serve or the worker restarts while a mission is `VERIFYING` or `REVIEWING`,
startup observes the interrupted run but does not replay either stage. It
appends one `kind: "pipeline_recovery"` Decision for that exact run and pipeline
attempt. `resume` performs one explicit `retry_pipeline` action against the
surviving candidate; `defer` and an ignored Decision leave the Build paused.
A second restart does not create another Decision for the same interruption.

A mission parked after fix exhaustion is not a dead end. `retry_run` and
`retry_pipeline` against a parked mission no longer refuse outright: they
raise exactly one open `kind: "recovery_unpark"` Decision, bound to the
mission and to whichever of the two actions first requested it. While that
Decision is open, further retry calls (either route) return the same
Decision rather than opening a second one. It carries exactly two verbs:
`unpark` ("Unpark and retry") and `keep_parked` ("Keep parked"). Answering
`unpark` supersedes the parked disposition append-only — an Event records
the reason and the exact action, the prior park record on the mission is
never rewritten — clears the park, and invokes the originally requested
retry exactly once. Answering `keep_parked` closes the episode and leaves
the park untouched; a later retry call opens a fresh Decision. No path
unparks a mission without an explicit owner answer, and every other
recovery action against a parked mission keeps the existing flat refusal.

When `override_preflight` is true, `preflight_override_reason` is required. It
must be a trimmed, non-empty single line of at most 240 characters and is stored
verbatim on the immutable Answer. Ordinary approvals omit both override fields.
| `POST /api/agent/v1/memories` | `{"statement":"…","repo_root":"…","kind":"constraint","detail":"…","tags":["…"],"slug":"…","source_node_id":"…","mission_id":"…","supersedes":"…"}` | `record_memory` |
| `POST /api/agent/v1/landing-records` | `{"record": <agentos.release-record.v1>}` — a landing host's finalized green landing record; the core's deploy gate then runs only what that landing did not prove (`store_landing_record`; see docs/OPERATIONS.md "Gated once") | `store_landing_record` |

`record_memory` returns the raw Memory node it appended. `statement` and
`repo_root` are required; `kind` is `failure`, `decision`, or `constraint` and
defaults to `constraint`. There is no update or delete route: correct a memory
by recording a new one with `supersedes` set to the stale node's id, which
appends a `supersedes` edge and leaves the original in the graph untouched.
Rejected values (`memory.statement_required`, `memory.repo_root_required`,
`memory.kind_invalid`, `memory.tags_invalid`,
`memory.supersedes_wrong_type`) arrive as `409 service_conflict`, except a
missing `statement` or `repo_root`, which is `400 invalid_request`.

`POST /api/agent/v1/policy/{key}` sets one registry entry. The body requires
`value`; its actor is the authenticated principal. Success returns the updated
single-key projection object (same shape as one entry of `GET …/policy`)
and appends a `policy.changed` Event. Unknown keys, type mismatches, and
invalid enum/globs values return `400` with the stable codes
`policy.unknown_key`, `policy.type_mismatch`, `policy.enum_value`, or
`policy.globs_value`. Safety-floor keys return `403` with
`policy.safety_floor` and are never written. Retired automatic-fix and
continuation keys are unknown and return `400 policy.unknown_key`; failed
efforts can only be followed by a distinct owner-invoked recovery action.
This is the registry and persisted-override boundary. Unsafe values already
present in the policy file are rejected, the
constitutional default remains effective, and the read projection exposes the
rejection in that entry's `risk_note`.
The browser twin
`POST /api/v1/policy/{key}` uses the same body shape (without requiring
`actor` — the Tailscale login header is the actor, fallback `web`) and
requires the ordinary cockpit CSRF double-submit cookie/header pair.

Missing or empty required request fields and syntactically invalid JSON are
`400 invalid_request`. Values rejected by mission business rules are `409
service_conflict`.

Retirement requires a non-blank `reason`; missing or blank input is `400
invalid_request`. It accepts any Idea node in the lifecycle and resolves the
current supersession head. Success returns a newly appended raw Idea with the
existing content fields preserved, `status: "retired"`,
`retirement_reason`, and actor provenance. The new node points to the previous
head with the existing `supersedes` edge; older nodes and edges are unchanged.
Unknown IDs return `404 not_found` with `idea.not_found`; non-Idea IDs,
repeated retirement (`idea.already_retired`), and malformed lifecycle state
are `409 service_conflict`. An associated planning job already `queued` or
`running` rejects retirement with `idea.planning_active`.

For backlog planning, an unknown ID is `queued_idea.not_found`; a non-Idea ID
is `queued_idea.wrong_type`; an Idea not carrying queued status is
`queued_idea.not_queued`; and a superseded or Conversation-linked queue record
is `queued_idea.already_planned`. These appear as the `service_code` on the
standard `409 service_conflict` response, except an unknown graph object is
reported with HTTP `404 not_found`. Planning results are returned later in the
durable job record (`state`, `conversation_id`, `message`, and, for a proposal,
`mission_id` and `decision_id`).

Oracle planning inspects the repository before deciding whether clarification
is necessary. When the idea plus repository evidence already determine a
complete executable outcome, the first planning job proposes the Mission
immediately and records no interview. Otherwise that job returns `PLANNING`
with one visible, consecutively numbered batch of one to five questions. Each
question is limited to a decision that eliminates a materially different
scope, authority, risk, or product branch; discoverable details are not owner
questions.

Before the first planning turn, Agent OS runs the repository's canonical
verification command at the base commit in the clean planning checkout, under
the same seatbelt containment as verification proper, with one timeout. The
verdict (`pass`, `fail`, or `unknown` with a reason) is recorded as an
`oracle.verification_dry_run` Event and as `planning_verification_dry_run` on
the Conversation and the Mission, and the planner is told: a red base means
the Mission must make verification pass or say why that failure is out of
scope. Repositories whose canonical verification is the deploy gate itself
(`btmerr/agent-os-v1`) are skipped, as is any base that cannot be run
contained.

Before it asks or proposes, the Oracle may look: a `kind: "sense"` turn
(`read_file`, `list_dir`, `grep`, `git_log`, `git_show`; at most four looks
per effort) is answered by Agent OS read-only from the bound planning root,
recorded as an `oracle.sense` Event and as a Conversation turn, and the same
thread continues. For codex and claude, a first question batch that looked at
nothing gets one correction turn asking it to look first; whatever it returns
then stands.

The owner answers the whole batch through `POST
/api/agent/v1/conversations/{id}/reply`. The reply job supplies both the exact
recorded batch and the owner answer to the Oracle and asks for a proposal in
that job. If the Oracle asks again anyway, the new batch is recorded as its own
open round on the new Conversation head (`planning_interview.round` counts up
from 1 and `planning_interview.earlier` keeps the answered batches), so it can
be answered like the first one; no corrective turn runs silently. Any other
non-proposal answer to an interview ends with stable typed error
`oracle.interview_proposal_required`. A Brain answering under a repository
grant may answer at most three rounds per interview; after that the question
waits for the owner and the Brain opens a Needs You card
(`operator_brain.planning_question`, one per Conversation revision, withdrawn
by the Brain once the question is answered). The Mission payload records the final
`planning_interview` (batch, answer, round, earlier rounds) verbatim, so it is
covered by the Mission digest and remains traceable through the ordered
Conversation turns and `Conversation --proposes--> Mission` provenance. This
interview rule applies only before the first proposal; ordinary later
specification-revision
replies retain their existing behavior.

A structured planning amendment uses that same durable `reply` job with
`expected_conversation_id` equal to the current Conversation head and an
`amendments` object. `phase_controls` supports `execution_engine` and
`review_engine`; `scope` supports `writable_paths`, `included_scope`,
`excluded_scope`, and partial `limits` (`timeout_seconds`, `max_files`,
`max_diff_lines`). Omitted controls remain unchanged. Scope controls stay
authoritative during later model replies. An unchanged executor retains its
model and effort; an explicitly changed provider uses that provider's validated
default model. The service calls no provider for an amendment. It preserves the
Idea and Conversation history, rejects a stale head or active Mission, validates
the new proposal, and issues a fresh digest-bound approval. The prior approval
does not transfer. If the retained Agent OS spec fails readiness, the valid
controls remain on the new Conversation and the result is `PLANNING`, with a
typed `planning_continuation` describing the blockers. No Mission or approval
is published and the base is not silently changed. Continue that Conversation
with a normal planner reply; later proposals retain the controls and source
Mission lineage. The Operator board exposes the current Conversation head and
latest planning response even when it is not a numbered interview.
Operator amendments require explicit action authorization;
ordinary planning-answer and graduated correction grants do not authorize them.

Planning a retired lifecycle returns `queued_idea.retired`. Retrying an
associated failed planning job returns `planning.retry.idea_retired`; both are
`409 service_conflict` and occur before an Oracle call, attempt increment, or
new lifecycle append. The cockpit equivalents are CSRF-protected `POST
/api/v1/backlog/{idea_id}/retire`, `POST /api/v1/backlog/{idea_id}/plan`, and
`POST /api/v1/jobs/{job_id}/retry`, with the same lifecycle enforcement.

## Planning job lifecycle

Planning jobs move through `queued`, `running`, and terminal `done` or `error`
states. The complete request is committed before the Oracle is invoked.
Startup reconciliation launches accepted jobs that never began. A job found
running after restart is not silently replayed: it becomes an actionable error
with stable code `planning.interrupted_restart`, since provider completion and
spend are uncertain. Retry increments `attempt` and reuses the stored request.

Errors have shape `{"code":"…","detail":"…"}` with detail bounded to 1000
characters. Completed jobs expose the planner response as `result` (and
cockpit-compatible `view`). Job-scoped graph provenance lets completion or a
retry recover artifacts committed before a crash without appending duplicate
Ideas, turns, Missions, or Decisions.

The Oracle turn shape also carries a truthful way to end planning without a
Mission: `kind="already_satisfied"`, with `text` carrying the Oracle's
evidence that the idea's outcome is already delivered (a merged mission, a
prior commit — the same closest-prior-work evidence surfaced to it before
proposing). A planning job that finishes on such a turn reaches `status:
"done"` with a distinct `result.state: "ALREADY_SATISFIED"` (not
`SPEC_READY`) and no Mission or Decision is created; `result.idea_id` names
the origin Idea and `result.message` carries the evidence text verbatim.
Agent OS then auto-retires that Idea with the evidence text as
`retirement_reason` and actor `"oracle"`, through the same `retire_idea`
path the owner uses — so a doomed re-plan never gets queued behind
already-finished work, and no operator action is required. A benign race
against a prior or concurrent retirement of the same Idea
(`idea.already_retired`) is tolerated and never turns the job into an
`error` (symbol: `agentos.oracle.jobs.Jobs._retire_already_satisfied_idea`).

## Idempotency

Send an `Idempotency-Key` header on an authenticated Agent API POST (or push
device registration) to make retries safe. Within one state root, the key is
scoped to the authenticated principal and durably bound to the route and the
canonical JSON-body digest before authoritative mutation begins. Different
principals can reuse the same key without sharing results or reservations.
Equivalent JSON object key ordering and whitespace produce the same digest; a
different route or body with the same key returns `409
idempotency_key_conflict`.

Concurrent requests in one server process follow the reservation owner and
replay its exact HTTP status and JSON bytes without calling the service twice.
Completed responses remain replayable after restart. Authentication, identity,
body limits, and JSON parsing still run before replay.

Older unscoped reservations remain retained, but their owner cannot be proved.
A key found only in that older ledger returns `409 idempotency_incomplete`;
the server neither exposes its response nor assigns it to the next caller.
Inspect authoritative state before choosing a new key. No historical
reservation is deleted or silently retried during this migration.

A process failure can occur after authoritative state commits but before its
response is stored. A surviving pending reservation is never executed
automatically by a new process. It returns `409 idempotency_incomplete` because
the original mutation may have committed; the caller must inspect
authoritative state before choosing a new key. Effects already committed to the
durable workflow outbox continue through that outbox. Each effect receives one
delivery attempt: a failure records a durable receipt and requires an explicit
recovery choice instead of automatic replay. This request contract does not
claim exactly-once delivery by external providers: provider calls use their
documented stable delivery identity and at-least-once semantics.

## Best-of-N execution (not available)

A Mission runs one candidate. `best_of_n` is still a digest-bound boolean
payload field, separate from reasoning effort, and a non-boolean value is a
spec error. The native PostgreSQL runtime does not launch candidate cohorts:
an approved Mission with `best_of_n: true` stays queued with the reason
`queued: native candidate cohort requires migration` and never runs. Omit
the field, or set it to false, in a revised Mission. Prior failures never
change the candidate count.

## Execution roles

`role` is optional on immediate and queued planning and defaults to
`implementer`. Derive choices from `GET /api/agent/v1/roles`; selectable
alternatives are `docs-upkeep`, `infosec`, and `compliance`. `reviewer` and
unknown IDs return HTTP 400 `invalid_role` before an Oracle is invoked.
Proposal and mission responses include the selected preset snapshot and its
deterministic digest.

## Phase engines

Legacy `engine` remains the planning engine. Optional `execution_engine` and
`review_engine` accept a configured engine ID or `auto`. Invalid or unavailable
IDs, review-ineligible engines (grok, opencode, kimi, muse — the shared
`REVIEW_INELIGIBLE_ENGINES` authority), and an explicit executor/reviewer
match are rejected before an Oracle call. Durable jobs retry their exact stored request.
If automatic policy recommends an engine without a configured execution
adapter, the Mission records digest-bound `execution_mode: auto_fallback` plus
`execution_fallback_reason`; this is not an explicit routing override.
Mission/evidence responses distinguish requested review, actual review, and
fallback trail; all canonical phase choices are digest-bound.
# Execution-host projection

Mission list and mission detail records include `execution_host` (`local` for
legacy and local runs, otherwise the stable configured host name) and a
`host_context` object with `host`, `engine`, `pool`, `parked`, and a bounded
host-specific `failure`. The shallow browser and agent doctor routes defer host
enumeration and probing. Explicit local `agentos doctor` deep diagnostics
include the structured `hosts` block reporting configuration validity,
reachability, clock skew, clone/origin identity, runner compatibility,
branch-transfer readiness, and credential-free per-engine probe status. These
are read projections; no Agent API route grants a remote host graph, approval,
review, delivery, or merge authority.

### Explicit Build delivery

`POST /api/agent/v1/missions/{id}/deliver` takes `binding_digest` from the Build's
`delivery_action`. It requires an authenticated owner. The first action merges
the current verified, independently reviewed candidate through the existing
merge gate. Reload the Build before approving the separate publication action.
Changed candidates or destination configuration invalidate the binding. A
publication receipt is written only after the destination serves the recorded
merge's exact configured assets. This command does not grant automatic merge
or publication authority. The browser twin is `/api/v1/missions/{id}/deliver`.

Mission `delivery.endpoint` is `pull_request`, `merged`, or `live`. Candidate
criterion evidence and requested delivery completion are separate. Legacy
missions that explicitly request deployment in scope retain that obligation
in the read projection without changing their approved payload.

### Build review threads

`GET /api/agent/v1/builds/{id}/review-threads` returns
`{"head":"…","threads":[…]}`. Optional `?head=<revision>` reads threads at
that head; the default is the Build's current candidate revision. Repository
slug and root, base commit and current candidate come from the Build view.
Each thread includes its original line anchor, state, edit, `checked_at_head`,
`checks` and `checks_status`. The Build's `proof.verification` is attached as
a check row only when the requested head equals its candidate revision.
Recorded checks have status `fresh`; other heads or absent checks have
`checks: []` and status `missing`.

`POST /api/agent/v1/builds/{id}/review-threads` requires an owner-marked
principal and accepts
`{"path":"app.py","start":4,"end":5,"body":"Please explain this","request_id":"review-1"}`.
Lines are inclusive and numbered from 1 at the Build's candidate. Success
returns the stored comment. Repeating `request_id` returns the original
comment and appends nothing. The server supplies repository, base and head;
request values for those fields are ignored.

`POST /api/agent/v1/builds/{id}/review-threads/{thread}/mark` accepts
`{"state":"addressed","head":"<current candidate revision>"}` and returns
the stored mark. An agent may mark `addressed`; only an owner may mark
`resolved` or `reopened`. Comments' `author` and marks' `actor` come from the
authenticated principal. Body `author`, `actor` and `owner` values grant no
authority and are ignored.

Refusals include `error` and `detail` and append nothing: non-owner comments,
resolution or reopening return `403 review.owner_required`; stale marks
return `409 review.mark_stale`; unknown threads return
`404 review.thread_unknown`; unknown Builds return `404 build.not_found`.
Other `review.*` errors return 400, including `review.anchor_outside_file`
for a range outside the candidate file. The authenticated browser twins use
`/api/v1/builds/{id}/review-threads` and its `/{thread}/mark` suffix, with
CSRF-protected POST, the signed-in actor and the session's owner authority.
Agent POSTs also use the standard `Idempotency-Key` contract.

Review drafts are an owner's unsent comments on the Build's current
candidate. Every draft and feedback route requires an owner-marked principal.
Repository slug and root, base commit and candidate revision come from the
Build view, and the author is the authenticated principal. Body `author`,
`actor`, `owner`, `repository`, `base` and `head` values are ignored.

`GET /api/agent/v1/builds/{id}/review-drafts` returns
`{"head":"…","drafts":[…]}`: only the caller's drafts for the Build's
repository and candidate revision, oldest save first. Each draft has `draft`,
`repository`, `base`, `head`, `path`, `start`, `end`, `body`, `author`,
`request_id` and `at`.

`POST /api/agent/v1/builds/{id}/review-drafts` accepts
`{"path":"app.py","start":4,"end":5,"body":"Please explain this"}` and returns
the stored draft. Lines are inclusive and numbered from 1 at the Build's
candidate. One draft is kept per repository, head, path, range and author; a
later save of the same range replaces its body and keeps its `draft` id.

`POST /api/agent/v1/builds/{id}/review-drafts/{draft}/submit` turns the draft
into exactly one thread and returns the stored comment, as a
`review-threads` comment would. `POST
/api/agent/v1/builds/{id}/review-drafts/{draft}/discard` returns the removed
draft and creates no thread. Both remove the draft. Send `{}` as the body.

`POST /api/agent/v1/builds/{id}/review-feedback` accepts `{}` and returns
`{"head":"…","threads":["…"],"text":"…","already_sent":0}` for the open
threads at the Build's candidate revision. `text` is bounded revision text
with one `path:start-end: body` line per thread. Each thread is sent at most
once per head: a second send at the same head returns no threads and counts
them in `already_sent`. This route does not deliver the text to the coding
agent or start a revision.

Refusals include `error` and `detail` and write nothing to the thread or
draft store: a non-owner list, save, submit, discard or feedback returns
`403 review.owner_required`; a missing draft, or one by another author or
for another repository, returns `404 review.draft_unknown`; a range outside
the candidate file returns `400 review.anchor_outside_file`; unknown Builds
return `404 build.not_found`. Other `review.*` errors return 400. The
authenticated browser twins use `/api/v1/builds/{id}/review-drafts`, its
`/{draft}/submit` and `/{draft}/discard` suffixes, and
`/api/v1/builds/{id}/review-feedback`, with CSRF-protected POST, the signed-in
actor and the session's owner authority.

The `agentos review-thread comment` and `mark` commands require `--author`
and never read `$USER`. The command line holds no owner authority: it may
mark `addressed`, and a `resolved` or `reopened` mark is refused with
`review.owner_required` and writes nothing.

### Held tool calls

`GET /api/agent/v1/tool-interrupts` returns `{"tool_interrupts":[…]}` with at
most 1000 unexpired calls in `held`, `approved` or `paused` status, newest held
call first. Each entry has `interrupt_id`, `operation`, `arguments`, `digest`,
`status` and `expires_at` (Unix seconds). Settled and expired calls are omitted.
The list reads durable graph history and survives a server restart.

`POST /api/agent/v1/tool-interrupts/{id}/answer` requires an owner-marked
principal and a body such as
`{"answer_id":"phone-1","choice":"approve","digest":"sha256:…"}`.
The authenticated session supplies the actor; a body `actor` is ignored.
Choices are `approve`, `reject`, `cancel`, `message`, `edit`, `pause` and
`resume`; `message` accepts `message`, and `edit` accepts an `arguments` object
and creates a successor requiring fresh approval. Approve and resume require
the current digest. These routes only record answers through the shared
`tool_interrupts.answer` state machine; they never execute a tool call.

Success returns the interrupt state. Reusing an `answer_id` returns the
recorded state with `replayed: true` and appends no Event. A wrong approval
digest returns `409 tool_interrupt.digest_mismatch` and leaves the call held.
Other state-machine refusals also return 409. Refusal bodies include `error`
and `detail`. A non-owner principal returns `403 tool_interrupt.owner_required`,
a missing or blank answer id `400 tool_interrupt.answer_id_required`, an
unknown interrupt `404 tool_interrupt.unknown`, an unknown choice
`400 tool_interrupt.choice_unknown`, and invalid edit arguments
`400 tool_interrupt.arguments_invalid`; these refusals append no Event.
The authenticated browser twins are `/api/v1/tool-interrupts` and
`/api/v1/tool-interrupts/{id}/answer`, with CSRF-protected POST and the signed-in
owner as actor.

`GET /api/agent/v1/runs/{run_id}/tool-interrupts/stream` streams one run's held
calls as AG-UI events. Any authenticated principal may read it; a missing or
invalid bearer returns `401 unauthorized`. It selects the run's calls before
the 1000-call cap, so other runs' calls never crowd them out, and keeps the
same unexpired `held`, `approved` and `paused` calls in the same newest-first
order as the list. The response is `200` with
`Content-Type: text/event-stream; charset=utf-8`, `Cache-Control: no-store`
and a `Content-Length`. The body is finite: for each call it carries the
`RUN_STARTED`, `CUSTOM` (`name` `agentos.review`) and `RUN_FINISHED` events of
`review_surface.project_ag_ui`, one compact JSON event per `data:` line, each
frame ended by a blank line, then the response closes. It has no `event:` or
`id:` fields and no resume cursor; read it again to refresh. A run with no
open call, including an unknown run, returns an empty `200` body. Reading
appends no Event.

`POST /api/agent/v1/tool-interrupts/{id}/submit` records one offered review
message. The body is a button's `message` exactly as offered by the AG-UI
stream or an A2UI surface:
`{"protocol":"agentos.review.ag-ui.v1","interrupt_id":"…","action_id":"approve","binding_token":"sha256:…"}`,
with protocol `agentos.review.ag-ui.v1` or `agentos.review.a2ui.v1` and action
`approve`, `reject` or `cancel`. Echoed `actor` and `digest` strings are
ignored; the owner-marked principal is the actor, and the host supplies the
answer id and digest. The route delegates to `review_surface.submit`, which
records at most one answer and never executes the call; the run's existing
interrupt consumer executes an approved call. Success returns `200` with the
interrupt state.

Refusal bodies include `error` and `detail`, append no Event and execute
nothing. A non-owner principal returns `403 tool_interrupt.owner_required`. A
message naming another interrupt than the URL returns
`400 tool_interrupt.interrupt_mismatch`. Malformed messages return 400:
`review_surface.invalid_keys` for missing or extra keys,
`review_surface.invalid_type` for non-string values,
`review_surface.unknown_protocol` and `review_surface.unknown_action`. An
unknown interrupt returns `404 review_surface.unknown_interrupt`. A stale or
forged binding returns `409 review_surface.binding_mismatch`, an action the
current state no longer offers `409 review_surface.action_not_offered`, an
expired call `409 review_surface.expired`, and a message already recorded
`409 review_surface.replay` with `replayed: true`.
The authenticated browser twins are
`/api/v1/runs/{run_id}/tool-interrupts/stream` and
`/api/v1/tool-interrupts/{id}/submit`, with the signed-in session, a
CSRF-protected POST (`403 csrf_required` without it) and the session's owner
authority.

### Handoff summary

`GET /api/agent/v1/handoff` returns one read-only summary from retained graph
evidence, so a second operator can take over after a disconnect:
`{"schema":"agentos.handoff.v1","happened":{…},"held":{…},"in_doubt":{…},"next_action":{…}}`.
Every list is `{"items":[…],"total":n,"truncated":bool}` with at most 50
items.

- `happened.answers` lists the newest Decision Answers first, each with
  `decision_id`, `title`, `choice`, `approver`, `channel` and `at`;
  `happened.tool_calls` lists settled tool calls (`executed`, `not_applied`,
  `compensated`, `rejected`, `cancelled`, `superseded`, or `expired` for an
  open call past its expiry) with `interrupt_id`, `operation`, `run`,
  `status`, `actor` and `error`.
- `held.decisions` lists unanswered option-bearing Decisions oldest first,
  each with `decision_id`, `title`, `kind`, `options`, `created_at`,
  `expires_at` (the approval binding's deadline, or null) and `answer_route`
  (`{"method":"POST","agent":"/api/agent/v1/decisions/{id}/answer","browser":"/api/v1/decisions/{id}/answer"}`);
  `held.tool_calls` lists unexpired `held`, `approved` or `paused` calls with
  `interrupt_id`, `operation`, `run`, `status`, `digest`, `expires_at` and
  their tool-interrupt `answer_route`.
- `in_doubt.tool_calls` lists calls in `executing`, `in_doubt`,
  `compensating` or `compensation_in_doubt` with `interrupt_id`, `operation`,
  `run`, `status` and the recorded `error`.
- `next_action` has `kind`, `route` and `summary`. It names the newest
  in-doubt call (`reconcile_tool_call`, with `interrupt_id`, `operation` and a
  null route: observe the effect, never repeat the call), else the oldest held
  Decision (`answer_decision`, with `decision_id`, `title` and its answer
  route), else `none` with a summary directing the reader to `held.tool_calls`
  when open calls remain. Only an empty pending-work set says `Nothing is waiting.`
  This fallback does not authorize or execute a tool call.

Building the summary writes nothing; it never answers, reconciles or retries.
The authenticated browser twin `/api/v1/handoff` returns the same body.

### Progress activity

`GET /api/agent/v1/progress/activity` returns one page of the plain-language
activity log the worker writes to `<state_root>/progress/activity.sqlite3`:
`{"activity":[…],"pagination":{"limit":n,"returned":n,"has_more":bool,"next_cursor":"…","order":"…"}}`.
Each row has `id` (the source node's ULID), `at`, `kind`, `tone` (`neutral`,
`good`, `attention` or `failure`), `text`, `actor`, `subject` (`{"type","id"}`),
`project_id` and `build_id` (either may be null).

- With no cursor, or with `before=<id>`, rows below the cursor come newest
  first (`order: "newest_first"`). `next_cursor` is the oldest returned id
  when `has_more` is true, else null; pass it as the next `before`.
- With `since=<id>`, rows above the cursor come oldest first
  (`order: "oldest_first"`), and `next_cursor` is the newest returned id. If
  there is no newer row, the request waits up to 25 seconds for one and then
  returns an empty page whose `next_cursor` is the same `since`. These waits
  share the 32-waiter cap of `GET /api/agent/v1/events`; a request over the cap
  gets that empty page at once.
- `limit` is 1 to 50 (default 50). `project_id` and `build_id` keep only rows
  naming that project or Build; both may be given.

Each page is one read-only query ordered by `id`. A host whose worker has not
written the store yet returns an empty page and the server never creates it.
A `limit` outside 1..50 answers `400 progress_activity.invalid_limit`; a cursor
that is not a row id, or `before` together with `since`, answers
`400 progress_activity.invalid_cursor`; an empty or over-long filter answers
`400 progress_activity.invalid_filter`. An unreadable store answers
`503 progress_activity.unavailable`. The authenticated browser twin
`/api/v1/progress/activity` returns the same body.

### Owner effort

`POST /api/agent/v1/missions/{id}/owner-effort` records active minutes the owner
spent on one Mission. The body is
`{"minutes":15,"category":"review","note":"…"}`: `minutes` is a JSON integer from
1 to 600, `category` is one of `planning`, `review`, `approval`, `steering`,
`recovery` or `other`, and `note` is optional text. It requires an owner-marked
principal; the authenticated principal is the recorded actor. Each call appends
one Event of kind `owner.effort` with a `derived_from` edge to the Mission and
returns `{recorded, mission_id, status, entries, minutes_by_category,
total_minutes}`. Entries cannot be edited or deleted.

`GET /api/agent/v1/missions/{id}/owner-effort` returns the same read without
`recorded`: `entries` oldest first (`id`, `at`, `actor`, `minutes`, `category`,
`note`), `minutes_by_category` with every category (`null` where nothing was
recorded) and `total_minutes`. A Mission with no entries reads
`status: "unrecorded"` with `total_minutes: null`, never 0; minutes are never
estimated from approval or transition timestamps.

Refusals record nothing and name the cause: `owner_effort.minutes_required`,
`owner_effort.minutes_not_integer` and `owner_effort.minutes_out_of_range`
(400), `owner_effort.category_required` and `owner_effort.category_unknown`
(400), `owner_effort.note_invalid` (400), `owner_effort.owner_required` (403) and
`owner_effort.mission_not_found` (404), as `{"error":"…","detail":"…"}`. The
cockpit twin is `/api/v1/missions/{id}/owner-effort` (GET, and CSRF-protected
POST recording the signed-in owner). On the host,
`agentos effort record <mission_id> --minutes N --category C [--note TEXT]` and
`agentos effort show <mission_id>` print the same JSON.

### Escaped defects

`POST /api/agent/v1/missions/{id}/escaped-defects` records a defect discovered
after merge against its introducing Mission. The JSON body is
`{"description":"Export drops the last row."}`. Description must be non-empty
text of at most 2000 characters; surrounding whitespace is trimmed. The caller
must have full scope and an owner-marked principal. The authenticated principal
supplies `actor`, and the server supplies recording time `at`; caller-supplied
actor or time fields cannot override them. The Mission must have canonical
`MERGED` state and an `agentos` merge Receipt with a non-empty commit SHA for
its current, linked Run. Acceptance is not required to record a defect.

Each successful POST returns `200 {recorded, mission_id, entries, count}` and
atomically appends one Event of kind `mission.escaped_defect` with a
`derived_from` edge to that Mission. `recorded` contains `id`, `at`, `actor`
and `description`. Entries are append-only and separate from owner effort;
each POST records one defect, including multiple defects on one Mission.
The existing `Idempotency-Key` behavior applies to retried requests.

`GET /api/agent/v1/missions/{id}/escaped-defects` requires authentication
(read-only scope suffices) and returns `{mission_id, entries, count}` with
entries oldest first. A Mission without recorded defects returns an empty
list and count 0. Previously recorded defects remain readable if the Mission
is subsequently superseded. Both routes use existing project selection and
membership checks.

Refusals record no defect: `400 escaped_defect.description_invalid`,
`403 escaped_defect.owner_required`, `404 escaped_defect.mission_not_found`
(also for an ID of another node type), and `409 escaped_defect.merge_required`
for missing canonical merge state or Receipt evidence. Responses use
`{"error":"…","detail":"…"}`; authentication and project access failures
use the existing Agent API errors.

The scoreboard's `escaped_defects` block contains `recorded_defects`,
`accepted_outcomes` and `defects_per_accepted_outcome`. Its denominator is the
same non-superseded, owner-accepted Mission cohort used by
`director_effort.owner_effort`, within the report's scope. The numerator
counts every recorded defect linked to that cohort; unaccepted, superseded
and out-of-scope Missions contribute neither defects nor denominator.
The rate is count divided by accepted outcomes, or `null` for an empty
cohort; it can exceed 1. Zero defects means none recorded, not proof that
the outcomes were defect-free. The next computation includes new recordings.
Native snapshot reports inherit this calculation; served reports retain
their existing refresh schedule and observation age.

### Owner-judged false blocks

`POST /api/agent/v1/missions/{id}/false-blocks` records an owner's judgment
that a recorded refusal was a false block. The body is
`{"source":"review","refusal_id":"Review artifact ID","explanation":"The fixture was stale."}`.
`source` must be `gate` or `review`; `explanation` must be non-empty text of
at most 2000 characters, with surrounding whitespace trimmed. Full scope and
an owner-marked principal are required. The server derives `actor` from the
authenticated principal and `at` from its clock, ignoring body overrides.

For `review`, the artifact must be a binding Review with `approve: false`,
linked by `reviewed_by` from a Run linked to this Mission by `executed_as`.
Checkpoint and shadow reviews do not qualify. For `gate`, it must be a
Receipt with `effect: "prospective_merge_gate"` and a non-empty, non-`green`
`disposition`. Its `run` must identify a Run of this Mission, and its
`receipt_of` edge must target a PullRequest linked from that same Run by
`delivered_as`. Missing, non-refusal and foreign Mission artifacts cannot
be recorded. Historical Runs qualify; merge or acceptance is not required.

A successful POST returns `200 {recorded, mission_id, entries, count}`.
`recorded` and each entry contain `id`, `mission_id`, `source`, `refusal_id`,
`explanation`, `actor` and `at`. A new judgment atomically appends an Event
of kind `mission.false_block` with `derived_from` links to both the Mission
and refusal artifact. Judgments are append-only. Submitting the same
Mission/refusal pair again returns the original entry without changing its
explanation, actor or time, or increasing the count, even without an
`Idempotency-Key`. This records a judgment; it grants no approval and changes
no gate or review verdict.

`GET /api/agent/v1/missions/{id}/false-blocks` requires authentication
(read-only scope suffices). It returns `{mission_id, entries, count}`, oldest
first, deduplicated by refusal ID. An unrecorded Mission returns an empty
list and count 0. Both routes use existing project selection and membership
checks; historical judgments remain readable after Mission supersession.

Errors record nothing: `400 false_block.source_invalid`,
`400 false_block.explanation_invalid`, `403 false_block.owner_required`,
`404 false_block.mission_not_found` (including a different node type),
`404 false_block.refusal_not_found` (missing or invalid refusal ID), and
`409 false_block.refusal_invalid` (wrong source, non-refusal or unrelated
artifact). These use `{"error":"…","detail":"…"}`; authentication and
project access failures retain the existing Agent API errors.

The scoreboard's `false_blocks` block reports `recorded_false_blocks`,
`scored_missions`, `false_blocks_per_scored_mission` and
`basis: "owner_recorded"`. Its denominator is exactly the Mission cohort
counted by `totals.missions`, including unmerged Missions. Missions outside
the supplied report rows and rows without a graph Mission contribute
neither numerator nor denominator. Each Mission/refusal pair counts once;
multiple refusals on one Mission count separately. The rate is count divided
by scored Missions, or `null` for an empty cohort, and can exceed 1. Zero
means no false blocks recorded, not proof all refusals were correct. This
metric is separate from owner-intervention cause counts. New computations
include new judgments; native snapshot reports retain their usual refresh
schedule and observation age.
