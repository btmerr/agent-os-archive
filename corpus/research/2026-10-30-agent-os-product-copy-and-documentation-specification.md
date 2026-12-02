---
title: Agent OS product copy and documentation specification (PX02)
source: repo synthesis against commit d1f49ddd81f8f255f9ca4bf09415e455351d56fb with corpus references linked inline
fetched: 2026-10-30
reverify: 30
topics: product-copy, vocabulary, message-inventory, documentation, tutorial, recovery-copy, api-reference, cli-reference, mcp-reference, example-verification, comprehension, self-service-lifecycle, planning
kind: research
corpus_status: current
applies: planning
---

# Agent OS product copy and documentation specification

## Summary

PX02 is the roadmap entry "Ship consistent product copy and complete cross-surface documentation". It comes from the delivery row "Product-wide copy and developer documentation" in `corpus/research/2026-09-30-agent-os-product-experience-delivery.md` and the review table in `corpus/reviews/2026-09-30-agent-os-product-experience-review.md`. This document is the planning specification. It changes no code, template, native string, CLI help text, API error payload or MCP tool description. Each change it describes is a numbered follow-on mission in "Staged delivery program", and each needs its own approval.

Repository references use commit `d1f49ddd81f8f255f9ca4bf09415e455351d56fb`. The fetched date records this synthesis. It does not record a check of any outside source.

What exists today:

- One copy module, `agentos/product_copy.py`, holds the Program child, evidence, failure, action and Needs You copy. It also holds `consumer_title`, the one title reducer that Work, Builds, Library and notifications share.
- One Build-state ladder, `agentos/product_core.py`, reduces the fifteen Mission lifecycle states to six product states: Building, Needs you, Ready to review, Finished, Couldn’t finish and Stopped.
- One blocked-work explanation, `explain_recovery` in `agentos/build_product.py`. It maps recorded reasons to eight categories with fixed "what happened" and "what needs attention" copy. The web Builds view renders it. This is the C04 reuse point.
- One first-result path, `agentos setup check` and `agentos setup demo` in `agentos/setup_readiness.py`, described in `docs/INSTALL.md`. This is the E22 reuse point.
- A glossary in `docs/GLOSSARY.md` and a claim lexicon in `docs/CLAIM_LEXICON.md`. The lexicon already rules that product copy must use a defined claim term and not a stronger synonym.
- Reference prose in `docs/AGENT_API.md` and `docs/MCP.md`. `tests/test_docs_consistency.py` mechanically checks route and tool coverage in those files against the code.

What is missing, and what PX02 delivers in stages:

1. A single governed vocabulary. It ties each product word to one backend concept and one preserved machine code. It names the aliases a surface may show. It names the internal words a surface must not show.
2. A message inventory per surface. It covers web, native, CLI, API errors, MCP tool descriptions, help and notifications. Every message states four things: the consequence of the action, the completion level reached, who is billed, and how to recover.
3. A documentation set. It covers the first-result tutorial, failure and recovery copy, task guides, versioned API/CLI/MCP references, and explanations of authority and completion.
4. Example verification. Every executable example runs against a disposable fixture. Machine-readable and prose examples are checked against each other. Comprehension of next action, billed party and completion state is tested.
5. A documented self-service lifecycle: install, work, recover, update and leave. It uses only commands the repository implements.

Coordination: PX03 (`01M3TCDWT3J85P2TP87V578XFS`) owns the Work and Build contract across API, MCP and terminal clients (`agentos/work_cli.py`, the PX03 block in `agentos/mcp.py`). PX02 is coordination only with PX03. PX02 writes the words and documents the contract. It does not change routes, tool names, request fields or exit codes.

## Vocabulary and message inventory

### Governing rules

- One product term names one backend concept. When two surfaces need different words for the same concept, the vocabulary lists the alias, and the machine code stays the same.
- Machine codes are preserved verbatim. These include Mission states, `ServiceError.code` values, reducer keys, CLI exit-code names, MCP tool names and route paths. Copy may translate a code. It never renames, removes or reuses one. Clients must keep working against the code, never the label.
- Claim words (verified, reviewed, contained, isolated, signed) follow `docs/CLAIM_LEXICON.md`. A surface must not say "secure", "safe", "guaranteed" or "isolated" unless the lexicon term and its enforcing component apply to that exact run.
- An internal word that is not in the table below (overseer, envelope, gate lane, ratchet, bundle, graph node) stays out of owner-facing copy. It may appear in diagnostics that are labelled as diagnostics.

### Vocabulary table

| Product term | Backend concept and source module | Surfaces where it appears | Preserved machine code or alias |
| --- | --- | --- | --- |
| Work | Idea graph node plus its revision digest, projected by `agentos/work_product.py` | web Work, native WorkView, `agentos work find/show/create/revise`, MCP `list_work`/`show_work`/`create_work`/`revise_work` | node kind `Idea`; id prefix `idea-`; alias "idea" in CLI `agentos idea` and the glossary |
| Build | Mission graph node (`agentos/mission.py`, `agentos/mission_contract.py`), projected by `agentos/build_product.py` | web Builds, native MissionDetailView, `agentos work follow/result`, MCP `list_builds`/`show_build` | node kind `Mission`; field `mission_id`; CLI alias `build_id` (`_ALIASES` in `agentos/work_cli.py`); glossary alias "mission" |
| Plan (draft) | Mission state `DRAFT`, then `PLANNING` while the Oracle writes the spec (`agentos/mission_contract.py` `MissionState`) | web Build detail, `agentos show`, MCP `show_mission` | `DRAFT`, `PLANNING`; product state `building` |
| Plan ready for approval | Mission state `SPEC_READY` with a live open approval Decision (`agentos/product_core.py` `build_state`) | web Needs you, native DecisionCardView, notifications, `agentos decisions` | `SPEC_READY`; product state `needs_you` |
| Approved | Mission state `APPROVED`; approval binds the mission digest and base commit (`agentos/mission.py` `mission_digest`) | web, native, CLI `agentos approve`, MCP `approve_mission` | `APPROVED` |
| Building | Mission states `RUNNING`, `VERIFYING`, `REVIEWING`, `WAITING` reduced by `build_state` | all Build lists and details | product state `building`; label "Building" |
| Ready to review | Mission state `DRAFT_READY`: the draft pull request is open and not merged | web, native, notifications (`agentos/notification_state.py`), CLI result | `DRAFT_READY`; product state `ready_to_review`; receipt `overall` `draft_ready` |
| Finished | Mission state `MERGED`, or `ALREADY_SATISFIED` recorded without a new change | all surfaces | `MERGED`, `ALREADY_SATISFIED`; product state `finished`; receipt `overall` `merged` or `already_satisfied` |
| Couldn’t finish | Mission states `FAILED`, `RECOVERY_REQUIRED` | all surfaces, notifications | product state `couldnt_finish`; label keeps the typographic apostrophe |
| Stopped | Mission state `CANCELLED`, or superseded | all surfaces | `CANCELLED`; product state `stopped`; receipt `overall` `stopped` |
| Blocked (recomposition) | Mission state `RECOMPOSE_BLOCKED` (`agentos/program_admission.py`) | Program views only | `RECOMPOSE_BLOCKED`; Program child state `blocked` |
| Role | Packaged role preset (`agentos/roles.py`, `agentos/role_presets.json`) | approval card, CLI `agentos roles`, MCP `list_roles` | preset ids `implementer`, `docs-upkeep`, `infosec`, `compliance`, `reviewer` |
| Files it may change | Mission field `writable_paths`, enforced by write containment and the `writable_paths.violation` scope check | approval card (`agentos/decision_packet.py` "affected"), Build detail, blocked copy | field `writable_paths`; glossary alias "writable paths"; blocked category `scope_denied` |
| Approval fingerprint | Mission digest plus action digest (`agentos/approval_binding.py` `action_digest`) | approval card, CLI `agentos approve`, MCP `approve_mission`, `revise_work`, `handle_work` | `approval.digest_mismatch`, `approval.expired`, `approval.policy_moved`, `approval.authority_revoked`, `approval.governance_changed`, `approval.binding_missing`; field `revision_digest`; glossary alias "digest" |
| Decision | `Decision` graph node, answered by an `Answer` node (`agentos/graph.py`), with packet context from `agentos/decision_packet.py` | web Needs you, native DecisionCardView, notifications, `agentos decisions`, MCP `list_decisions`/`answer_decision` | node kind `Decision`; `decision.already_answered`; Needs You priorities `P1`–`P4` |
| Receipt | `Receipt` graph node and the outcome receipt from `agentos/outcome.py`, with the completion certificate read by `agentos/completion_view.py` | Build result, evidence pack, CLI `agentos work result/proof`, MCP `evidence_pack` | claim names `candidate`, `pull_request`, `merged`, `deployed`, `verified`, `independently_reviewed`, `owner_accepted`; claim statuses `confirmed`, `failed`, `not_recorded`, `not_applicable` |
| Review | `Review` graph node from the binding reviewer, with evidence states in `agentos/review_evidence.py` | Build detail, receipt, web review panels | node kind `Review`; finding states `checked`, `uncertain`, `unchecked`; lexicon term `independently-reviewed` |
| Proof | Evidence pack (`agentos-evidence-pack` format) and `Evidence` nodes | `agentos work proof`, MCP `evidence_pack`, web proof spine | format `agentos-evidence-pack`; field `pack_digest` |
| Accept result | Owner acceptance event `outcome.accepted` (`agentos/result_acceptance.py`) | web Build result, MCP `accept_result` | claim `owner_accepted`; it has no delivery effect |
| Retry Build / Resume verification / Retry delivery | Recovery actions `retry_run`, `retry_pipeline`, `retry_delivery` (`_RETRY_ACTIONS` in `agentos/build_product.py`) | web Builds, `agentos retry`, `agentos work recover`, MCP `retry_pipeline` | action codes unchanged; CLI alias `recover` means `retry_pipeline` only |
| Blocked reason | `explain_recovery` categories (`agentos/build_product.py`) | web Builds, native detail, notifications | `external_effect_uncertain`, `approval_stale`, `scope_denied`, `authentication_expired`, `quota_exhausted`, `service_offline`, `verification_failed`, `unknown` |
| Who pays | Payment route per phase slot (`agentos/payment_routes.py` `engine_route`, `mission_payment_view`) | approval card `payment_routes`, Build explanation `cost` (`agentos/build_explanation.py`) | route kinds `provider_allowance`, `api_charges`, `unknown`; `agentos_charges` basis `self_hosted`; `infrastructure` basis `host_costs`; schema `payment-routes.v1` |
| Request replay | Idempotency reservation (`agentos/idempotency.py`) for the Agent API | API reference, CLI `--request-id` | header `Idempotency-Key`; errors `invalid_idempotency_key`, `idempotency_key_conflict`, `idempotency_incomplete` |
| Page of results | Cursor pagination (`agentos/work_product.py`, limits in `agentos/product_core.py`) | `list_work`, `list_builds`, `agentos work find` | fields `pagination`, `next_cursor`, `has_more`; error `work.cursor_invalid`; `DEFAULT_LIMIT` 50, `MAX_LIMIT` 100 |

Two collisions must be resolved in copy without changing codes:

- "recover" names three different things. `agentos work recover` resumes verification (`retry_pipeline`). `agentos recover restore` restores a checkpoint (`agentos/storage/recovery_restore.py`). The governance `recover` command replaces owner credentials (`agentos/governance_cli.py`). Copy and references must always qualify the word: "resume verification", "restore a checkpoint", "replace owner credentials". The command names stay as they are.
- "Build" and "mission" name the same record. Owner surfaces say Build. Operator, CLI and API references say "Build (mission)" the first time in each page, then use the code name the route uses.

### Message inventory per surface

Each row names the message family, where its text lives today, and the codes it must keep.

| Surface | Message family | Current source | Preserved codes |
| --- | --- | --- | --- |
| Web | Build state label and detail | `agentos/product_core.py` `BUILD_STATE_LABELS`; `_state_detail` in `agentos/build_product.py`; rendered by `agentos/web/work-builds.js`, `agentos/web/work.js` | product state keys |
| Web | Blocked explanation ("What happened", safe work, next action) | `explain_recovery` in `agentos/build_product.py` | blocked categories, `retry_*` actions, next-action kinds `reconcile`, `recovery_action`, `decision`, `replan`, `not_recorded` |
| Web | Program child, evidence, failure and action copy | `agentos/product_copy.py` | reducer keys |
| Web | Completion summary and gaps | `agentos/completion_view.py` `summary`, `gaps` | proof types `review`, `command`, `browser`, `device`, `owner`, `live` |
| Native (iOS) | Labels and details | Server-projected Build payloads decoded by `apps/ios/AgentOS/API`, shown in `apps/ios/AgentOS/Screens/ConsumerViews.swift`, `MissionDetailView.swift`, `DecisionCardView.swift` | Swift literals exist for chrome only; state words come from the server |
| CLI (`agentos work`) | Summaries, failure documents | `COMMANDS` and `_failure_document` in `agentos/work_cli.py` | schema `agent-os.work-cli` version string, `EXIT_CODES` names `success`, `usage`, `unauthenticated`, `stale_revision`, `not_found`, `server_rejection`, `unreachable` |
| CLI (operator) | Subcommand help | `agentos/cli.py`, `agentos/setup_readiness.py`, `agentos/governance_cli.py` | subcommand names |
| API errors | Error bodies | `agentos/server.py`, `ServiceError` in `agentos/errors.py` | both bodies in use: `{"error": code, "detail": ...}` and `{"error": {"code": ..., "detail": ...}}` (for example `planning.job_not_found`) |
| MCP tool descriptions | `description` per tool | `TOOLS` in `agentos/mcp.py`; prose in `docs/MCP.md` | tool names and `inputSchema` field names |
| Help | Readiness lines and install guide | `agentos setup check` lines `ready`, `check`, `MISSING`; `docs/INSTALL.md`; `docs/GLOSSARY.md` | readiness words |
| Notifications | State notifications and engine alerts | `agentos/notification_state.py` `state_payload`, `engine_alert`; tiers in `agentos/attention.py`; APNs delivery in `agentos/push.py` | `kind` `engine.unhealthy`, `event_class`, state codes |

There is no dedicated in-product help center today. "Help" means the readiness report, the install guide, the glossary and CLI `--help`. Follow-on missions must not describe a help center the code does not ship.

### Message rules

Every owner-facing message that offers or reports an action carries these four parts. A part may be omitted only when the table below says it does not apply.

1. **Action consequence.** Say what the action changes and what it leaves alone. Use `PROGRAM_ACTION_COPY` as the pattern: `consequence` is required for every authority-changing or destructive action, and `requires_confirmation` is true for those. A read-only action has no consequence. Recovery actions must say what repeats and what does not, as `_RETRY_ACTIONS` already does ("Resume verification repeats verification and review on the saved candidate. The run is not repeated."). When the outcome of an external effect is uncertain (`external_effect_uncertain`), the copy never offers a repeat.
2. **Completion level.** Name the highest level the receipt confirms and nothing above it. In order: candidate recorded, verified, independently reviewed, delivered (draft pull request open, `DRAFT_READY`), merged, deployed, accepted by the owner (`owner_accepted`). "Delivered" and "accepted" are different levels. Delivered means a pull request exists. Accepted means the owner recorded `outcome.accepted` on that exact result digest. Accepting has no delivery effect, and delivering does not imply acceptance. When the requested delivery endpoint (`pull_request`, `merged` or `live`) is further than what is recorded, the copy says what is still needed, as `completion_view.summary` does ("Candidate proof is separate from requested delivery. Still needed: ...").
3. **Cost or billed party.** Name who is billed for each phase slot, using the route kinds from `agentos/payment_routes.py`. `provider_allowance` means the operator's own provider subscription allowance. `api_charges` means metered API charges to the operator's provider account. `unknown` is shown as "not known" and never guessed. Agent OS's own charges are shown as none for a self-hosted install (`agentos_charges` basis `self_hosted`). Infrastructure cost is shown as "your host costs, not measured". A price estimate (`docs/COST_MODEL.md` API-equivalent projection) is labelled as an estimate of token value, never a quote or a cap. This specification sets no price and no plan name.
4. **Recovery.** Name the next safe action, or say plainly that none is recorded. Use the next-action kinds from `_blocked_next_action`. Say what stays saved. Never invent a retry the server's eligibility verdict did not grant.

Errors follow the same rules. Each error message has a code (preserved), one sentence on what happened, one sentence on what is safe, and one next step. A CLI failure document keeps `code`, `status`, `message` and `payload`. On `stale_revision` it keeps `current_revision`.

## Documentation set

The set has six parts. Each names its source of truth, so prose cannot drift from code.

### First-result tutorial (reuses E22)

E22 (`01M3SYPPJBYHXYKZWWK8P87GQG`, "Install, readiness and first verified result") already ships the path: `agentos setup check`, then `agentos setup demo`, as described in `docs/INSTALL.md` sections 3 and 4. The demo needs no credentials, no model and no network. It writes evidence (both commits, the diff digest, both check results) to `evidence.json` when `--keep` is given. The tutorial reuses that path and does not fork it.

- Step 1: run `agentos setup check`, read each `ready`/`check`/`MISSING` line, and fix the gaps it names.
- Step 2: run `agentos setup demo --keep` and read the failing-then-passing check in `evidence.json`.
- Step 3: map the demo to a real Build. A coding engine writes the change inside write containment. A different engine reviews it. Delivery opens a draft pull request, which is `DRAFT_READY`, shown as "Ready to review".
- Step 4: start `agentos serve`, queue Work, approve the plan, and read the receipt's completion level.

The tutorial states which steps need credentials. Steps 1 and 2 need none. Steps 3 and 4 need an engine sign-in and a GitHub sign-in. The tutorial does not promise a hosted service.

### Failure and recovery copy (reuses C04)

C04 (`01M3T43MEWTDRA6Y5M8F594QKX`, "Explain blocked work and recovery in plain language") is implemented as `explain_recovery` and `_BLOCKED_COPY` in `agentos/build_product.py`. The recovery guide is a reference generated from that table. It has one entry per category: what happened, what needs attention, what stays saved, and the next-action kind. It also includes the three retry actions and what each repeats. Copy changes go into `_BLOCKED_COPY`. The guide is regenerated from it, so the code stays the single source.

### Task guides

One short guide per owner task. Each names the surfaces and codes it touches:

1. Queue Work and get a plan (`create_work`, `handle_work`; `DRAFT`, `PLANNING`, `SPEC_READY`).
2. Read an approval card and approve exactly (writable_paths, role, payment routes, approval fingerprint; `approve_mission`).
3. Revise Work after a stale revision (`revise_work`, `stale_revision`, `current_revision`).
4. Follow a Build to its result (`agentos work follow`, `show_build`, `explain_build`).
5. Read proof and the completion level (`agentos work proof`, `evidence_pack`, receipt claims).
6. Answer a Decision (`list_decisions`, `answer_decision`, `decision.already_answered`).
7. Recover blocked work (blocked categories, `retry_run`, `retry_pipeline`, `retry_delivery`).
8. Accept a result, or ask for changes (`accept_result`, `agentos work request-changes`).
9. Stop a Build (`cancel_mission`; what stays recorded).

### Versioned references

- **API reference.** `docs/AGENT_API.md`, versioned by the `/api/agent/v1` prefix (`AGENT_API_PREFIX` in `agentos/mcp.py`). Each route entry gets one success example, one error example with its code, one `Idempotency-Key` replay example for writes (first call, identical replay, `idempotency_key_conflict` with a different body, `idempotency_incomplete` after an interrupted write), and one pagination example for list routes (`limit`, `cursor`, `next_cursor`, `work.cursor_invalid`). The reference documents both error body shapes that exist today. It does not promise a unified shape until a follow-on mission ships one.
- **CLI reference.** A new `docs/CLI.md`, versioned by the `agent-os.work-cli` schema and `API_VERSION`. It is generated from `COMMANDS` in `agentos/work_cli.py` (summary, example, method, path, revision field) and `EXIT_CODES`. It covers the operator commands that the self-service lifecycle uses.
- **MCP reference.** `docs/MCP.md`, generated per tool from `TOOLS` (name, description, input schema), with the same error, replay and pagination examples as the API, because each Work tool forwards to an API route.

Each reference names the version it describes. When a version changes, the old page is kept, with a pointer to the new one.

### Authority and completion explanations

- **Authority.** Explains who may do what. Approval binds an exact digest and base commit. writable_paths bounds the change. A role preset sets the instructions. The binding reviewer can block. A merge needs a merge grant. Every `approval.*` refusal code is listed with its meaning. Claim words follow `docs/CLAIM_LEXICON.md`.
- **Completion.** Explains the levels in "Message rules" item 2, the receipt claims, and the criterion proof types in `agentos/completion_view.py`. It also explains why "verified on main now" does not prove a historical candidate.

### Coordination with PX03

PX03 (`01M3TCDWT3J85P2TP87V578XFS`) is coordination only. PX02 documents the routes, tools and exit codes PX03 defines. A PX02 mission that finds a contract gap records it for PX03 and does not change the contract.

## Example verification

### Disposable fixtures

- Every executable example in a reference or guide is a JSON record. It has an id, a surface (`api`, `cli` or `mcp`), the request (argv, or method, path, headers and body), the expected status or exit code, and the expected response keys. The prose example is rendered from the same record.
- Examples run against a fresh Agent OS state root under `AGENTOS_STATE_ROOT` in a temporary directory, with a throwaway git repository built the same way `agentos setup demo` builds one. The fixture is created per test and removed after it.
- API and MCP examples call the server handler in process, or call the CLI with a stub transport, as `tests/test_work_cli.py` and `tests/test_mcp.py` already do. No example opens a network connection, uses a real engine, or needs a credential. An example that needs a principal uses one created inside the fixture state root and never written to the document.
- Replay examples run each write twice with the same `Idempotency-Key` and assert byte-identical responses. They then run it with a different body and assert `idempotency_key_conflict`.
- Pagination examples seed more rows than `limit` and follow `next_cursor` to the end.

### Keeping machine-readable and prose examples in agreement

- One record per example is the source. The prose block in the document is checked to match it. A mismatch fails the docs gate, and the doc is what changes (the rule in `tests/test_docs_consistency.py`).
- Every machine code in a document must exist in code. The check extracts codes from the vocabulary table and the references and compares them with the code's own tables: Mission states from `mission_contract.MISSION_STATES`, product states, blocked categories, `EXIT_CODES`, MCP tool names, and route paths from the server route tables.
- Every MCP tool description and CLI summary is compared with the reference entry. Any word on the forbidden internal list (see "Governing rules") fails the check.
- Documents carry no credential-shaped strings. The existing secret-shape checks in the corpus tests apply to references too.

### Comprehension checks

Automated checks run on projected payloads. For each Build fixture state (one per product state, plus each blocked category), the projected Build payload and its rendered copy must answer three questions without a transcript:

1. **Next action.** Is there exactly one primary next action (or an explicit "none recorded")? Does it match the server's recovery verdict?
2. **Billed party.** For each phase slot, is the payment route kind shown, with `unknown` shown as not known?
3. **Completion state.** Is the highest confirmed completion level named, with nothing above it claimed, and with delivered kept apart from accepted?

A moderated human comprehension study, with participants reading the same fixtures and answering the same three questions, is an owner decision (see "Decisions needed"). The automated checks do not stand in for it, and no follow-on mission may report it as done.

### What examples must not do

Examples must not contain a real or realistic credential, a bearer value, a provider key, or a GitHub token. A placeholder such as `<token>` is used instead. Examples must not describe a hosted Agent OS service, a sign-up flow, a billing portal or a support desk, because the repository implements none of these for customers. The hosted core in `agentos/core_release.py` is the owner's own deployment and is not a customer offer.

## Self-service lifecycle

Every step uses a command the repository implements today. The copy for each step states the consequence, what is billed, and how to undo it.

| Step | Commands | What the copy must say |
| --- | --- | --- |
| Install | `pip install -e '.[postgres]'`, `agentos setup check`, `agentos setup demo` | What is missing and the exact fix. The demo needs no credentials and costs nothing. Which later steps need engine and GitHub sign-ins. |
| Work | `agentos serve`, then Work in the web or native app; `agentos work create/decide/follow/result/proof`; `agentos approve` | What approval binds (digest, base commit, writable_paths, role). Which engine is billed by which route per phase. The completion level reached. |
| Recover | Blocked explanation; `agentos retry`, `agentos work recover` (resume verification), Decision answers | The blocked category in plain words, what stays saved, what repeats, and that an uncertain external effect is never repeated. |
| Update | `git pull && pip install -e '.[postgres]'`, restart `agentos serve`; roll back with `git checkout <commit>` and restart | Schema changes are additive, so state before the update stays readable. To return the data too, restore a checkpoint (`agentos checkpoint export`, `agentos recover restore`, `agentos recover activate`). |
| Leave | Stop `agentos serve`; remove LaunchAgents with the install tools; move the state directory aside; delete the checkout | Agent OS keeps history, and removal archives it. Where the state directory is (`agentos setup check` prints it). Open pull requests stay on GitHub. Provider subscriptions are the operator's own and are not ended by leaving. |

The lifecycle guide reuses `docs/INSTALL.md` sections Update, Roll back and Remove, and does not restate them. It adds one line each on export before leaving (`agentos checkpoint export`) and on revoking principals (`agentos principal revoke`) before deleting the state root.

## Staged delivery program

Each mission below is a separate approval. Each has at most 6 writable files, names its test modules, and depends only on the missions listed. Only existing test modules are extended, so no mission adds a test module or edits `tests/gate_manifest.json`. A mission that touches a guarded path runs in the guarded lane.

1. **Vocabulary registry.** Add a frozen vocabulary table (term, backend concept, codes, aliases, forbidden internal words) and raw Mission-state copy to the copy module. Bring the glossary into line with it.
   - Files: `agentos/product_copy.py`, `docs/GLOSSARY.md`, `tests/test_product_core.py`, `tests/test_claims.py`.
   - Tests: `tests.test_product_core`, `tests.test_claims`.
   - Depends on: none.
2. **Message contract helper.** Add one helper that composes consequence, completion level, billed party and recovery for a Build payload from `outcome`, `completion_view` and `payment_routes` facts, with no new lifecycle logic.
   - Files: `agentos/product_copy.py`, `agentos/build_product.py`, `tests/test_build_product.py`, `tests/test_builds_api.py`.
   - Tests: `tests.test_build_product`, `tests.test_builds_api`.
   - Depends on: 1.
3. **Notification copy.** Route state notifications and engine alerts through the vocabulary and message contract. Keep `kind`, `event_class` and state codes.
   - Files: `agentos/notification_state.py`, `agentos/attention.py`, `tests/test_state_notifications.py`, `tests/test_attention.py`.
   - Tests: `tests.test_state_notifications`, `tests.test_attention`.
   - Depends on: 2.
4. **Web copy adoption.** Render the message contract in Builds and Work, and qualify every "recover" label.
   - Files: `agentos/web/work-builds.js`, `agentos/web/work.js`, `agentos/web/work-state.js`, `tests/test_build_product.py`, `tests/test_builds_api.py`.
   - Tests: `tests.test_build_product`, `tests.test_builds_api`.
   - Depends on: 2.
5. **Native copy adoption.** Decode and show the message contract fields on iOS, with contract fixtures.
   - Files: `apps/ios/AgentOS/Screens/MissionDetailView.swift`, `apps/ios/AgentOS/Screens/ConsumerViews.swift`, `apps/ios/AgentOSContractTests/ContractDecodeTests.swift`, `tests/test_ios_contract.py`.
   - Tests: `tests.test_ios_contract`; the Swift contract tests run on a macOS host and are reported separately.
   - Depends on: 2. It coordinates with PX03 for payload fields.
6. **CLI and MCP description copy.** Apply the vocabulary to `COMMANDS` summaries and MCP tool descriptions. Keep names, fields and exit codes.
   - Files: `agentos/work_cli.py`, `agentos/mcp.py`, `docs/MCP.md`, `tests/test_work_cli.py`, `tests/test_mcp.py`, `tests/test_docs_consistency.py`.
   - Tests: `tests.test_work_cli`, `tests.test_mcp`, `tests.test_docs_consistency`.
   - Depends on: 1. It coordinates with PX03.
7. **API error body alias.** Add the nested `error.code` form alongside the flat `error` string on the Work and Build routes, keep both, and document them.
   - Files: `agentos/server.py`, `agentos/errors.py`, `docs/AGENT_API.md`, `tests/test_work_product_api.py`, `tests/test_builds_api.py`, `tests/test_docs_consistency.py`.
   - Tests: `tests.test_work_product_api`, `tests.test_builds_api`, `tests.test_docs_consistency`.
   - Depends on: 1. It is guarded, and PX03 must agree before it lands.
8. **Executable example harness.** Add example records and a runner that executes them against a disposable state root and repository, and checks prose blocks against records.
   - Files: `tools/doc_examples.py`, `tests/fixtures/doc_examples.json`, `docs/AGENT_API.md`, `docs/MCP.md`, `tests/test_docs_consistency.py`.
   - Tests: `tests.test_docs_consistency`, `tests.test_idempotency`.
   - Depends on: 6, 7.
9. **CLI reference.** Generate `docs/CLI.md` from `COMMANDS` and `EXIT_CODES`, with error, replay and pagination examples from the harness.
   - Files: `docs/CLI.md`, `tools/doc_examples.py`, `tests/fixtures/doc_examples.json`, `tests/test_work_cli.py`, `tests/test_docs_consistency.py`.
   - Tests: `tests.test_work_cli`, `tests.test_docs_consistency`.
   - Depends on: 8.
10. **First-result tutorial and task guides.** Write the tutorial over the E22 path and the nine task guides, with every command checked by the harness.
    - Files: `docs/TUTORIAL.md`, `docs/GUIDES.md`, `docs/INSTALL.md`, `tests/fixtures/doc_examples.json`, `tests/test_setup_readiness.py`, `tests/test_docs_consistency.py`.
    - Tests: `tests.test_setup_readiness`, `tests.test_docs_consistency`.
    - Depends on: 8.
11. **Recovery and authority references.** Generate the recovery guide from `_BLOCKED_COPY` and `_RETRY_ACTIONS` (C04), and write the authority and completion explanations.
    - Files: `docs/RECOVERY.md`, `docs/AUTHORITY.md`, `agentos/build_product.py`, `tests/test_build_product.py`, `tests/test_cli_recovery.py`, `tests/test_docs_consistency.py`.
    - Tests: `tests.test_build_product`, `tests.test_cli_recovery`, `tests.test_docs_consistency`.
    - Depends on: 2, 8.
12. **Comprehension checks and lifecycle guide.** Add per-state fixtures that assert next action, billed party and completion state on projected payloads, and add the export and principal-revocation lines to the lifecycle guide.
    - Files: `tests/fixtures/doc_examples.json`, `docs/INSTALL.md`, `tests/test_build_product.py`, `tests/test_product_smoke.py`, `tests/test_docs_consistency.py`.
    - Tests: `tests.test_build_product`, `tests.test_product_smoke`, `tests.test_docs_consistency`.
    - Depends on: 2, 10.

Missions 3, 4, 5 and 6 can run in parallel after their dependencies. Mission 7 is the only one that changes an API payload. External publication of any of these documents (a public site, a package index page or announcement copy) is not part of this program. It is a separate owner decision.

## Decisions needed

1. **External publication.** Whether, where and when any reference, tutorial or guide is published outside the repository. This is a separate owner decision, and no mission above publishes anything.
2. **Unified error body.** Whether mission 7's nested `error.code` alias becomes the documented primary form in a later API version, and when the flat form is deprecated. This needs PX03 agreement.
3. **Human comprehension study.** Whether to run a moderated study on the three comprehension questions, with whom, and what pass bar applies. The automated checks in mission 12 do not replace it.
4. **Billed-party wording.** Confirm the plain-language wording for `provider_allowance`, `api_charges` and `unknown`, and confirm that Agent OS charges are shown as none for self-hosted installs. This specification sets no price.
5. **The "recover" command name.** Whether to keep three meanings of `recover` with qualified copy (this specification's default), or to add clearer command aliases in a later mission while keeping the existing names working.
6. **Glossary authority.** Whether `docs/GLOSSARY.md` becomes generated from the vocabulary registry in mission 1, or stays hand-written and checked against it.
