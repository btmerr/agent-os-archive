# Agent OS features

DO NOT HAND EDIT. Rendered from `agentos/feature_registry.py:FEATURES` and
`ROADMAP`, and checked against them by `tests/test_feature_registry.py`, which
also resolves every module, test, document and runbook named below. Edit the
registry, then regenerate:

`python3 -m agentos.feature_registry --write-doc`

This page says what exists and where. It does not say whether a feature works
today: `python3 tools/feature_status.py` computes that from evidence (merged,
live on the core, live check passing, open requirements). The roadmap verdicts
are the 2026-11-06 delivery audit's, recorded as dated facts.

## Features

| Feature | Owner | Live check | Gap |
| --- | --- | --- | --- |
| FEAT-001 Ideas, requirements and the backlog | planning | jobs_api |  |
| FEAT-002 Planning specs from Ideas | planning | jobs_api |  |
| FEAT-003 Projects and Programs | planning | none | One combined result and final acceptance for a Program (roadmap E12). |
| FEAT-004 Readiness and approval checks | verification | none |  |
| FEAT-005 Admission, routing and engine capacity | runtime | agent_api |  |
| FEAT-006 Execution on Fly workers | runtime | worker_heartbeat | Network egress and replayed-result drills; macOS and Linux qualification (roadmap E02). |
| FEAT-007 Verification of candidates | verification | none | An already-satisfied claim is replayed with the core's unsandboxed runner (Idea queued 2026-11-07). |
| FEAT-008 Review | verification | none | Line-level diff feedback back to the coding agent has no screen (roadmap C06). |
| FEAT-009 Delivery and the merge gate | delivery | none |  |
| FEAT-010 Core self-release | release | deploy_current |  |
| FEAT-011 Recovery of stuck Builds | delivery | none | Storage exhaustion handling and incident investigation (roadmap E24). |
| FEAT-012 Workflow state machine | architecture | none |  |
| FEAT-013 Operator Brain | brain | none | Its corrections can race automatic gate corrections and add criteria (Ideas queued 2026-11-07). |
| FEAT-014 Questions, cards and notifications | attention | none | Notification preferences screen and deep links (roadmap C05). |
| FEAT-015 Work, Builds and Library product API | product | agent_api | Shared fixtures with web and phone; search screens (roadmap PX03, PX05). |
| FEAT-016 Web cockpit and HTTP server | product | agent_api |  |
| FEAT-017 MCP server | product | none |  |
| FEAT-018 Command line and terminal UI | product | none | Packaging, a throwaway demo, updates and uninstall (roadmap E22). |
| FEAT-019 Graph store on PostgreSQL | storage | none |  |
| FEAT-020 Identity, governance and credentials | identity | none | Passkeys, custom permissions, two-person approval and recovery (roadmap E05). |
| FEAT-021 Security findings and assurance | security | none | Owner and deadline on findings; overdue and reopened views (roadmap C13). |
| FEAT-022 Effects, tool interrupts and credential gateway | security | none | Every other consequential operation; compensation and duplicate answers (roadmap E06, E09). |
| FEAT-023 Usage, cost and analytics | analytics | factory_report | The scoreboard is off by policy (scoreboard.background_refresh). |
| FEAT-024 Infra watchdog and end-to-end check | operations | e2e_check |  |
| FEAT-025 Corpus, memory and research | operations | none |  |
| FEAT-026 Rules, invariants, features and architecture contracts | architecture | none |  |
| FEAT-027 Backups, checkpoints and audit packages | storage | none |  |
| FEAT-028 Visual and browser proof | verification | none | Before and after previews (roadmap E28). |
| FEAT-029 Harness evaluation and maintenance | analytics | none | Proof of customer value and evaluated harness improvement are unbuilt (roadmap E20, E26). |
| FEAT-030 Repositories and enrollment | runtime | none |  |
| FEAT-031 Agent protocols and adapters | runtime | none | Adapters are not connected to a real engine; review surfaces have no client yet (roadmap E16, E17). |
| FEAT-032 iPhone and iPad app | product | none | Phone return-to-work and iPad Canvas editing screens (roadmap E18, PX10). |
| FEAT-033 Runtime policy | runtime | none |  |

0 mapped modules are in the unclaimed baseline, which may only shrink; every other mapped module belongs to a feature.

## Roadmap (2026-11-06 audit)

| Item | Audited | Intent | Feature | Missing |
| --- | --- | --- | --- | --- |
| E01 Trust-policy release profile | done | build | FEAT-005 |  |
| E02 Qualified execution isolation | partial | build | FEAT-006 | Network egress and replayed-result drills; macOS and Linux qualification. |
| E03 Security findings and blocking checks | mostly | build | FEAT-021 | Scanners must be installed on each host; not checked. |
| E04 Portable private audit packages | done | build | FEAT-027 |  |
| E05 Passkeys and multi-user governance | partial | parked | FEAT-020 | After v1; one owner until then (D18, Brian 2026-11-06). Left: passkeys, custom permissions, one- and two-person approval, recovery, client screens. |
| E06 Typed effect and credential gateway | partial | build | FEAT-022 | Every other consequential operation. |
| E07 Governed rules, tools and agent configuration | mostly | build | FEAT-026 | Not checked that skills and tool descriptions are in the same snapshot. |
| E08 Risk register and control coverage | mostly | build | FEAT-021 | Accountable owner per asset not confirmed. |
| E09 Durable tool interrupts and localized recovery | partial | build | FEAT-022 | Compensation; disconnects and duplicate phone answers; what completed on cancel. |
| E10 Risk-aware decision packets | mostly | build | FEAT-014 | Not checked on every kind of decision. |
| E11 Plan-versus-result reconciliation | mostly | build | FEAT-007 | The audit listed nothing missing but did not mark it done; re-check against its requirements. |
| E12 Executable dependent Programs | partial | build | FEAT-003 | One combined result; final acceptance. |
| E13 Functional code and impact map | mostly | build | FEAT-026 | The audit listed nothing missing but did not mark it done; re-check against its requirements. |
| E14 Review-to-reusable workflow | done | build | FEAT-013 |  |
| E15 Governed context and learning | done | build | FEAT-025 |  |
| E16 Standards-based agent adapters | partial | build | FEAT-031 | Not connected to a real engine or to the run path. |
| E17 Structured review surfaces over protocols | partial | build | FEAT-031 | No client renders it. |
| E18 Mobile return-to-work and team handoff | partial | build | FEAT-032 | The phone app; revoked access; operator takeover; connection state. |
| E19 Review-capacity-aware queue | never | build | FEAT-001 | Dropped by a cleanup rule when its prerequisite E20 had a closing note. |
| E20 Proof of customer value | doc | build | FEAT-029 | Everything. |
| E21 End-to-end release and recovery evidence | partial | build | FEAT-010 | Customer release integrations; feature probes on the deployed build. |
| E22 Install, readiness and first verified result | partial | build | FEAT-018 | Packaging, throwaway demo, updates, uninstall. |
| E23 Customer-owned connectors and hosted qualification | never | parked | none | Parked with the hosted service (D19, Brian 2026-11-06). |
| E24 Recoverable operation and incident handling | partial | build | FEAT-011 | Storage exhaustion handling; incident investigation. |
| E25 Adversarial assurance regression suite | partial | build | FEAT-021 | Attack coverage itself not checked. |
| E26 Evaluated harness improvement | never | build | FEAT-029 | Dropped by a cleanup rule when its prerequisite E20 had a closing note. |
| E27 Inspectable autonomy policy | never | build | FEAT-013 | Dropped by a cleanup rule when its prerequisite E15 shipped. |
| E28 Reviewable product intent and visual acceptance | mostly | build | FEAT-028 | Before and after previews. |
| E29 Control evidence and audit review workspace | mostly | build | FEAT-027 | SIEM and ticket links, deferred by the item itself. |
| E30 Commercial service operations | parked | parked | none | Commercial service waits until Brian decides to sell (2026-11-02). |
| C01 Compare complete product experiences and fix the highest-friction steps | parked | parked | none | Brand and design are outside Agent OS (Brian, 2026-10-31). |
| C02 Make request, review and return-to-work one coherent flow | parked | parked | none | Brand and design are outside Agent OS (Brian, 2026-10-31). |
| C03 Apply the approved visual design and accessible interaction patterns | parked | parked | none | Brand and design are outside Agent OS (Brian, 2026-10-31). |
| C04 Explain blocked work and recovery in plain language | mostly | build | FEAT-015 | Not re-checked against all seven failure kinds. |
| C05 Give users clear notification preferences and dependable deep links | partial | build | FEAT-014 | A screen to change preferences; notification deep links on web and phone. |
| C06 Send line-level diff feedback back to the coding agent | partial | build | FEAT-008 | Any screen; drafts kept across refresh and devices. |
| C07 Add an eligible official Sign in with ChatGPT integration | doc | owner | FEAT-020 | Owner steps first (D20, Brian 2026-11-06): registration facts, a security contact, a fresh capture of OpenAI's pages and an access request; no code before them. |
| C08 Show model payment routes and recover from limits without surprise charges | partial | build | FEAT-005 | Recovery when a limit stops a run, and its proofs. |
| C09 Accept and verify changes produced by an external harness | mostly | build | FEAT-009 | Command line only; no screen. |
| C10 Expose candidate-bound acceptance as a required GitHub check | mostly | build | FEAT-009 | No live proof on a throwaway repository; incoming events are not authenticated. |
| C11 Offer a private deployment trust view with matching JSON | mostly | build | FEAT-015 | The audit listed nothing missing but did not mark it done; re-check against its requirements. |
| C12 Connect one validated issue tracker to the existing work flow | parked | parked | none | Deferred by its own rule: no validated Linear or Jira use. |
| C13 Investigate security findings and close them only after a verified fix | partial | build | FEAT-021 | Owner and deadline; overdue and reopened views; app authorization checks. |
| PX01 Define and apply a distinctive public brand and positioning | parked | parked | none | Brand and design are outside Agent OS (Brian, 2026-10-31). |
| PX02 Ship consistent product copy and complete cross-surface documentation | doc | build | FEAT-015 | Everything; its later Builds were never queued. |
| PX03 Unify Work and Build contracts across API, MCP and terminal clients | partial | build | FEAT-015 | Shared fixtures with web and phone; stale, revoked and reconnect cases. |
| PX04 Deliver the complete small-team collaboration experience | doc | parked | FEAT-020 | After v1; one owner until then (D18, Brian 2026-11-06). |
| PX05 Make Work and Library findable at realistic project scale | partial | build | FEAT-015 | The search screens; filters kept across navigation; phone widths; keyboard. |
| PX06 Build and qualify the native macOS Agent OS companion | doc | parked | none | After v1 (D21, Brian 2026-11-06). |
| PX07 Qualify and deliver native Windows support for the core workflow | parked | parked | none | Windows needs machines Brian has not approved (2026-10-31). |
| PX08 Qualify and deliver native Linux desktop support for the core workflow | partial | parked | none | After v1 (D22, Brian 2026-11-06). Left: the desktop app. |
| PX09 Deliver qualified Android supervision and return-to-work | parked | parked | none | Android needs machines Brian has not approved (2026-10-31). |
| PX10 Finish first-class iPad Canvas editing and visual review | partial | build | FEAT-032 | The iPad editing screens. |
| PX11 Complete adjacent research and design work as versioned product results | doc | parked | none | Parked until pilot customers exist (D23, Brian 2026-11-06); brand and design are outside Agent OS (2026-10-31). |

- done: 4
- mostly: 12
- partial: 20
- doc: 6
- never: 4
- parked: 8

## FEAT-001 — Ideas, requirements and the backlog

- **What it does:** Queue an Idea with numbered requirements; it closes only when every requirement is delivered.
- **Owner:** planning
- **Modules:** `agentos/idea_*.py`, `agentos/backlog.py`, `agentos/backlog_closers.py`, `agentos/queue_*.py`, `agentos/storage/idea*.py`, `agentos/storage/queue*.py`, `agentos/groom_evidence.py`, `agentos/intent_trace.py`
- **Proved by:** `test_idea_requirements`, `test_backlog`
- **Docs:** `docs/BACKLOG.md`
- **Live check:** `jobs_api`: GET /api/agent/v1/jobs answers 200
- **Unfinished roadmap items:** E19

## FEAT-002 — Planning specs from Ideas

- **What it does:** The planner reads the repository and turns an Idea into a bounded, digest-bound spec.
- **Owner:** planning
- **Modules:** `agentos/oracle/*`, `agentos/planning_*.py`, `agentos/plan_lift.py`, `agentos/corrective_replan.py`, `agentos/prompt_registry.py`, `agentos/context_*.py`, `agentos/scout.py`, `agentos/conversation_history.py`, `agentos/storage/planning*.py`
- **Proved by:** `test_planning_consistency`, `test_extract_json`
- **Docs:** `corpus/plans/2026-11-06-planning-overhaul.md`
- **Live check:** `jobs_api`: GET /api/agent/v1/jobs answers 200

## FEAT-003 — Projects and Programs

- **What it does:** Plan a whole project as a group of Builds with shared requirements and dependencies.
- **Owner:** planning
- **Modules:** `agentos/project_plan.py`, `agentos/program_*.py`, `agentos/decomposition_preview.py`, `agentos/storage/project*.py`
- **Proved by:** `test_project_plan`
- **Unfinished roadmap items:** E12
- **Gap:** One combined result and final acceptance for a Program (roadmap E12).

## FEAT-004 — Readiness and approval checks

- **What it does:** A spec is checked mechanically before approval: scope, checks, size and pinned surfaces.
- **Owner:** verification
- **Modules:** `agentos/spec_gate.py`, `agentos/verification_preflight.py`, `agentos/verification_readiness.py`, `agentos/static_facts.py`, `agentos/approval_*.py`, `agentos/goal_*.py`
- **Proved by:** `test_spec_gate`, `test_verification_preflight`
- **Docs:** `docs/RULES.md`

## FEAT-005 — Admission, routing and engine capacity

- **What it does:** Approved Builds wait for a slot and are routed to an engine and host within policy limits.
- **Owner:** runtime
- **Modules:** `agentos/admission.py`, `agentos/execution_admission.py`, `agentos/routing*.py`, `agentos/engine_*.py`, `agentos/payment_routes.py`, `agentos/limit_*.py`, `agentos/best_of_n.py`, `agentos/workflow_profiles.py`, `agentos/director_effort.py`, `agentos/storage/admission*.py`, `agentos/storage/capacity*.py`, `agentos/storage/launch*.py`
- **Proved by:** `test_admission_controller`
- **Live check:** `agent_api`: GET /api/agent/v1/missions?limit=1 answers 200
- **Unfinished roadmap items:** C08

## FEAT-006 — Execution on Fly workers

- **What it does:** Runs execute in per-engine Fly Machines with an exclusive host lease and a supervised run directory.
- **Owner:** runtime
- **Modules:** `agentos/runner/*`, `agentos/runner/check_cell_isolation.py`, `agentos/remote_*.py`, `agentos/worker.py`, `agentos/worker_release.py`, `agentos/capability_manifest.py`, `agentos/executor_protocol.py`, `agentos/execution_*.py`, `agentos/storage/worker*.py`, `agentos/storage/remote*.py`
- **Proved by:** `test_fly_exec`, `test_remote_reliability`
- **Runbooks:** `docs/runbooks/fly-worker-engine-login.md`, `docs/runbooks/lost-fly-runs.md`, `docs/runbooks/worker-stack-dump.md`
- **Live check:** `worker_heartbeat`: infra-status worker heartbeat is younger than five minutes
- **Unfinished roadmap items:** E02
- **Gap:** Network egress and replayed-result drills; macOS and Linux qualification (roadmap E02).

## FEAT-007 — Verification of candidates

- **What it does:** A candidate's checks run contained, locally under Seatbelt or on a Fly check cell, and bind to its exact head.
- **Owner:** verification
- **Modules:** `agentos/candidate_pipeline*.py`, `agentos/verification_cell.py`, `agentos/verification_diagnosis.py`, `agentos/verification_edit_report.py`, `agentos/test_impact.py`, `agentos/proof_stages.py`, `agentos/protected_acceptance*.py`, `agentos/criterion_proof.py`, `agentos/acceptance_check.py`, `agentos/result_acceptance.py`, `agentos/host_proof.py`, `agentos/failure_cause.py`, `agentos/seam_trace.py`, `agentos/build_reconciliation.py`, `agentos/evidence.py`, `agentos/manifest.py`
- **Proved by:** `test_verification_lifecycle`, `test_test_impact`
- **Unfinished roadmap items:** E11
- **Gap:** An already-satisfied claim is replayed with the core's unsandboxed runner (Idea queued 2026-11-07).

## FEAT-008 — Review

- **What it does:** An independent reviewer judges the verified candidate against the spec's criteria. Review load reports recorded decision effort, missed critical items, stale approvals and human backlog with denominators and unknowns.
- **Owner:** verification
- **Modules:** `agentos/overseer.py`, `agentos/review_*.py`, `agentos/choices_auditor.py`
- **Proved by:** `test_review_verdict`, `test_review_queue`
- **Unfinished roadmap items:** C06
- **Gap:** Line-level diff feedback back to the coding agent has no screen (roadmap C06).

## FEAT-009 — Delivery and the merge gate

- **What it does:** A reviewed candidate opens a pull request and merges only after its composition passes the pre-landing gate.
- **Owner:** delivery
- **Modules:** `agentos/delivery*.py`, `agentos/build_delivery.py`, `agentos/verdict_reuse.py`, `agentos/landing.py`, `agentos/merge_*.py`, `agentos/external_candidate.py`, `agentos/prepared_candidate.py`, `agentos/recompose_recovery.py`, `agentos/gate_reissue.py`, `agentos/main_*.py`, `agentos/storage/delivery*.py`, `agentos/storage/landing*.py`
- **Proved by:** `test_gate_reissue`, `test_landing_recovery_index`, `test_mechanical_redelivery`
- **Runbooks:** `docs/runbooks/failed-merge-gate.md`, `docs/runbooks/land-a-direct-fix.md`
- **Unfinished roadmap items:** C09, C10

## FEAT-010 — Core self-release

- **What it does:** The core gates main and releases itself when no work runs, within a six-hour hold. A code-swap release switches application code in seconds without restarting PostgreSQL.
- **Owner:** release
- **Modules:** `agentos/core_release.py`, `agentos/code_release.py`, `agentos/code_swap.py`, `agentos/deploy*.py`, `agentos/release_*.py`, `agentos/nightly_gate.py`, `agentos/cost_guard_nightly.py`, `agentos/core_supervisor.py`, `agentos/core_memory_guard.py`, `agentos/live_proof.py`, `agentos/storage/deploy*.py`
- **Proved by:** `test_core_release`, `test_continuous_deploy`, `test_code_swap`
- **Runbooks:** `docs/runbooks/release-hold.md`
- **Live check:** `deploy_current`: infra-status deploy has no failed candidate
- **Unfinished roadmap items:** E21

## FEAT-011 — Recovery of stuck Builds

- **What it does:** Failed or interrupted Builds get a named recovery: retry, corrective re-plan, or a card.
- **Owner:** delivery
- **Modules:** `agentos/recovery_*.py`, `agentos/dependency_recovery.py`, `agentos/block_remedy.py`, `agentos/follow_through.py`, `agentos/stale_owner_cards.py`, `agentos/blocker_severity.py`, `agentos/storage/*recovery*.py`
- **Proved by:** `test_recovery_actions`
- **Unfinished roadmap items:** E24
- **Gap:** Storage exhaustion handling and incident investigation (roadmap E24).

## FEAT-012 — Workflow state machine

- **What it does:** Every Build moves through one reducer of states and triggers, recorded as Events in the graph.
- **Owner:** architecture
- **Modules:** `agentos/workflow.py`, `agentos/workflow_effects.py`, `agentos/transitions.py`, `agentos/mission.py`, `agentos/mission_*.py`, `agentos/outcome.py`, `agentos/graph.py`, `agentos/graph_projection.py`, `agentos/ids.py`, `agentos/service.py`, `agentos/projections.py`, `agentos/event_anchors.py`, `agentos/claims.py`, `agentos/errors.py`, `agentos/__init__.py`, `agentos/bundles.py`, `agentos/cooccurrence.py`, `agentos/idempotency.py`
- **Proved by:** `test_mission_contract`
- **Docs:** `docs/INVARIANTS.md`

## FEAT-013 — Operator Brain

- **What it does:** The Brain watches the drain, approves within its grant, corrects failures and asks Brian when it must.
- **Owner:** brain
- **Modules:** `agentos/brain*.py`, `agentos/sense_loop.py`, `agentos/procedure_proposal.py`, `agentos/storage/brain*.py`
- **Proved by:** `test_brain_delegation`
- **Docs:** `corpus/brain-doctrine.md`
- **Unfinished roadmap items:** E27
- **Gap:** Its corrections can race automatic gate corrections and add criteria (Ideas queued 2026-11-07).

## FEAT-014 — Questions, cards and notifications

- **What it does:** Decisions reach Brian as cards with options and consequences, on web, phone and push.
- **Owner:** attention
- **Modules:** `agentos/attention.py`, `agentos/questions.py`, `agentos/decision_packet.py`, `agentos/notification_*.py`, `agentos/apns.py`, `agentos/push.py`, `agentos/connector_devices.py`, `agentos/owner_effort.py`, `agentos/storage/notification*.py`, `agentos/handoff_summary.py`
- **Proved by:** `test_attention`, `test_handoff_summary`
- **Unfinished roadmap items:** E10, C05
- **Gap:** Notification preferences screen and deep links (roadmap C05).

## FEAT-015 — Work, Builds and Library product API

- **What it does:** One contract describes Work, Builds and Library results for every client.
- **Owner:** product
- **Modules:** `agentos/work_product.py`, `agentos/build_product.py`, `agentos/build_explanation.py`, `agentos/product_*.py`, `agentos/completion_view.py`, `agentos/library_*.py`, `agentos/findability*.py`, `agentos/mission_pages.py`, `agentos/trust_view.py`, `agentos/streamview.py`, `agentos/storage/work*.py`, `agentos/work_contract_matrix.py`
- **Proved by:** `test_work_product_api`, `test_findability`, `test_docs_consistency`
- **Docs:** `docs/AGENT_API.md`, `docs/WORK_BUILD_CAPABILITIES.md`
- **Live check:** `agent_api`: GET /api/agent/v1/missions?limit=1 answers 200
- **Unfinished roadmap items:** C04, C11, PX02, PX03, PX05
- **Gap:** Shared fixtures with web and phone; search screens (roadmap PX03, PX05).

## FEAT-016 — Web cockpit and HTTP server

- **What it does:** The core serves the Agent API, the browser API and the web cockpit.
- **Owner:** product
- **Modules:** `agentos/server.py`, `agentos/browser_http.py`, `agentos/static_publication.py`
- **Proved by:** `test_server`
- **Docs:** `docs/AGENT_API.md`
- **Live check:** `agent_api`: GET /api/agent/v1/missions?limit=1 answers 200

## FEAT-017 — MCP server

- **What it does:** Agents drive Agent OS through MCP tools with the same contract as the Agent API.
- **Owner:** product
- **Modules:** `agentos/mcp.py`
- **Proved by:** `test_mcp`
- **Docs:** `docs/MCP.md`

## FEAT-018 — Command line and terminal UI

- **What it does:** Install, check, and work with Agent OS from a terminal.
- **Owner:** product
- **Modules:** `agentos/cli.py`, `agentos/__main__.py`, `agentos/tui*.py`, `agentos/work_cli.py`, `agentos/projection_cli.py`, `agentos/doctor.py`, `agentos/uninstall.py`, `agentos/setup_readiness.py`
- **Proved by:** `test_work_cli`
- **Docs:** `docs/INSTALL.md`
- **Unfinished roadmap items:** E22
- **Gap:** Packaging, a throwaway demo, updates and uninstall (roadmap E22).

## FEAT-019 — Graph store on PostgreSQL

- **What it does:** The append-only graph, job queues and projections live in PostgreSQL on the core.
- **Owner:** storage
- **Modules:** `agentos/storage/*`, `agentos/postgres_import.py`, `agentos/external_postgres.py`
- **Proved by:** `test_storage`, `test_sql_capture`

## FEAT-020 — Identity, governance and credentials

- **What it does:** Principals, grants, signed owner materials and brokered credentials control who may do what.
- **Owner:** identity
- **Modules:** `agentos/governance_*.py`, `agentos/principals.py`, `agentos/credential_broker*.py`, `agentos/access_broker.py`, `agentos/github_app.py`, `agentos/delegation*.py`, `agentos/roles.py`, `agentos/storage/governance*.py`
- **Proved by:** `test_access_broker`
- **Docs:** `docs/SECURITY_THREAT_MODEL.md`, `docs/identity-owner-setup.md`
- **Unfinished roadmap items:** E05, C07, PX04
- **Gap:** Passkeys, custom permissions, two-person approval and recovery (roadmap E05).

## FEAT-021 — Security findings and assurance

- **What it does:** Scanners and authorization probes record findings that block the exact head until a verified fix.
- **Owner:** security
- **Modules:** `agentos/security_*.py`, `agentos/assurance_suite.py`, `agentos/risk_register.py`, `agentos/skillscan.py`
- **Proved by:** `test_security_authz`
- **Docs:** `docs/SECURITY_THREAT_MODEL.md`
- **Unfinished roadmap items:** E03, E08, E25, C13
- **Gap:** Owner and deadline on findings; overdue and reopened views (roadmap C13).

## FEAT-022 — Effects, tool interrupts and credential gateway

- **What it does:** Consequential operations go through a typed gateway and can pause for a person.
- **Owner:** security
- **Modules:** `agentos/effect_gateway.py`, `agentos/tool_*.py`, `agentos/broker_protocol.py`, `agentos/runner/claude_transport.py`, `agentos/runner/claude_process.py`, `agentos/runner/claude_remote.py`, `agentos/runner/codex_process.py`
- **Proved by:** `test_claude_transport`, `test_claude_process`, `test_remote_runner`, `test_codex_process`
- **Unfinished roadmap items:** E06, E09
- **Gap:** Every other consequential operation; compensation and duplicate answers (roadmap E06, E09).

## FEAT-023 — Usage, cost and analytics

- **What it does:** Usage, cost, the scoreboard, the graph mart and the factory report describe how Agent OS performs.
- **Owner:** analytics
- **Modules:** `agentos/usage.py`, `agentos/scoreboard*.py`, `agentos/*_analytics.py`, `agentos/graph_film.py`, `agentos/graphmart_incremental.py`, `agentos/portfolio.py`, `agentos/report_graph.py`, `agentos/pulse.py`, `agentos/storage/scoreboard*.py`, `agentos/storage/report*.py`
- **Proved by:** `test_graphmart`, `test_pulse`, `test_report_walks`
- **Docs:** `docs/OPERATIONS.md`
- **Runbooks:** `docs/runbooks/stale-factory-report.md`
- **Live check:** `factory_report`: the factory report is younger than 36 hours
- **Gap:** The scoreboard is off by policy (scoreboard.background_refresh).

## FEAT-024 — Infra watchdog and end-to-end check

- **What it does:** Monitors page on stalls and errors, and an hourly end-to-end Build proves the pipeline works.
- **Owner:** operations
- **Modules:** `agentos/system_health.py`, `agentos/monitor_registry.py`, `agentos/log_signals.py`, `agentos/incidents.py`, `agentos/flight_recorder.py`, `agentos/heap_report.py`, `agentos/progress_activity.py`, `agentos/progress_health.py`, `agentos/slowdown_ideas.py`
- **Proved by:** `test_infra_watchdog`, `test_database_performance`
- **Live check:** `e2e_check`: infra-status context.e2e_check passed within two hours

## FEAT-025 — Corpus, memory and research

- **What it does:** Notes, plans, research and memories are indexed for retrieval by every agent.
- **Owner:** operations
- **Modules:** `agentos/corpus*.py`, `agentos/chunking.py`, `agentos/memory*.py`, `agentos/failure_index.py`
- **Docs:** `corpus/README.md`, `corpus/TOOLBOOK.md`

## FEAT-026 — Rules, invariants, features and architecture contracts

- **What it does:** Learned rules, invariants, features and module boundaries are registries checked by tests.
- **Owner:** architecture
- **Modules:** `agentos/rule_registry.py`, `agentos/invariants.py`, `agentos/feature_registry.py`, `agentos/architecture_*.py`, `agentos/sunsets.py`, `agentos/deslop.py`, `agentos/prose_slop.py`, `agentos/detectors.py`, `agentos/move_proof.py`, `agentos/orientation_map.py`, `agentos/impact*.py`, `agentos/change_requirements.py`
- **Proved by:** `test_rule_registry`, `test_feature_registry`, `test_invariants`, `test_change_requirements`
- **Docs:** `docs/RULES.md`, `docs/INVARIANTS.md`, `docs/FEATURES.md`, `docs/runbooks/README.md`
- **Unfinished roadmap items:** E07, E13

## FEAT-027 — Backups, checkpoints and audit packages

- **What it does:** State is checkpointed, restorable, and exportable as a verifiable audit package. Database-only B2 backups have verified retrieval and bounded retention.
- **Owner:** storage
- **Modules:** `agentos/backup.py`, `agentos/cloud_backup.py`, `agentos/audit_*.py`, `agentos/replay.py`, `agentos/control_evidence.py`
- **Proved by:** `test_audit_package`, `test_cloud_backup`
- **Unfinished roadmap items:** E29

## FEAT-028 — Visual and browser proof

- **What it does:** Screens are captured and compared, and browser proofs record interactions for review.
- **Owner:** verification
- **Modules:** `agentos/visual_*.py`, `agentos/browser_*.py`, `agentos/design_fabrication_gate.py`, `agentos/criterion_browser.py`
- **Unfinished roadmap items:** E28
- **Gap:** Before and after previews (roadmap E28).

## FEAT-029 — Harness evaluation and maintenance

- **What it does:** Proposed harness changes are evaluated on held-out tasks before they ship.
- **Owner:** analytics
- **Modules:** `agentos/brain_eval.py`, `agentos/calibration.py`, `agentos/harness_proposals.py`, `agentos/instruction_experiments.py`, `agentos/maintenance_*.py`
- **Unfinished roadmap items:** E20, E26
- **Gap:** Proof of customer value and evaluated harness improvement are unbuilt (roadmap E20, E26).

## FEAT-030 — Repositories and enrollment

- **What it does:** Repositories are registered, observed and enrolled to hosts per project.
- **Owner:** runtime
- **Modules:** `agentos/repositor*.py`, `agentos/repo_identity.py`, `agentos/git_inspection.py`, `agentos/upstream_integration.py`, `agentos/paths.py`

## FEAT-031 — Agent protocols and adapters

- **What it does:** Standard agent protocols connect engines and review surfaces to the run path.
- **Owner:** runtime
- **Modules:** `agentos/agent_protocol.py`, `agentos/codex_app_server.py`, `agentos/acp_qualification.py`
- **Unfinished roadmap items:** E16, E17
- **Gap:** Adapters are not connected to a real engine; review surfaces have no client yet (roadmap E16, E17).

## FEAT-032 — iPhone and iPad app

- **What it does:** The native app shows Work and Builds, answers cards and edits the iPad Canvas.
- **Owner:** product
- **Modules:** `apps/ios/AgentOS/*`
- **Proved by:** `test_ios_contract`
- **Unfinished roadmap items:** E18, PX10
- **Gap:** Phone return-to-work and iPad Canvas editing screens (roadmap E18, PX10).

## FEAT-033 — Runtime policy

- **What it does:** Typed, bounded settings change Agent OS behavior live, and a change that voids open cards is refused.
- **Owner:** runtime
- **Modules:** `agentos/policy.py`, `agentos/policy_requeue.py`
- **Proved by:** `test_policy_api`
- **Docs:** `docs/OPERATIONS.md`
