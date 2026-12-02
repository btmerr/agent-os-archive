"""What Agent OS can do, where each feature lives, and how to prove it works.

A feature only someone remembers is a feature nobody can finish or repair. This
registry lists each Agent OS feature once: the modules that implement it, the
tests that prove it, the documents and runbooks that explain it, the live check
that shows it working on the core, the roadmap items that track its unfinished
work, and a gap line for what is still missing.

Status is never typed here. ``tools/feature_status.py`` computes it from
evidence: on main (the modules exist), deployed (the core contains the last
change to them), check passing (the one live check passes now), and, for
acceptance, each roadmap item's delivered requirements from the graph. Code
location and a smoke check do not prove a feature meets its requirements. The roadmap table records the
2026-11-06 delivery audit's verdict per item as a dated fact, not a status.

Every module in ``agentos/architecture_modules.json`` is claimed by a feature
or listed in ``UNCLAIMED_BASELINE``, which may only shrink: a new module must
name its feature, and a module a feature now claims leaves the baseline.

Like ``agentos/rule_registry.py`` this module only describes; it imports no
service code. ``docs/FEATURES.md`` is rendered from it and
``tests/test_feature_registry.py`` holds the two together. Regenerate with
``python3 -m agentos.feature_registry --write-doc``.
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import sys
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC_PATH = REPO_ROOT / "docs" / "FEATURES.md"
MODULE_MAP = REPO_ROOT / "agentos" / "architecture_modules.json"

#: Who answers for a feature: an Agent OS area.
OWNERS = ("planning", "verification", "delivery", "release", "runtime", "brain",
          "attention", "product", "storage", "identity", "security", "analytics",
          "operations", "architecture")
#: build: Agent OS should finish it. owner: it waits on a decision by Brian.
#: parked: Brian parked it; the gap says why.
INTENTS = ("build", "owner", "parked")
#: The 2026-11-06 delivery audit's verdicts, best first.
AUDITED = ("done", "mostly", "partial", "doc", "never", "parked")
#: Checks ``tools/feature_status.py`` runs against the live core. Each names
#: what it reads; the tool owns how.
LIVE_CHECKS = {
    "agent_api": "GET /api/agent/v1/missions?limit=1 answers 200",
    "jobs_api": "GET /api/agent/v1/jobs answers 200",
    "scoreboard": "GET /api/agent/v1/scoreboard answers 200 with a report",
    "e2e_check": "infra-status context.e2e_check passed within two hours",
    "deploy_current": "infra-status deploy has no failed candidate",
    "worker_heartbeat": "infra-status worker heartbeat is younger than five minutes",
    "watchdog_fresh": "infra-status watchdog report is younger than ten minutes",
    "factory_report": "the factory report is younger than 36 hours",
}

_ID = re.compile(r"FEAT-\d{3}")
_ROADMAP_ID = re.compile(r"(E|C|PX)\d{2}")
_TEST = re.compile(r"test_\w+")


class FeatureError(AssertionError):
    """A feature entry, the roadmap table, or the rendered doc does not hold."""


@dataclass(frozen=True)
class Feature:
    """One Agent OS feature and the evidence that it exists.

    ``modules`` are repository paths or ``fnmatch`` patterns over them; each
    must match at least one existing file. ``tests`` are test module names
    under ``tests/``. ``docs`` and ``runbooks`` are repository paths.
    """

    id: str
    title: str
    summary: str
    owner: str
    modules: tuple[str, ...]
    tests: tuple[str, ...] = ()
    docs: tuple[str, ...] = ()
    runbooks: tuple[str, ...] = ()
    live_check: str = ""
    gap: str = ""


@dataclass(frozen=True)
class RoadmapItem:
    """One item of the 2026-09-30 roadmap and where its work stands."""

    id: str
    title: str
    audited: str
    intent: str
    feature: str = ""
    gap: str = ""


FEATURES: tuple[Feature, ...] = (
    Feature(
        id="FEAT-001", title="Ideas, requirements and the backlog", owner="planning",
        summary="Queue an Idea with numbered requirements; it closes only when every requirement is delivered.",
        modules=("agentos/idea_*.py", "agentos/backlog.py", "agentos/backlog_closers.py", "agentos/queue_*.py",
                 "agentos/storage/idea*.py", "agentos/storage/queue*.py", "agentos/groom_evidence.py",
                 "agentos/intent_trace.py"),
        tests=("test_idea_requirements", "test_backlog"),
        docs=("docs/BACKLOG.md",), live_check="jobs_api"),
    Feature(
        id="FEAT-002", title="Planning specs from Ideas", owner="planning",
        summary="The planner reads the repository and turns an Idea into a bounded, digest-bound spec.",
        modules=("agentos/oracle/*", "agentos/planning_*.py", "agentos/plan_lift.py",
                 "agentos/corrective_replan.py", "agentos/prompt_registry.py", "agentos/context_*.py",
                 "agentos/scout.py", "agentos/conversation_history.py", "agentos/storage/planning*.py"),
        tests=("test_planning_consistency", "test_extract_json"),
        docs=("corpus/plans/2026-11-06-planning-overhaul.md",), live_check="jobs_api"),
    Feature(
        id="FEAT-003", title="Projects and Programs", owner="planning",
        summary="Plan a whole project as a group of Builds with shared requirements and dependencies.",
        modules=("agentos/project_plan.py", "agentos/program_*.py", "agentos/decomposition_preview.py",
                 "agentos/storage/project*.py"),
        tests=("test_project_plan",),
        gap="One combined result and final acceptance for a Program (roadmap E12)."),
    Feature(
        id="FEAT-004", title="Readiness and approval checks", owner="verification",
        summary="A spec is checked mechanically before approval: scope, checks, size and pinned surfaces.",
        modules=("agentos/spec_gate.py", "agentos/verification_preflight.py", "agentos/verification_readiness.py",
                 "agentos/static_facts.py", "agentos/approval_*.py", "agentos/goal_*.py"),
        tests=("test_spec_gate", "test_verification_preflight"),
        docs=("docs/RULES.md",)),
    Feature(
        id="FEAT-005", title="Admission, routing and engine capacity", owner="runtime",
        summary="Approved Builds wait for a slot and are routed to an engine and host within policy limits.",
        modules=("agentos/admission.py", "agentos/execution_admission.py", "agentos/routing*.py",
                 "agentos/engine_*.py", "agentos/payment_routes.py", "agentos/limit_*.py",
                 "agentos/best_of_n.py", "agentos/workflow_profiles.py", "agentos/director_effort.py",
                 "agentos/storage/admission*.py", "agentos/storage/capacity*.py", "agentos/storage/launch*.py"),
        tests=("test_admission_controller",), live_check="agent_api"),
    Feature(
        id="FEAT-006", title="Execution on Fly workers", owner="runtime",
        summary="Runs execute in per-engine Fly Machines with an exclusive host lease and a supervised run directory.",
        modules=("agentos/runner/*", "agentos/runner/check_cell_isolation.py", "agentos/remote_*.py", "agentos/worker.py", "agentos/worker_release.py",
                 "agentos/capability_manifest.py", "agentos/executor_protocol.py", "agentos/execution_*.py",
                 "agentos/storage/worker*.py", "agentos/storage/remote*.py"),
        tests=("test_fly_exec", "test_remote_reliability"),
        runbooks=("docs/runbooks/fly-worker-engine-login.md", "docs/runbooks/lost-fly-runs.md",
                  "docs/runbooks/worker-stack-dump.md"),
        live_check="worker_heartbeat",
        gap="Network egress and replayed-result drills; macOS and Linux qualification (roadmap E02)."),
    Feature(
        id="FEAT-007", title="Verification of candidates", owner="verification",
        summary="A candidate's checks run contained, locally under Seatbelt or on a Fly check cell, and bind to its exact head.",
        modules=("agentos/candidate_pipeline*.py", "agentos/verification_cell.py", "agentos/verification_diagnosis.py",
                 "agentos/verification_edit_report.py", "agentos/test_impact.py", "agentos/proof_stages.py",
                 "agentos/protected_acceptance*.py", "agentos/criterion_proof.py", "agentos/acceptance_check.py",
                 "agentos/result_acceptance.py", "agentos/host_proof.py", "agentos/failure_cause.py",
                 "agentos/seam_trace.py", "agentos/build_reconciliation.py", "agentos/evidence.py",
                 "agentos/manifest.py"),
        tests=("test_verification_lifecycle", "test_test_impact"),
        gap="An already-satisfied claim is replayed with the core's unsandboxed runner (Idea queued 2026-11-07)."),
    Feature(
        id="FEAT-008", title="Review", owner="verification",
        summary="An independent reviewer judges the verified candidate against the spec's criteria. Review load reports recorded decision effort, missed critical items, stale approvals and human backlog with denominators and unknowns.",
        modules=("agentos/overseer.py", "agentos/review_*.py", "agentos/choices_auditor.py"),
        tests=("test_review_verdict", "test_review_queue"),
        gap="Line-level diff feedback back to the coding agent has no screen (roadmap C06)."),
    Feature(
        id="FEAT-009", title="Delivery and the merge gate", owner="delivery",
        summary="A reviewed candidate opens a pull request and merges only after its composition passes the pre-landing gate.",
        modules=("agentos/delivery*.py", "agentos/build_delivery.py", "agentos/verdict_reuse.py",
                 "agentos/landing.py", "agentos/merge_*.py",
                 "agentos/external_candidate.py", "agentos/prepared_candidate.py", "agentos/recompose_recovery.py",
                 "agentos/gate_reissue.py", "agentos/main_*.py",
                 "agentos/storage/delivery*.py", "agentos/storage/landing*.py"),
        tests=("test_gate_reissue", "test_landing_recovery_index", "test_mechanical_redelivery"),
        runbooks=("docs/runbooks/failed-merge-gate.md", "docs/runbooks/land-a-direct-fix.md")),
    Feature(
        id="FEAT-010", title="Core self-release", owner="release",
        summary="The core gates main and releases itself when no work runs, within a six-hour hold. A code-swap "
                "release switches application code in seconds without restarting PostgreSQL.",
        modules=("agentos/core_release.py", "agentos/code_release.py", "agentos/code_swap.py",
                 "agentos/deploy*.py", "agentos/release_*.py", "agentos/nightly_gate.py", "agentos/cost_guard_nightly.py",
                 "agentos/core_supervisor.py", "agentos/core_memory_guard.py", "agentos/live_proof.py",
                 "agentos/storage/deploy*.py"),
        tests=("test_core_release", "test_continuous_deploy", "test_code_swap"),
        runbooks=("docs/runbooks/release-hold.md",), live_check="deploy_current"),
    Feature(
        id="FEAT-011", title="Recovery of stuck Builds", owner="delivery",
        summary="Failed or interrupted Builds get a named recovery: retry, corrective re-plan, or a card.",
        modules=("agentos/recovery_*.py", "agentos/dependency_recovery.py", "agentos/block_remedy.py",
                 "agentos/follow_through.py", "agentos/stale_owner_cards.py", "agentos/blocker_severity.py",
                 "agentos/storage/*recovery*.py"),
        tests=("test_recovery_actions",),
        gap="Storage exhaustion handling and incident investigation (roadmap E24)."),
    Feature(
        id="FEAT-012", title="Workflow state machine", owner="architecture",
        summary="Every Build moves through one reducer of states and triggers, recorded as Events in the graph.",
        modules=("agentos/workflow.py", "agentos/workflow_effects.py", "agentos/transitions.py", "agentos/mission.py",
                 "agentos/mission_*.py", "agentos/outcome.py", "agentos/graph.py", "agentos/graph_projection.py",
                 "agentos/ids.py", "agentos/service.py", "agentos/projections.py", "agentos/event_anchors.py",
                 "agentos/claims.py", "agentos/errors.py", "agentos/__init__.py", "agentos/bundles.py",
                 "agentos/cooccurrence.py", "agentos/idempotency.py"),
        tests=("test_mission_contract",), docs=("docs/INVARIANTS.md",)),
    Feature(
        id="FEAT-013", title="Operator Brain", owner="brain",
        summary="The Brain watches the drain, approves within its grant, corrects failures and asks Brian when it must.",
        modules=("agentos/brain*.py", "agentos/sense_loop.py", "agentos/procedure_proposal.py",
                 "agentos/storage/brain*.py"),
        tests=("test_brain_delegation",), docs=("corpus/brain-doctrine.md",),
        gap="Its corrections can race automatic gate corrections and add criteria (Ideas queued 2026-11-07)."),
    Feature(
        id="FEAT-014", title="Questions, cards and notifications", owner="attention",
        summary="Decisions reach Brian as cards with options and consequences, on web, phone and push.",
        modules=("agentos/attention.py", "agentos/questions.py", "agentos/decision_packet.py",
                 "agentos/notification_*.py", "agentos/apns.py", "agentos/push.py",
                 "agentos/connector_devices.py", "agentos/owner_effort.py", "agentos/storage/notification*.py",
                 "agentos/handoff_summary.py"),
        tests=("test_attention", "test_handoff_summary"),
        gap="Notification preferences screen and deep links (roadmap C05)."),
    Feature(
        id="FEAT-015", title="Work, Builds and Library product API", owner="product",
        summary="One contract describes Work, Builds and Library results for every client.",
        modules=("agentos/work_product.py", "agentos/build_product.py", "agentos/build_explanation.py",
                 "agentos/product_*.py", "agentos/completion_view.py", "agentos/library_*.py",
                 "agentos/findability*.py", "agentos/mission_pages.py", "agentos/trust_view.py",
                 "agentos/streamview.py", "agentos/storage/work*.py", "agentos/work_contract_matrix.py"),
        tests=("test_work_product_api", "test_findability", "test_docs_consistency"),
        docs=("docs/AGENT_API.md", "docs/WORK_BUILD_CAPABILITIES.md"), live_check="agent_api",
        gap="Shared fixtures with web and phone; search screens (roadmap PX03, PX05)."),
    Feature(
        id="FEAT-016", title="Web cockpit and HTTP server", owner="product",
        summary="The core serves the Agent API, the browser API and the web cockpit.",
        modules=("agentos/server.py", "agentos/browser_http.py", "agentos/static_publication.py"),
        tests=("test_server",), docs=("docs/AGENT_API.md",), live_check="agent_api"),
    Feature(
        id="FEAT-017", title="MCP server", owner="product",
        summary="Agents drive Agent OS through MCP tools with the same contract as the Agent API.",
        modules=("agentos/mcp.py",), tests=("test_mcp",), docs=("docs/MCP.md",)),
    Feature(
        id="FEAT-018", title="Command line and terminal UI", owner="product",
        summary="Install, check, and work with Agent OS from a terminal.",
        modules=("agentos/cli.py", "agentos/__main__.py", "agentos/tui*.py", "agentos/work_cli.py",
                 "agentos/projection_cli.py", "agentos/doctor.py", "agentos/uninstall.py",
                 "agentos/setup_readiness.py"),
        tests=("test_work_cli",), docs=("docs/INSTALL.md",),
        gap="Packaging, a throwaway demo, updates and uninstall (roadmap E22)."),
    Feature(
        id="FEAT-019", title="Graph store on PostgreSQL", owner="storage",
        summary="The append-only graph, job queues and projections live in PostgreSQL on the core.",
        modules=("agentos/storage/*", "agentos/postgres_import.py", "agentos/external_postgres.py"),
        tests=("test_storage", "test_sql_capture")),
    Feature(
        id="FEAT-020", title="Identity, governance and credentials", owner="identity",
        summary="Principals, grants, signed owner materials and brokered credentials control who may do what.",
        modules=("agentos/governance_*.py", "agentos/principals.py", "agentos/credential_broker*.py",
                 "agentos/access_broker.py", "agentos/github_app.py", "agentos/delegation*.py", "agentos/roles.py",
                 "agentos/storage/governance*.py"),
        tests=("test_access_broker",), docs=("docs/SECURITY_THREAT_MODEL.md", "docs/identity-owner-setup.md"),
        gap="Passkeys, custom permissions, two-person approval and recovery (roadmap E05)."),
    Feature(
        id="FEAT-021", title="Security findings and assurance", owner="security",
        summary="Scanners and authorization probes record findings that block the exact head until a verified fix.",
        modules=("agentos/security_*.py", "agentos/assurance_suite.py", "agentos/risk_register.py",
                 "agentos/skillscan.py"),
        tests=("test_security_authz",), docs=("docs/SECURITY_THREAT_MODEL.md",),
        gap="Owner and deadline on findings; overdue and reopened views (roadmap C13)."),
    Feature(
        id="FEAT-022", title="Effects, tool interrupts and credential gateway", owner="security",
        summary="Consequential operations go through a typed gateway and can pause for a person.",
        modules=("agentos/effect_gateway.py", "agentos/tool_*.py", "agentos/broker_protocol.py",
                 "agentos/runner/claude_transport.py", "agentos/runner/claude_process.py",
                 "agentos/runner/claude_remote.py", "agentos/runner/codex_process.py"),
        tests=("test_claude_transport", "test_claude_process", "test_remote_runner", "test_codex_process"),
        gap="Every other consequential operation; compensation and duplicate answers (roadmap E06, E09)."),
    Feature(
        id="FEAT-023", title="Usage, cost and analytics", owner="analytics",
        summary="Usage, cost, the scoreboard, the graph mart and the factory report describe how Agent OS performs.",
        modules=("agentos/usage.py", "agentos/scoreboard*.py", "agentos/*_analytics.py", "agentos/graph_film.py",
                 "agentos/graphmart_incremental.py", "agentos/portfolio.py", "agentos/report_graph.py",
                 "agentos/pulse.py", "agentos/storage/scoreboard*.py", "agentos/storage/report*.py"),
        tests=("test_graphmart", "test_pulse", "test_report_walks"),
        docs=("docs/OPERATIONS.md",), runbooks=("docs/runbooks/stale-factory-report.md",),
        live_check="factory_report",
        gap="The scoreboard is off by policy (scoreboard.background_refresh)."),
    Feature(
        id="FEAT-024", title="Infra watchdog and end-to-end check", owner="operations",
        summary="Monitors page on stalls and errors, and an hourly end-to-end Build proves the pipeline works.",
        modules=("agentos/system_health.py", "agentos/monitor_registry.py", "agentos/log_signals.py", "agentos/incidents.py",
                 "agentos/flight_recorder.py", "agentos/heap_report.py", "agentos/progress_activity.py",
                 "agentos/progress_health.py", "agentos/slowdown_ideas.py"),
        tests=("test_infra_watchdog", "test_database_performance"), live_check="e2e_check"),
    Feature(
        id="FEAT-025", title="Corpus, memory and research", owner="operations",
        summary="Notes, plans, research and memories are indexed for retrieval by every agent.",
        modules=("agentos/corpus*.py", "agentos/chunking.py", "agentos/memory*.py", "agentos/failure_index.py"),
        docs=("corpus/README.md", "corpus/TOOLBOOK.md")),
    Feature(
        id="FEAT-026", title="Rules, invariants, features and architecture contracts", owner="architecture",
        summary="Learned rules, invariants, features and module boundaries are registries checked by tests.",
        modules=("agentos/rule_registry.py", "agentos/invariants.py", "agentos/feature_registry.py",
                 "agentos/architecture_*.py", "agentos/sunsets.py", "agentos/deslop.py", "agentos/prose_slop.py",
                 "agentos/detectors.py", "agentos/move_proof.py", "agentos/orientation_map.py",
                 "agentos/impact*.py", "agentos/change_requirements.py"),
        tests=("test_rule_registry", "test_feature_registry", "test_invariants", "test_change_requirements"),
        docs=("docs/RULES.md", "docs/INVARIANTS.md", "docs/FEATURES.md", "docs/runbooks/README.md")),
    Feature(
        id="FEAT-027", title="Backups, checkpoints and audit packages", owner="storage",
        summary="State is checkpointed, restorable, and exportable as a verifiable audit package. Database-only B2 backups have verified retrieval and bounded retention.",
        modules=("agentos/backup.py", "agentos/cloud_backup.py", "agentos/audit_*.py", "agentos/replay.py", "agentos/control_evidence.py"),
        tests=("test_audit_package", "test_cloud_backup")),
    Feature(
        id="FEAT-028", title="Visual and browser proof", owner="verification",
        summary="Screens are captured and compared, and browser proofs record interactions for review.",
        modules=("agentos/visual_*.py", "agentos/browser_*.py", "agentos/design_fabrication_gate.py",
                 "agentos/criterion_browser.py"),
        gap="Before and after previews (roadmap E28)."),
    Feature(
        id="FEAT-029", title="Harness evaluation and maintenance", owner="analytics",
        summary="Proposed harness changes are evaluated on held-out tasks before they ship.",
        modules=("agentos/brain_eval.py", "agentos/calibration.py", "agentos/harness_proposals.py",
                 "agentos/instruction_experiments.py", "agentos/maintenance_*.py"),
        gap="Proof of customer value and evaluated harness improvement are unbuilt (roadmap E20, E26)."),
    Feature(
        id="FEAT-030", title="Repositories and enrollment", owner="runtime",
        summary="Repositories are registered, observed and enrolled to hosts per project.",
        modules=("agentos/repositor*.py", "agentos/repo_identity.py", "agentos/git_inspection.py",
                 "agentos/upstream_integration.py", "agentos/paths.py")),
    Feature(
        id="FEAT-031", title="Agent protocols and adapters", owner="runtime",
        summary="Standard agent protocols connect engines and review surfaces to the run path.",
        modules=("agentos/agent_protocol.py", "agentos/codex_app_server.py",
                 "agentos/acp_qualification.py"),
        gap="Adapters are not connected to a real engine; review surfaces have no client yet (roadmap E16, E17)."),
    Feature(
        id="FEAT-032", title="iPhone and iPad app", owner="product",
        summary="The native app shows Work and Builds, answers cards and edits the iPad Canvas.",
        modules=("apps/ios/AgentOS/*",), tests=("test_ios_contract",),
        gap="Phone return-to-work and iPad Canvas editing screens (roadmap E18, PX10)."),
    Feature(
        id="FEAT-033", title="Runtime policy", owner="runtime",
        summary="Typed, bounded settings change Agent OS behavior live, and a change that voids open cards is refused.",
        modules=("agentos/policy.py", "agentos/policy_requeue.py"), tests=("test_policy_api",), docs=("docs/OPERATIONS.md",)),
)


ROADMAP: tuple[RoadmapItem, ...] = (
    RoadmapItem("E01", "Trust-policy release profile", "done", "build", "FEAT-005"),
    RoadmapItem("E02", "Qualified execution isolation", "partial", "build", "FEAT-006",
                "Network egress and replayed-result drills; macOS and Linux qualification."),
    RoadmapItem("E03", "Security findings and blocking checks", "mostly", "build", "FEAT-021",
                "Scanners must be installed on each host; not checked."),
    RoadmapItem("E04", "Portable private audit packages", "done", "build", "FEAT-027"),
    RoadmapItem("E05", "Passkeys and multi-user governance", "partial", "parked", "FEAT-020",
                "After v1; one owner until then (D18, Brian 2026-11-06). Left: passkeys, custom permissions, "
                "one- and two-person approval, recovery, client screens."),
    RoadmapItem("E06", "Typed effect and credential gateway", "partial", "build", "FEAT-022",
                "Every other consequential operation."),
    RoadmapItem("E07", "Governed rules, tools and agent configuration", "mostly", "build", "FEAT-026",
                "Not checked that skills and tool descriptions are in the same snapshot."),
    RoadmapItem("E08", "Risk register and control coverage", "mostly", "build", "FEAT-021",
                "Accountable owner per asset not confirmed."),
    RoadmapItem("E09", "Durable tool interrupts and localized recovery", "partial", "build", "FEAT-022",
                "Compensation; disconnects and duplicate phone answers; what completed on cancel."),
    RoadmapItem("E10", "Risk-aware decision packets", "mostly", "build", "FEAT-014",
                "Not checked on every kind of decision."),
    RoadmapItem("E11", "Plan-versus-result reconciliation", "mostly", "build", "FEAT-007",
                "The audit listed nothing missing but did not mark it done; re-check against its requirements."),
    RoadmapItem("E12", "Executable dependent Programs", "partial", "build", "FEAT-003",
                "One combined result; final acceptance."),
    RoadmapItem("E13", "Functional code and impact map", "mostly", "build", "FEAT-026",
                "The audit listed nothing missing but did not mark it done; re-check against its requirements."),
    RoadmapItem("E14", "Review-to-reusable workflow", "done", "build", "FEAT-013"),
    RoadmapItem("E15", "Governed context and learning", "done", "build", "FEAT-025"),
    RoadmapItem("E16", "Standards-based agent adapters", "partial", "build", "FEAT-031",
                "Not connected to a real engine or to the run path."),
    RoadmapItem("E17", "Structured review surfaces over protocols", "partial", "build", "FEAT-031",
                "No client renders it."),
    RoadmapItem("E18", "Mobile return-to-work and team handoff", "partial", "build", "FEAT-032",
                "The phone app; revoked access; operator takeover; connection state."),
    RoadmapItem("E19", "Review-capacity-aware queue", "never", "build", "FEAT-001",
                "Dropped by a cleanup rule when its prerequisite E20 had a closing note."),
    RoadmapItem("E20", "Proof of customer value", "doc", "build", "FEAT-029", "Everything."),
    RoadmapItem("E21", "End-to-end release and recovery evidence", "partial", "build", "FEAT-010",
                "Customer release integrations; feature probes on the deployed build."),
    RoadmapItem("E22", "Install, readiness and first verified result", "partial", "build", "FEAT-018",
                "Packaging, throwaway demo, updates, uninstall."),
    RoadmapItem("E23", "Customer-owned connectors and hosted qualification", "never", "parked", "",
                "Parked with the hosted service (D19, Brian 2026-11-06)."),
    RoadmapItem("E24", "Recoverable operation and incident handling", "partial", "build", "FEAT-011",
                "Storage exhaustion handling; incident investigation."),
    RoadmapItem("E25", "Adversarial assurance regression suite", "partial", "build", "FEAT-021",
                "Attack coverage itself not checked."),
    RoadmapItem("E26", "Evaluated harness improvement", "never", "build", "FEAT-029",
                "Dropped by a cleanup rule when its prerequisite E20 had a closing note."),
    RoadmapItem("E27", "Inspectable autonomy policy", "never", "build", "FEAT-013",
                "Dropped by a cleanup rule when its prerequisite E15 shipped."),
    RoadmapItem("E28", "Reviewable product intent and visual acceptance", "mostly", "build", "FEAT-028",
                "Before and after previews."),
    RoadmapItem("E29", "Control evidence and audit review workspace", "mostly", "build", "FEAT-027",
                "SIEM and ticket links, deferred by the item itself."),
    RoadmapItem("E30", "Commercial service operations", "parked", "parked", "",
                "Commercial service waits until Brian decides to sell (2026-11-02)."),
    RoadmapItem("C01", "Compare complete product experiences and fix the highest-friction steps", "parked",
                "parked", "", "Brand and design are outside Agent OS (Brian, 2026-10-31)."),
    RoadmapItem("C02", "Make request, review and return-to-work one coherent flow", "parked", "parked", "",
                "Brand and design are outside Agent OS (Brian, 2026-10-31)."),
    RoadmapItem("C03", "Apply the approved visual design and accessible interaction patterns", "parked",
                "parked", "", "Brand and design are outside Agent OS (Brian, 2026-10-31)."),
    RoadmapItem("C04", "Explain blocked work and recovery in plain language", "mostly", "build", "FEAT-015",
                "Not re-checked against all seven failure kinds."),
    RoadmapItem("C05", "Give users clear notification preferences and dependable deep links", "partial",
                "build", "FEAT-014", "A screen to change preferences; notification deep links on web and phone."),
    RoadmapItem("C06", "Send line-level diff feedback back to the coding agent", "partial", "build", "FEAT-008",
                "Any screen; drafts kept across refresh and devices."),
    RoadmapItem("C07", "Add an eligible official Sign in with ChatGPT integration", "doc", "owner", "FEAT-020",
                "Owner steps first (D20, Brian 2026-11-06): registration facts, a security contact, a fresh "
                "capture of OpenAI's pages and an access request; no code before them."),
    RoadmapItem("C08", "Show model payment routes and recover from limits without surprise charges", "partial",
                "build", "FEAT-005", "Recovery when a limit stops a run, and its proofs."),
    RoadmapItem("C09", "Accept and verify changes produced by an external harness", "mostly", "build",
                "FEAT-009", "Command line only; no screen."),
    RoadmapItem("C10", "Expose candidate-bound acceptance as a required GitHub check", "mostly", "build",
                "FEAT-009", "No live proof on a throwaway repository; incoming events are not authenticated."),
    RoadmapItem("C11", "Offer a private deployment trust view with matching JSON", "mostly", "build", "FEAT-015",
                "The audit listed nothing missing but did not mark it done; re-check against its requirements."),
    RoadmapItem("C12", "Connect one validated issue tracker to the existing work flow", "parked", "parked", "",
                "Deferred by its own rule: no validated Linear or Jira use."),
    RoadmapItem("C13", "Investigate security findings and close them only after a verified fix", "partial",
                "build", "FEAT-021", "Owner and deadline; overdue and reopened views; app authorization checks."),
    RoadmapItem("PX01", "Define and apply a distinctive public brand and positioning", "parked", "parked", "",
                "Brand and design are outside Agent OS (Brian, 2026-10-31)."),
    RoadmapItem("PX02", "Ship consistent product copy and complete cross-surface documentation", "doc", "build",
                "FEAT-015", "Everything; its later Builds were never queued."),
    RoadmapItem("PX03", "Unify Work and Build contracts across API, MCP and terminal clients", "partial",
                "build", "FEAT-015", "Shared fixtures with web and phone; stale, revoked and reconnect cases."),
    RoadmapItem("PX04", "Deliver the complete small-team collaboration experience", "doc", "parked", "FEAT-020",
                "After v1; one owner until then (D18, Brian 2026-11-06)."),
    RoadmapItem("PX05", "Make Work and Library findable at realistic project scale", "partial", "build",
                "FEAT-015", "The search screens; filters kept across navigation; phone widths; keyboard."),
    RoadmapItem("PX06", "Build and qualify the native macOS Agent OS companion", "doc", "parked", "",
                "After v1 (D21, Brian 2026-11-06)."),
    RoadmapItem("PX07", "Qualify and deliver native Windows support for the core workflow", "parked", "parked", "",
                "Windows needs machines Brian has not approved (2026-10-31)."),
    RoadmapItem("PX08", "Qualify and deliver native Linux desktop support for the core workflow", "partial",
                "parked", "", "After v1 (D22, Brian 2026-11-06). Left: the desktop app."),
    RoadmapItem("PX09", "Deliver qualified Android supervision and return-to-work", "parked", "parked", "",
                "Android needs machines Brian has not approved (2026-10-31)."),
    RoadmapItem("PX10", "Finish first-class iPad Canvas editing and visual review", "partial", "build",
                "FEAT-032", "The iPad editing screens."),
    RoadmapItem("PX11", "Complete adjacent research and design work as versioned product results", "doc",
                "parked", "", "Parked until pilot customers exist (D23, Brian 2026-11-06); brand and design "
                "are outside Agent OS (2026-10-31)."),
)


def module_paths() -> tuple[str, ...]:
    """Every module path ``agentos/architecture_modules.json`` describes."""
    data = json.loads(MODULE_MAP.read_text(encoding="utf-8"))
    return tuple(sorted(entry["path"] for entry in data["modules"]))


def claims(feature: Feature, paths: Sequence[str]) -> tuple[str, ...]:
    """The paths a feature's module patterns match."""
    return tuple(path for path in paths if any(fnmatchcase(path, pattern) for pattern in feature.modules))


def unclaimed(registry: Sequence[Feature] | None = None, paths: Sequence[str] | None = None) -> tuple[str, ...]:
    """Mapped modules no feature claims."""
    entries = FEATURES if registry is None else registry
    paths = module_paths() if paths is None else paths
    claimed = {path for feature in entries for path in claims(feature, paths)}
    return tuple(path for path in paths if path not in claimed)


def _repo_files(pattern: str) -> bool:
    if any(char in pattern for char in "*?["):
        root = pattern.split("*", 1)[0].rsplit("/", 1)[0] or "."
        base = REPO_ROOT / root
        return base.is_dir() and any(
            fnmatchcase(path.relative_to(REPO_ROOT).as_posix(), pattern)
            for path in base.rglob("*") if path.is_file())
    return (REPO_ROOT / pattern).is_file()


def _one_line(owner: str, name: str, value: str, *, required: bool = True) -> None:
    if (required and not value.strip()) or "\n" in value:
        raise FeatureError(f"{owner}: {name} must be one non-empty line")


def _verify_feature(feature: Feature) -> None:
    if not isinstance(feature, Feature):
        raise FeatureError(f"registry entry is not a Feature: {feature!r}")
    if not _ID.fullmatch(feature.id):
        raise FeatureError(f"{feature.id}: id must look like FEAT-001")
    for name in ("title", "summary"):
        _one_line(feature.id, name, getattr(feature, name))
    _one_line(feature.id, "gap", feature.gap, required=False)
    if not feature.summary.endswith("."):
        raise FeatureError(f"{feature.id}: summary must end in '.'")
    if feature.owner not in OWNERS:
        raise FeatureError(f"{feature.id}: owner {feature.owner!r} is not one of {OWNERS}")
    if not feature.modules:
        raise FeatureError(f"{feature.id}: a feature names the modules that implement it")
    for pattern in feature.modules:
        if not _repo_files(pattern):
            raise FeatureError(f"{feature.id}: module pattern matches no file: {pattern}")
    for test in feature.tests:
        if not _TEST.fullmatch(test) or not (REPO_ROOT / "tests" / f"{test}.py").is_file():
            raise FeatureError(f"{feature.id}: test module does not exist: {test}")
    for path in feature.docs + feature.runbooks:
        if not (REPO_ROOT / path).is_file():
            raise FeatureError(f"{feature.id}: document does not exist: {path}")
    for path in feature.runbooks:
        if not path.startswith("docs/runbooks/"):
            raise FeatureError(f"{feature.id}: runbooks live under docs/runbooks/: {path}")
    if feature.live_check and feature.live_check not in LIVE_CHECKS:
        raise FeatureError(f"{feature.id}: live check {feature.live_check!r} is not one of {tuple(LIVE_CHECKS)}")


def _verify_roadmap(items: Sequence[RoadmapItem], feature_ids: frozenset[str]) -> None:
    seen: set[str] = set()
    for item in items:
        if not _ROADMAP_ID.fullmatch(item.id) or item.id in seen:
            raise FeatureError(f"roadmap id {item.id!r} is malformed or repeated")
        seen.add(item.id)
        _one_line(item.id, "title", item.title)
        _one_line(item.id, "gap", item.gap, required=False)
        if item.audited not in AUDITED:
            raise FeatureError(f"{item.id}: audited {item.audited!r} is not one of {AUDITED}")
        if item.intent not in INTENTS:
            raise FeatureError(f"{item.id}: intent {item.intent!r} is not one of {INTENTS}")
        if item.feature and item.feature not in feature_ids:
            raise FeatureError(f"{item.id}: feature {item.feature} does not exist")
        if item.audited != "done" and not item.gap:
            raise FeatureError(f"{item.id}: an unfinished item says what is missing")
        if item.intent != "build" and not item.gap:
            raise FeatureError(f"{item.id}: an item waiting on Brian or parked says why")


def verify_registry(registry: Sequence[Feature] | None = None,
                    roadmap: Sequence[RoadmapItem] | None = None,
                    baseline: frozenset[str] | None = None) -> None:
    """Resolve every feature and roadmap reference, and hold the coverage ratchet."""
    entries = list(FEATURES if registry is None else registry)
    ids = [feature.id for feature in entries]
    if len(ids) != len(set(ids)):
        raise FeatureError("feature ids repeat")
    for feature in entries:
        _verify_feature(feature)
    _verify_roadmap(ROADMAP if roadmap is None else roadmap, frozenset(ids))
    if registry is not None and baseline is None:
        return
    baseline = UNCLAIMED_BASELINE if baseline is None else baseline
    paths = module_paths()
    left = set(unclaimed(entries, paths))
    new = sorted(left - baseline)
    if new:
        raise FeatureError("modules no feature claims (add them to a feature's modules): " + ", ".join(new))
    stale = sorted(path for path in baseline if path not in left)
    if stale:
        raise FeatureError("claimed or removed modules still in UNCLAIMED_BASELINE (delete them): "
                           + ", ".join(stale))


def _refs(references: Sequence[str]) -> str:
    return ", ".join(f"`{reference}`" for reference in references)


DOC_HEADER = """# Agent OS features

DO NOT HAND EDIT. Rendered from `agentos/feature_registry.py:FEATURES` and
`ROADMAP`, and checked against them by `tests/test_feature_registry.py`, which
also resolves every module, test, document and runbook named below. Edit the
registry, then regenerate:

`python3 -m agentos.feature_registry --write-doc`

This page says what exists and where. It does not say whether a feature works
today: `python3 tools/feature_status.py` computes that from evidence (merged,
live on the core, live check passing, open requirements). The roadmap verdicts
are the 2026-11-06 delivery audit's, recorded as dated facts.
"""


def render_document(registry: Sequence[Feature] | None = None,
                    roadmap: Sequence[RoadmapItem] | None = None) -> str:
    entries = list(FEATURES if registry is None else registry)
    items = list(ROADMAP if roadmap is None else roadmap)
    paths = module_paths()
    lines = [DOC_HEADER, "## Features", "",
             "| Feature | Owner | Live check | Gap |", "| --- | --- | --- | --- |"]
    for feature in entries:
        lines.append(f"| {feature.id} {feature.title} | {feature.owner} | "
                     f"{feature.live_check or 'none'} | {feature.gap or ''} |")
    left = unclaimed(entries, paths)
    # The doc carries no module counts: two changes that each add a module
    # would both rewrite the same number, and the second to merge would be stale.
    lines += ["", f"{len(left)} mapped modules are in the unclaimed baseline, which may only shrink; "
              "every other mapped module belongs to a feature.", "",
              "## Roadmap (2026-11-06 audit)", "",
              "| Item | Audited | Intent | Feature | Missing |", "| --- | --- | --- | --- | --- |"]
    for item in items:
        lines.append(f"| {item.id} {item.title} | {item.audited} | {item.intent} | "
                     f"{item.feature or 'none'} | {item.gap} |")
    for status in AUDITED:
        count = sum(1 for item in items if item.audited == status)
        lines.append(f"\n- {status}: {count}" if status == AUDITED[0] else f"- {status}: {count}")
    for feature in entries:
        lines += ["", f"## {feature.id} — {feature.title}", "",
                  f"- **What it does:** {feature.summary}",
                  f"- **Owner:** {feature.owner}",
                  f"- **Modules:** {_refs(feature.modules)}"]
        if feature.tests:
            lines.append(f"- **Proved by:** {_refs(feature.tests)}")
        if feature.docs:
            lines.append(f"- **Docs:** {_refs(feature.docs)}")
        if feature.runbooks:
            lines.append(f"- **Runbooks:** {_refs(feature.runbooks)}")
        if feature.live_check:
            lines.append(f"- **Live check:** `{feature.live_check}`: {LIVE_CHECKS[feature.live_check]}")
        tracked = [item.id for item in items if item.feature == feature.id and item.audited != "done"]
        if tracked:
            lines.append(f"- **Unfinished roadmap items:** {', '.join(tracked)}")
        if feature.gap:
            lines.append(f"- **Gap:** {feature.gap}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    """``--write-doc`` renders docs/FEATURES.md; ``--check`` verifies the registry
    and the doc; ``--unclaimed`` prints modules no feature claims."""
    args = list(sys.argv[1:] if argv is None else argv)
    usage = "usage: python3 -m agentos.feature_registry [--write-doc | --check | --unclaimed]"
    if args == ["--help"]:
        print(usage)
        return 0
    if args == ["--write-doc"]:
        # The registry names this doc, so render it before checking the registry.
        DOC_PATH.write_text(render_document(), encoding="utf-8")
        verify_registry()
        return 0
    if args == ["--check"]:
        verify_registry()
        if DOC_PATH.read_text(encoding="utf-8") != render_document():
            print("docs/FEATURES.md is stale: python3 -m agentos.feature_registry --write-doc")
            return 1
        return 0
    if args == ["--unclaimed"]:
        for path in unclaimed():
            print(path)
        return 0
    print(usage)
    return 64


#: Modules mapped in ``agentos/architecture_modules.json`` that no feature
#: claimed when this registry began (2026-11-07). The list may only shrink.
UNCLAIMED_BASELINE: frozenset[str] = frozenset()


if __name__ == "__main__":
    raise SystemExit(main())
