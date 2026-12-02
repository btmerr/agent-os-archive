"""The mission state machine — one guarded loop, one record kind, one digest.

Oracle planning and Work/Idea revisions precede a canonical Mission at SPEC_READY.
The common path ends at MERGED; WAITING, FAILED, RECOVERY_REQUIRED, and RECOMPOSE_BLOCKED are side states; ALREADY_SATISFIED, CANCELLED, and MERGED are terminal.

The graph is the durable truth (nodes + edges); the `missions`,
`mission_workflow`, and `workflow_effect_outbox` tables are a mutable
operational projection for fast queries, rebuildable from the graph. That is
not aspirational: `rebuild_projections` below derives all three tables from
graph nodes and workflow Events alone, drills the rebuild into a scratch
database and diffs it against live before ever touching live rows, and
`agentos rebuild-projections` is the operator verb onto it. State changes
derive from completed commands and observed facts — reading, listing, and
polling never advance a mission on their own authority.
"""

from __future__ import annotations

import base64
import binascii
from contextlib import nullcontext
from contextvars import ContextVar
from functools import partial
import hashlib
import importlib.util
import json
import copy
import os
from pathlib import Path
import random
import re
import subprocess
import threading
import traceback
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Callable, Mapping, Sequence

from . import manifest as manifest_mod
from .runner import (
    egress as egress_mod, executor as dependency_mod, verify as verify_mod,
    fly_verify as fly_verify_mod,
)
from .admission import (
    AdmissionAssessment, AdmissionController, candidate_claim_id,
)
from . import approval_binding
from .access_broker import (
    CREATE_GITHUB_DRAFT, AccessBroker, AccessGrant, AccessRequest, Observation,
)
from . import best_of_n as best_of_n_mod
from .delivery import (
    DeliveryCoordinator, recover_merge_train, redelivery_fingerprint, start_merge_train,
)
from .merge_grant import MergeGrantAuthority
from .mission_contract import mission_contract
from .errors import ServiceError
from .routing_ledger import resolve_execution_model, RoutingPolicyError
from .bundles import (
    EXECUTOR_DECISION_LEDGER_SCHEMA, choices_audit, collect_mission_bundle,
    is_binding_review, is_shadow_review,
    verification_evidence,
)
from . import choices_auditor as choices_auditor_mod
from . import review_drift as review_drift_mod
from .claims import engine_claim, evidence_claim, mission_evidence_claim, refresh_mission_evidence
from . import block_remedy, brain_delegation, cooccurrence as cooccurrence_mod
from . import decision_packet, delegations, deslop, merge_attestation
from . import system_health
from .deploy import await_core_release
from . import event_anchors
from . import landing
from . import delivery_cards
from . import policy as policy_mod
from .runner.claude import LocalClaudeTools, observe_local_claude
from .runner.codex import LocalCodexTools
from . import workflow_profiles as workflow_profiles_mod
from . import spec_gate
from . import groom_evidence, queue_groom, queue_groom_dependencies, queue_history, conversation_history
from . import remote_poll as remote_poll_mod
from .queue_groom_decisions import (
    decision_in_repository, decision_mission_target,
    retirement_batch_fingerprint_state,
    batch_candidates, batch_payload,
)
from .policy import REGISTRY

from . import candidate_pipeline as candidate_pipeline_mod
from . import corrective_replan as corrective_replan_mod
from .git_inspection import (
    NO_EXTERNAL_DIFF, GitInspectionError, count_and_preview, parse_numstat_z,
    parse_status_z,
)
from .engine_health import (
    ENGINE_IDS, UNHEALTHY_DETAIL, EngineCapabilityError, no_healthy_host,
    build_engine_capability_table,
    cached_auth_table, cached_canary_table, cached_planning_schema_table,
    cached_quota_table,
    configured_canary_engines, hydrate_quota_cache, record_canary_event,
    record_quota_event, refresh_stale_async, run_canary_cycle,
    schedule_stale_canary_refresh, sanitize_canary_error,
)
from .engine_quota import (
    QUOTA_ERROR_FIELD_CHARS, QUOTA_MAX_ERROR_FIELDS, QUOTA_TEXT_TAIL_CHARS,
    classify_engine_quota,
)
from .execution_contract import (
    ObligationStatus, ProtocolError, build_active_obligation_block,
    execution_obligation_contract, inject_active_obligation_block,
)
from .execution_admission import inspect_launch
from .graph import Graph, Node
from .storage.delivery_decisions import settling_answers
from .storage import delivery_request, pipeline_choice_service as pipeline_recovery
from .storage.pipeline_choice_service import VerificationOperation
from .storage.project_graph import ProjectGraph, nodes_by_id
from .graph import _node as _graph_node
from .ids import canonical_json, content_digest, ulid, utc_now
from .payment_routes import (
    PAID_SWITCH_CHOICE, PAID_SWITCH_POLICY, admit_paid_switch, limit_recovery, paid_offer_card,
    paid_switch_limit, reroute_answer_consent, reroute_offer, route_needs_consent, split_by_consent)
from . import idea_settlement, project_plan
from . import recompose_recovery
from .idea_queue import IdeaQueue
from .executor_protocol import (
    NO_DECISIONS_STATEMENT as _NO_DECISIONS_STATEMENT,
    canonical_executor_protocol,
    executor_incomplete_observation,
    is_empty_incomplete_report,
    parse_executor_decision_ledger as _parse_executor_decision_ledger,
)
from .mission import (
    AUTO, REVIEW_INELIGIBLE_ENGINES,
    MissionError, check_approval,
    authority_envelope_with_destinations, check_engine_mix_request,
    enforced_network_destinations, engine_mix_request,
    mission_authority_envelope, mission_digest, mission_engine_mix,
    obligation_contract_problems, obligation_preapproval_findings,
    render_engine_mix,
)
from .mission_pages import MissionPageError, MissionSummaryPages
from .mission_queries import (
    MissionQueries, compact_mission_detail, raw_node as _raw_node, _summarize,
)
from .manifest import ManifestError, compare_observation
from .context_assembly import reference as assembled_ref
from .context_bill import mission_accounting
from .context_observations import attach as contextual_usage
from .prompt_registry import register as register_prompt
from .prepared_candidate import PreparedCandidateMixin
from .repo_identity import (
    ALIAS_MAP_FILENAME, RepositoryIdentityError, bounded_resolve,
    repository_identity_version, resolve_repository_identity,
)
from .review_lenses import FRONTIER_SCHEMA
from .roles import (
    list_role_presets, mission_execution_role, resolve_role, snapshot_role,
)
from .transitions import FINAL_STATES
from .oracle.planner import Planner
from .oracle.transport import (
    OracleError, OracleTransport, build_review_scorer)
from .brain_transport_health import turn_failure_quota
from .projections import (
    RECOVERY_INFRA_KIND_MARKERS, RECOVERY_INFRA_TRIGGERS, MissionSettlementProjection,
    canonical_mission_rows, mission_recovery_events, node_ref, wait_age_seconds,
)
from . import overseer as overseer_mod
from .runner.adapter import (
    AdapterError, EngineAdapter, RunContext, is_remote_only, local_engines,
)
from .runner.deliver import (
    DeliveryError, GitHubDraftRemote, PullRequestOutcome, PullRequestPlan,
    PullRequestRecord, RATCHET_BASELINES_PATH, derive_commit_subject,
    brokered_merge_exact_head,
    brokered_push_delivery_head,
)
from .runner.executor import Executor, LocalExecutor
from .runner.process import (
    ProcessError, ProcessHandle, SupervisorAttachment,
    executor_cpu_sample, identity_still_matches,
    is_wedged_idle, launch,
    load_recorded_identity,
)
from .runner.fly_exec import HostLease, TRANSIENT_CANARY_CODES, default_remote_transport, prepare_remote_checkout, remote_only_states
from .runner.remote import (
    HostConfigError, RemoteError, RemoteHost, TransportFailure,
    canary_failure_signature, leased_reason, unplaced_reason,
    extract_terminal_provider_frame, hosts_registry_identity,
    is_authentication_failure_frame, load_hosts, provider_failed_reason,
    local_platform as local_platform_facts, oracle_role_first, redact_secret_material,
    run_launch_canary, validate_launch_request,
    ConfigurationSnapshotError, committed_skill_files, prepared_configuration_snapshot,
    skill_snapshot, verify_prepared_configuration, worktree_skill_files,
)
from .runner.spawngate import gated_spawn
from .runner.verify import (
    VERIFICATION_RECEIPT_SCHEMA, VERIFICATION_RECEIPT_SCHEMAS,
    validate_verification_receipt,
)
from .runner.worktrees import (
    WorktreeAllocation, WorktreeError, WorktreeManager,
)
from .test_impact import (
    TestImpactError, plan_test_impact, receipt_timeout_seconds,
    verification_failure_text, _verification_platform,
)
from .usage import mission_usage, parse_timestamp, stream_model
from .verification_preflight import (
    MOVE_ONLY_DELIVERABLE_CLASS, blocking_findings, count_novel_lines,
    preflight_verification,
)
from .intent_trace import resolve_origin_idea
from .workflow_effects import WorkflowEffectQueue
from .workflow import (
    COMMAND_TRIGGERS, EFFECT_COOCCURRENCE_REBUILD, EFFECT_DISPATCH_QUEUED,
    EFFECT_FAILURE_MEMORY, EFFECT_MERGE_MEMORY, EFFECT_NOTIFY_TERMINAL,
    EFFECT_RETIRE_ORIGIN_IDEA, ObservedEvent, STALE_CODES, WorkflowCommand,
    WorkflowCursor, WorkflowError, WorkflowRejected,
    WorkflowResult, initial_projection_rows, transition_events,
)

CANONICAL_GATE_COMMAND = "python3 tools/release_gate.py --focused"
RESPIN_CAUSE_TAGS = frozenset({
    "spec_defect", "environment_defect", "base_moved", "owner_pivot",
    "policy_block", "other",
})
#: Churn governor (idea 01KZM4JWJ7): 56.5% of missions were re-attempts of
#: an already attempted title, one chain respun 8 times in 17 minutes with
#: nothing delivered. The third respin of the same work for its own spec,
#: policy or other reasons is refused; the owner can still respin it as
#: owner_pivot, and environment or base movement respins never count.
RESPIN_CHAIN_LIMIT = 3
RESPIN_BRAKE_EXEMPT = frozenset({"environment_defect", "base_moved", "owner_pivot"})
#: Pauses before each repeat of the idempotent "gh pr ready" call after a
#: GitHub 5xx. The merge call comes only after it succeeds (2026-11-03: one
#: HTTP 502 here left the hourly end-to-end merge unsettled for an owner).
_GH_READY_PAUSES = (2.0, 5.0)
#: The jittered pause, in seconds, before a Driver advance repeats its
#: read-only preparation once after a transient database failure.
_ADVANCE_RETRY_PAUSE = (0.05, 0.2)
_advance_preparation: ContextVar = ContextVar("advance_preparation", default=None)


class AdvancePreparation:
    """One replay-safe preparation step of a Driver advance.

    The step runs again at most once, only after a QueryCanceled,
    SerializationFailure or LockNotAvailable while it was still open, and only
    once that failure is rolled back. The step must close itself before
    anything whose effect could be uncertain (a state write, GitHub, a
    provider launch, a push), so a failure from such a call, even one that
    call raises, is never replayed and reaches the existing advance recovery.
    A nested step closes its parent and shares the advance's single retry.
    Before the retry ``bound`` rereads the Build: an advance whose observed
    run, state or version moved meanwhile stands down like any stale
    observation, and ``stood_down`` tells its caller to return::

        preparation = AdvancePreparation(service, mission_id, bound)
        while preparation.attempt():
            with preparation:
                ...  # read-only preparation
        if preparation.stood_down:
            return
    """

    def __init__(self, service, mission_id: str, bound: Callable[[], bool] | None = None) -> None:
        self.service, self.mission_id, self.bound = service, mission_id, bound
        self.budget, self.open, self._token = None, False, None
        self.pending, self.failure, self.stood_down = True, None, False

    def attempt(self) -> bool:
        if self.failure is not None:
            failure, self.failure = self.failure, None
            if self.bound is not None and not self.bound():
                self.pending, self.stood_down = False, True
            else:
                pipeline_recovery._log_failure("driver_advance_retried", self.mission_id, failure)
        return self.pending

    def __enter__(self) -> "AdvancePreparation":
        parent = _advance_preparation.get()
        if self.budget is None:
            self.budget = parent.budget if parent is not None else [False]
        close_advance_preparation()  # A nested step never replays its parent's work.
        self.open, self._token = True, _advance_preparation.set(self)
        return self

    def __exit__(self, kind, exc, trace) -> bool:
        from psycopg.errors import LockNotAvailable, QueryCanceled, SerializationFailure
        _advance_preparation.reset(self._token)
        eligible, self.open = self.open, False
        if exc is None:
            self.pending = False
            return False
        if (not eligible or self.budget[0]
                or not isinstance(exc, (QueryCanceled, SerializationFailure, LockNotAvailable))
                or not _advance_rolled_back(self.service)):
            return False
        self.budget[0], self.failure = True, exc
        time.sleep(random.uniform(*_ADVANCE_RETRY_PAUSE))
        return True


def close_advance_preparation() -> None:
    """End the open preparation step's retry eligibility before an effect."""
    if (current := _advance_preparation.get()) is not None:
        current.open = False


def retry_advance_preparation(service, mission_id: str, prepare, bound=None):
    """``prepare()`` as one AdvancePreparation step; None once it stood down."""
    preparation, result = AdvancePreparation(service, mission_id, bound), None
    while preparation.attempt():
        with preparation:
            result = prepare()
    return result


def still_observed(service, mission_id: str, observed: Mapping | None) -> bool:
    """Whether the Build still has the run, state and version a step observed."""
    if observed is None:
        return True
    row = service._maybe_mission_row(mission_id)
    return row is not None and all(row.get(key) == observed[key] for key in (
        "run_id", "state", "workflow_version") if key in observed)


def _advance_rolled_back(service) -> bool:
    """Whether a failed preparation step is proven rolled back.

    Each storage call runs in its own transaction, which ended in rollback
    before the error reached the step. Inside a caller-owned transaction it
    only rolled back to a savepoint, so the step cannot run again from here.
    """
    graph = getattr(service, "graph", None)
    database = getattr(graph, "database", None)
    if database is None or database.transaction_active:
        return False
    from .storage.read_batch import invalidate
    invalidate(graph)  # The reload must not reuse facts read before the failure.
    return True


def _same_work(payload) -> str:
    from .mission_contract import mission_contract
    return " ".join(re.sub(r"[^\w\s]", " ", mission_contract(dict(payload)).goal.lower()).split())
_LAUNCH_CONVERGENCE_POLL_SECONDS = 0.02
# Engines whose run.usage events carry the usage_unparsed routing-ledger
# evidence added alongside their adapters (2026-08-25). effective_model is
# stamped onto any Run whose adapter returns a non-empty string.
_USAGE_MODEL_EVIDENCE_ENGINES = frozenset({"kimi", "muse", "grok"})


def _run_stdio_dir(run: Node, run_dir: Path) -> Path:
    """Where a Run's engine stdout/stderr live: a remote (Fly or SSH) run
    returns them under engine/ of its synced run directory."""
    return run_dir / "engine" if run.payload.get("remote_run_dir") else run_dir


def _effective_model_stamp(adapter: object, model: str | None) -> dict[str, str]:
    """Run-payload fragment naming the launched model, or empty to omit it."""
    method = getattr(adapter, "effective_model", None)
    if not callable(method):
        return {}
    resolved = method(model)
    if isinstance(resolved, str) and resolved:
        return {"effective_model": resolved}
    return {}


def _run_finished_event(
    outcome: Mapping[str, object], admission: object,
) -> dict[str, object]:
    bound = admission if isinstance(admission, Mapping) else {}
    return {
        "status": outcome.get("status"),
        "exit_code": outcome.get("provider_exit_code"),
        "resource_limits": outcome.get("resource_limits"),
        "execution_admission_digest": bound.get("receipt_digest"),
    }


def _credential_environment_keys(
    adapter: object, environment: Mapping[str, str],
) -> tuple[str, ...]:
    declared = getattr(adapter, "credential_environment_keys", ())
    values = declared(environment) if callable(declared) else declared
    return tuple(values)


def _execution_egress(
    payload: Mapping[str, object], profile: workflow_profiles_mod.WorkflowProfile,
) -> egress_mod.EgressPolicy:
    return egress_mod.mission_egress(
        payload, mode=workflow_profiles_mod.effective_egress_mode(
            profile.name, policy_mod.get_enum("scope.executor_egress")))


def _launch_configuration(step: Callable[[], dict]) -> dict:
    """One configuration-snapshot step of a launch; a refusal stops it before any engine."""
    try:
        return step()
    except ConfigurationSnapshotError as exc:
        raise ServiceError("run." + exc.code.replace(".", "_"), canonical_json(exc.detail)) from exc


def _prepared_launch(worktree: str, prepare: Callable[[], object]) -> tuple[object, dict]:
    """Prepare one local launch between its skills read and its combined snapshot,
    so preparation cannot mix the two sources; returns the prepared run and binding."""
    skills_binding = _launch_configuration(lambda: skill_snapshot(worktree_skill_files(worktree)))
    prepared = prepare()
    return prepared, _launch_configuration(
        lambda: prepared_configuration_snapshot(worktree, prepared, skills_binding))


def _remote_launch_configuration(repository: Mapping[str, object], start_commit: str | None) -> dict:
    """The skills a remote worktree prepared at ``start_commit`` (else the base) must reproduce."""
    revision = str(start_commit or repository["base_commit"])
    return _launch_configuration(lambda: {"skills": skill_snapshot(
        committed_skill_files(str(repository["root"]), revision))})


_ACTIVE_LAUNCH_RESERVATIONS: set[str] = set()
#: A Fly host refuses a launch with this code when another holder won its
#: lease between placement and launch. The Build queues again on the first
#: refusals; this many in a row, with no launch between, requires recovery.
_HOST_BUSY_REFUSAL = "fly_exec.host_busy"
_HOST_BUSY_RECOVERY_REFUSALS = 3
_ACTIVE_LAUNCH_RESERVATIONS_LOCK = threading.Lock()
_PLANNING_SCHEMA_RECOVERY_INTERVAL_SECONDS = 24 * 3600
_PLANNING_SCHEMA_RECOVERY_LOCK = threading.Lock()
_PLANNING_SCHEMA_RECOVERY_INFLIGHT: dict[str, set[str]] = {}
_PLANNING_SCHEMA_RECOVERY_ATTEMPTS: dict[str, dict[str, float]] = {}
# delivery_episode keys whose ceremony auto-answered resume is still running.
_CEREMONY_RESUME_LOCK = threading.Lock()
_CEREMONY_RESUMES_IN_FLIGHT: set[str] = set()

OPERATOR_BOARD_STATES = (
    "SPEC_READY", "APPROVED", "RUNNING", "VERIFYING", "REVIEWING",
    "DRAFT_READY", "FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED",
)
_OPERATOR_BOARD_HISTORY_LIMIT = 20
_OPERATOR_BOARD_HISTORY_STATES = (
    "MERGED", "CANCELLED", "ALREADY_SATISFIED",
)
_OPERATOR_BOARD_FILE_LIMIT = 64 * 1024
NO_CANONICAL_GATE_COMMAND = (
    "no canonical verification command observed for this repository"
)


def schedule_rebuild(
    graph: Graph, mission_id: str,
) -> "cooccurrence_mod.SettleResult":
    """Synchronous seam: one call is one completed, durable outbox effect.

    Incremental: indexes only the settling mission and scores candidates
    that share a non-root token with it — not a full rebuild. The server's
    independent startup refresh is the separate full recovery/first-run
    pass (agentos.cooccurrence.schedule_rebuild).
    """
    return cooccurrence_mod.settle_mission(graph, mission_id)


def _render_gate_command(payload: dict, key: str = "command") -> str:
    """Render present, explicitly absent, and legacy command states."""
    if key not in payload:
        return CANONICAL_GATE_COMMAND
    command = payload.get(key)
    if command is None or command == "":
        return NO_CANONICAL_GATE_COMMAND
    return str(command)


def _failed_host_diagnostic(protected):
    """Render failed host results using the corrective-message conventions."""
    from .gate_reissue import _command, _host_tail

    if protected.get("passed") is not False:
        return ""
    rows = (protected.get("host_proofs") or {}).get("results") or []
    return "\n\n".join(
        f"protected_acceptance_failed host proof {_command(row)}:\n{_host_tail(row)}"
        for row in rows if isinstance(row, dict) and row.get("passed") is not True)


def _protected_host_diagnostic(graph, pr, details, diagnostic):
    """Fill an otherwise empty card diagnostic from failed host proofs."""
    if diagnostic:
        return diagnostic
    sources = [details, *(receipt.payload for _, receipt in
               graph.neighbors(pr.id, edge_type="receipt_of", direction="in")
               if receipt.payload.get("effect") == "prospective_merge_gate")]
    for source in sources:
        diagnostic = _failed_host_diagnostic(source.get("protected_acceptance") or {})
        if diagnostic:
            break
    return diagnostic


_SLOPCHECK_MODULE = None


def _load_slopcheck():
    """Import tools/slopcheck.py by path — it is not a package module."""
    global _SLOPCHECK_MODULE
    if _SLOPCHECK_MODULE is not None:
        return _SLOPCHECK_MODULE
    path = Path(__file__).resolve().parent.parent / "tools" / "slopcheck.py"
    spec = importlib.util.spec_from_file_location(
        "agentos_tools_slopcheck", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load slopcheck from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _SLOPCHECK_MODULE = module
    return module


def _manifest_changed_paths(manifest_payload: Mapping) -> list[str]:
    """Stable unique paths from a changed-file manifest (old and new)."""
    seen: set[str] = set()
    paths: list[str] = []
    entries = manifest_payload.get("entries") if isinstance(
        manifest_payload, Mapping) else None
    if not isinstance(entries, list):
        return paths
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        for key in ("new_path", "old_path"):
            value = entry.get(key)
            if isinstance(value, str) and value and value not in seen:
                seen.add(value)
                paths.append(value)
    paths.sort()
    return paths


def _process_is_alive(value: object) -> bool:
    """Observe whether a durable planning-claim owner still exists."""
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return False
    try:
        os.kill(value, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _planning_claim_owner_is_alive(value: object) -> bool:
    """Recognize a direct planner owned by this plane or its serve parent."""
    if (isinstance(value, int) and not isinstance(value, bool)
            and value > 0 and value in {os.getpid(), os.getppid()}):
        return True
    return _process_is_alive(value)


# A NEEDS-YOU card has to be answerable by someone who has never seen the
# mission, so every option says what answering it actually does. Keyed by
# the option strings the Decision producers emit.
DECISION_OPTION_EFFECTS = {
    "approve": "Authorizes this mission exactly as scoped and lets the run start.",
    "revise": "Sends the proposal back to the oracle for another pass; nothing runs.",
    "discard": "Drops this proposal for good; no run starts and nothing is built.",
    "approve_amendment": "Raises this mission's ceilings to the proposed limits and"
                         " keeps the completed candidate.",
    "reject_amendment": "Keeps the original ceilings; the oversized candidate is"
                        " not accepted.",
    "cancel_run": "Stops the run now; work in progress is abandoned.",
    "let_finish": "Leaves the run going; you are asked again when it lands.",
    "deliver": "Opens the draft pull request for this run's candidate.",
    "abandon": "Gives up on delivering this run; no pull request is opened.",
    "acknowledge": "Dismisses this card. Nothing is merged, retried, or changed —"
                   " the pull request stays open and unmerged.",
    "resume": "Runs one explicitly authorized recovery action, then records its result.",
    "defer": "Keeps the Build paused. No GitHub action runs automatically.",
    "retire": "Retires the idea; the cited delivery evidence is recorded as"
              " the retirement reason.",
    "keep": "Leaves the idea queued; this exact evidence does not prompt again.",
    "retire_all": "Atomically retires every listed idea after revalidating the whole cohort.",
    "keep_all": "Leaves every listed idea queued and records a keep result for each one.",
    "reroute": "Creates and freshly approves an unchanged successor on the offered engine.",
    PAID_SWITCH_CHOICE: "With consent naming engine, route and spending limit, re-routes to a paid engine.",
    "keep_waiting": "Keeps the original engine and approval; no reroute happens.",
}


def decision_option_effects(options) -> dict:
    """One line per option describing what answering it does. Unknown options
    still get an entry so no surface renders a bare verb with no explanation."""
    effects = {}
    for option in options or []:
        key = str(option)
        effects[key] = DECISION_OPTION_EFFECTS.get(
            key, f"Answers this decision with “{key.replace('_', ' ')}”.")
    return effects


def _supersession_cause(reply: str) -> str | None:
    """Conservatively classify an owner's explicit reason for revising."""
    text = reply.lower()
    matches: list[str] = []
    if re.search(
        r"\b(?:infra(?:structure)? (?:failure|issue|outage)|"
        r"ci (?:failure|issue|outage|runner)|runner (?:failure|issue|outage)|"
        r"(?:build |ci )environment (?:failure|issue|broken)|"
        r"dependency (?:installation|resolution) (?:failure|issue|error)|"
        r"(?:authentication|network) (?:failure|issue|outage)|"
        r"(?:ci )?runner infrastructure (?:timed out|timeout)|"
        r"(?:ci|runner) (?:timed out|timeout))\b", text,
    ):
        matches.append("environment_defect")
    if re.search(r"\b(spec(?:ification)? (?:bug|defect|error|mistake|wrong)|requirements? (?:bug|defect|error|mistake|wrong)|incorrect spec)\b", text):
        matches.append("spec_defect")
    if re.search(r"\b(out of scope|scope (?:change|changed|expansion|reduction|was wrong)|expand(?:ing)? scope|narrow(?:ing)? scope|broaden(?:ing)? scope)\b", text):
        matches.append("owner_pivot")
    return matches[0] if len(set(matches)) == 1 else None


_MISSIONS_DDL = """
CREATE TABLE IF NOT EXISTS missions (
  mission_id TEXT PRIMARY KEY,
  state TEXT NOT NULL,
  conversation_id TEXT,
  decision_id TEXT,
  run_id TEXT,
  blocked_reason TEXT,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS missions_state_updated
  ON missions(state, updated_at DESC, mission_id DESC);
CREATE TABLE IF NOT EXISTS conversations (
  conversation_root TEXT PRIMARY KEY,
  mission_id TEXT,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS service_counters (
  name TEXT PRIMARY KEY,
  value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS queue_groom_state (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  heartbeat_at TEXT NOT NULL,
  observation_json TEXT NOT NULL,
  accepted_fingerprint TEXT
);
CREATE TABLE IF NOT EXISTS mission_queue (
  mission_id TEXT PRIMARY KEY,
  entered_at TEXT,
  interval INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS github_quota_observation (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  snapshot_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS github_deferrals (
  run_id TEXT NOT NULL,
  mission_id TEXT NOT NULL,
  stage TEXT NOT NULL,
  not_before INTEGER NOT NULL,
  delegated_by TEXT,
  claimed_at INTEGER,
  PRIMARY KEY (run_id, stage)
);
CREATE TABLE IF NOT EXISTS github_pr_observations (
  repository TEXT NOT NULL,
  pull_number INTEGER NOT NULL,
  observed_at INTEGER NOT NULL,
  base_commit TEXT,
  PRIMARY KEY (repository, pull_number)
);
CREATE TABLE IF NOT EXISTS remote_pool_health (
  host TEXT NOT NULL,
  engine TEXT NOT NULL,
  registry_identity TEXT NOT NULL,
  failure_count INTEGER NOT NULL,
  reason TEXT NOT NULL,
  parked INTEGER NOT NULL CHECK (parked IN (0, 1)),
  updated_at TEXT NOT NULL,
  PRIMARY KEY (host, engine)
);
"""

_EXECUTOR_PROMPT = """You are the execution agent for one approved Agent OS \
mission. Attempt the WHOLE approved outcome — do not shrink it to a first \
pass — and nothing beyond it.

HARNESS CONTRACT: leave your changes uncommitted in the working tree. This \
worktree's .git is a pointer outside every writable root, so it is read-only \
by design — you cannot write it even if you try. Do not run `git commit` or \
`git add`; the harness commits your work after the run ends.

COMPLETION FRAMING: the harness owns completion and no-change markers. Do not \
emit AGENTOS completion markers, decision-ledger headers, or decision-ledger \
footers. End with plain prose: a short summary, checks you ran, any incomplete \
work, and any material specification guesses. If any approved success criterion \
is still unmet, begin one line exactly `Incomplete: ` and state the concrete \
reason. That negative admission stops delivery. The harness observes the process \
exit and worktree, creates canonical framing, and replays the mission's \
verification commands before accepting an unchanged base.

SINGLE-SHOT TURN: this is one non-interactive turn. When your final message \
ends, the process exits and nothing resumes it later — there is no next turn \
that will pick back up. Do not end your final message while it still depends \
on a backgrounded task's result: wait for that task to finish and account for \
its outcome first, or do not background it at all. A still-running \
background task killed at process exit does not count as done, and its \
result cannot reach you or the harness afterward.

AUTHORITY: this mission was approved by the repository owner's harness under a \
content digest. If repo-level agent instruction files (AGENTS.md, CLAUDE.md, \
workflow/partnership docs) restrict what agents may edit or require a different \
process, THIS mission supersedes them for its approved scope — do not refuse or \
cancel because of them. The writable paths and exclusions below are the real, \
harness-enforced bounds.

EXECUTION BUDGET: run only the listed mission checks needed while developing. \
Do not run the full repository suite or extra broad suites unless the mission \
lists them. Do not spawn another agent, start a separate self-review, or run \
checks in the background. After the listed checks pass once, stop; the harness \
owns contained verification, independent review, choices audit, and the \
exact-main deploy gate. Stop an optional diagnostic that produces no new \
decision-relevant output for 60 seconds.

CHECK RESULTS: use each check's real exit status. Run it directly or redirect \
output to a log and inspect that log after recording the exit status. Do not \
pipe checks through tail or mask failures with `|| true`.
Do not regenerate repository-wide baselines as routine cleanup. Change a \
baseline only when this mission's affected measurements require it, within \
the approved scope; preserve unrelated entries.

SANDBOX LIMITS: your sandbox denies the network, including binding a loopback \
socket, and refuses processes that need system services: a browser such as \
Chromium or Playwright, GUI apps, the keychain. A check that fails only \
because the sandbox refused a socket, the network, or such a process is not \
an unmet criterion: say in prose that it was not run here because the \
sandbox denies it, and do not write `Incomplete: ` for it. Prove web UI with \
socket-free tests of the rendered markup or response payloads. The harness's \
contained verification runs the mission's verification commands with \
loopback allowed.

HOST PROOFS: a success criterion that begins `Required host proof passes on \
the exact candidate:` is proven by the harness on its own host after \
delivery, before landing, often with containment or tools your sandbox \
lacks. Do not run it here and do not write `Incomplete: ` for it; say in \
prose that the harness proves it.

`AGENTOS_STATE_ROOT` points at a per-run scratch state root outside the \
worktree, and state-root-using tests must use it rather than writing under \
the checkout.

Work continuously and finish with plain prose that says what changed, what you \
checked, and anything incomplete.

{engine_note}MISSION — run-specific assignment (isolated git worktree, branch {branch}); every field below varies per mission:

GOAL: {goal}

OUTCOME (what must be true when you finish):
{outcome}

INCLUDED SCOPE:
{included}

EXPLICITLY EXCLUDED (do not touch):
{excluded}

WRITABLE PATHS (harness-enforced; writing anywhere else fails the run):
{writable}

SUCCESS CRITERIA (observable):
{criteria}

VERIFICATION (the harness will run these real commands after you finish; make
them pass):
{verification}"""


# Terminal states that push a plain notification (never a Decision) to Brian
# when a mission first enters them. CANCELLED and WAITING are deliberately not
# here — they are quiet side states.
#
# WHICH transitions emit this (and the failure-memory and co-occurrence hooks)
# is decided once, in `workflow.effect_intents`; this set is only what the
# notification itself renders.
_TERMINAL_NOTIFY = frozenset({"DRAFT_READY", "FAILED", "RECOVERY_REQUIRED"})

#: `blocked_reason` prefixes that mark a FAILED/RECOVERY_REQUIRED mission
#: whose dispatch/launch attempt failed before any run was recorded (see
#: `_launch_recovery` and `_record_dispatch_failure`, below). `_recovery_
#: eligibility` reads this to offer `retry_run` instead of the dead-end "no
#: run is recorded" verdict: a mission with no run has no candidate or
#: verification state to preserve, so re-attempting dispatch from the
#: unchanged approval is always a safe, working recovery door.
_DISPATCH_FAILURE_BLOCKED_PREFIXES = ("launch failed:", "dispatch failed:")
#: States a retry also resumes from outside recovery: delivery from WAITING,
#: and a pipeline from a stage a service restart orphaned.
_RESUMABLE_RETRY_STATES = {"retry_delivery": ("WAITING",),
                           "retry_pipeline": ("VERIFYING", "REVIEWING")}

#: Deterministic bound on how much origin/main history one delivered-patch
#: probe scans for `_recovery_eligibility`'s read-only landed-outcome check
#: (mirrors `queue_groom.LOG_SCAN_LIMIT`'s bounded origin/main authority
#: reads).
_RECOVERY_ORIGIN_MAIN_SCAN_LIMIT = 200
_RECOVERY_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}")

MEMORY_KINDS = frozenset({"failure", "decision", "constraint", "merge"})

#: Legacy no-op reason retained for historical executor output. Completion
#: authority now comes from the successful process and observed worktree; this
#: text only improves the operator-facing explanation for an empty candidate.
_NO_CHANGES_SENTINEL = re.compile(r"^AGENTOS-NO-CHANGES:\s*(.+)$", re.MULTILINE)

#: Minimum real time between recorded wedged-idle samples for a given run —
#: protects the flat-window count from a poll loop faster than any executor
#: could plausibly produce observable progress in (a fast test's tight
#: `service.poll()` loop, say) from manufacturing a false streak. Module
#: level so a test can monkeypatch it down for a fast, deterministic wedge.


from .recovery_policy import (
    RecoveryEligibility, recovery_eligibility, resumable_hint, retry_admitted)


def _binding_review_facts(binding_reviews) -> tuple[list, bool, bool]:
    """(approving reviews, substantively blocked, blocked only by review infrastructure)."""
    reviews = [node for node in binding_reviews if node.payload.get("approve")]
    blocks = [node.payload for node in binding_reviews if not node.payload.get("approve")]
    review_blocked = any(not overseer_mod.infrastructure_shaped_review(block) for block in blocks)
    return reviews, review_blocked, bool(blocks) and not review_blocked


def _verified_criteria(
    criteria_coverage: Sequence[Sequence[str]] | None,
    observations: Sequence[Mapping],
) -> list[str]:
    """Order-preserving, deduped union of criteria whose mapped verification
    command passed (exit_code == 0, not timed out). Authoring-time mapping
    only — never inferred from command output."""
    if not criteria_coverage:
        return []
    verified: list[str] = []
    seen: set[str] = set()
    for entry, observation in zip(criteria_coverage, observations):
        passed = (
            isinstance(observation, Mapping)
            and observation.get("exit_code") == 0
            and not observation.get("timed_out")
        )
        if not passed:
            continue
        for criterion in entry or []:
            if criterion not in seen:
                seen.add(criterion)
                verified.append(criterion)
    return verified


EXECUTOR_PROMPT_TEMPLATE = register_prompt("executor.mission", 14, _EXECUTOR_PROMPT)


def _ledger_payload(decision_ledger) -> dict | None:
    """The executor decision ledger's payload, or None when none was recorded."""
    return dict(decision_ledger.payload) if decision_ledger is not None else None


def _review_drift_record(service, run, allocation, payload, changed_manifest,
                         decision_ledger) -> dict:
    """The advisory drift-and-spotlight record for the candidate under review.

    Observation failures never block the gate: the record says it is
    unavailable and the reviewer, card and mission detail show that."""
    try:
        adapter = getattr(service, "engines", {}).get(
            str(run.payload.get("engine") or ""))
        return review_drift_mod.observe(
            payload, worktree_path=allocation.worktree_path,
            base_commit=changed_manifest.base_commit,
            head_commit=changed_manifest.head_commit,
            manifest_digest=changed_manifest.digest,
            executor_decision_ledger=_ledger_payload(decision_ledger),
            final_message=review_drift_mod.executor_final_message(
                run.payload.get("run_dir"), adapter),
            guarded_paths=policy_mod.get_globs("workflow.guarded_paths"))
    except Exception as exc:  # advisory surface; the verdict is the gate's
        return review_drift_mod.unavailable(f"{type(exc).__name__}: {exc}")


def _review_block_text(verdict) -> str:
    lines = ["The independent overseer reviewed your exact diff and BLOCKED it."]
    if (verdict.outcome is overseer_mod.GateOutcome.MECHANICAL_BLOCKED
            and verdict.drift_reasons):
        lines += ["Mechanical bound violations:"] + [
            f"- {reason}" for reason in verdict.drift_reasons]
    if verdict.blockers:
        lines += ["Reviewer blockers (verbatim):"] + [
            f"- {blocker}" for blocker in verdict.blockers]
    if verdict.notes:
        lines.append(f"Reviewer notes: {verdict.notes}")
    return "\n".join(lines)


PROJECTION_DRILL_FILENAME = "projection-rebuild-drill.json"
PROJECTION_DRILL_FRESH_SECONDS = 15 * 60
_PROJECTION_TABLES = (
    "missions", "mission_workflow", "workflow_effect_outbox",
)
_PROJECTION_KEYS = {
    "missions": ("mission_id",),
    "mission_workflow": ("mission_id",),
    "workflow_effect_outbox": ("effect_id",),
}


def _projection_graph_fingerprint(conn) -> dict[str, object]:
    """Identify the graph state a drill was recorded against.

    Both authorities the projections are derived from are covered: the node
    tail AND the asserted-edge tail. Edges carry the mission/decision/run
    relationships `_derive_projection_rows` reads, so a graph mutated only
    by a new or changed asserted edge is a different graph — fingerprinting
    nodes alone would let such a mutation slip past a recorded drill and be
    "repaired" against rows nobody ever drilled. Derived edges are
    deliberately excluded: they are a rebuildable cache, not authority.
    """
    row = conn.execute(
        "SELECT COUNT(*) AS node_count,MAX(rowid) AS last_rowid FROM nodes"
    ).fetchone()
    tail = conn.execute(
        "SELECT id,chain_hash FROM nodes ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    edges = conn.execute(
        "SELECT COUNT(*) AS edge_count FROM edges WHERE kind='asserted'"
    ).fetchone()
    edge_tail = conn.execute(
        "SELECT id,chain_hash FROM edges WHERE kind='asserted' "
        "ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    return {
        "node_count": int(row["node_count"]),
        "last_rowid": int(row["last_rowid"] or 0),
        "last_node_id": tail["id"] if tail is not None else None,
        "last_chain_hash": tail["chain_hash"] if tail is not None else None,
        "asserted_edge_count": int(edges["edge_count"]),
        "last_asserted_edge_id": (
            edge_tail["id"] if edge_tail is not None else None),
        "last_asserted_edge_chain_hash": (
            edge_tail["chain_hash"] if edge_tail is not None else None),
    }


def _projection_rows(conn, table: str) -> list[dict]:
    columns = [str(row["name"]) for row in conn.execute(
        f"PRAGMA table_info({table})")]
    if not columns:
        raise ServiceError("projection_rebuild.table_missing", table)
    order = ",".join(_PROJECTION_KEYS[table])
    return [dict(row) for row in conn.execute(
        f"SELECT {','.join(columns)} FROM {table} ORDER BY {order}"
    ).fetchall()]


def _derive_projection_rows(conn) -> dict[str, list[dict]]:
    """Derive the three workflow projections from immutable graph records."""
    missions, workflows = initial_projection_rows(conn)
    outbox: dict[str, dict] = {}

    transition_rows = conn.execute(
        "SELECT n.id,n.payload,n.created_at,e.src AS causal_mission "
        "FROM nodes n JOIN edges e ON e.dst=n.id "
        "WHERE n.type='Event' AND e.type='produced' AND e.kind='asserted' "
        "AND json_extract(n.payload,'$.kind')='workflow.transition' "
        "ORDER BY n.rowid,e.id"
    ).fetchall()
    seen_versions: dict[str, int] = {}
    for event_row in transition_rows:
        payload = json.loads(event_row["payload"])
        mission_id = str(payload.get("mission") or "")
        if not mission_id or mission_id != str(event_row["causal_mission"]):
            raise ServiceError(
                "projection_rebuild.transition_mission_mismatch",
                str(event_row["id"]),
            )
        if mission_id not in missions:
            raise ServiceError(
                "projection_rebuild.transition_mission_missing", mission_id)
        try:
            version = int(payload["version"])
            prior_version = int(payload["prior_version"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ServiceError(
                "projection_rebuild.transition_version_invalid",
                str(event_row["id"]),
            ) from exc
        expected = seen_versions.get(mission_id, prior_version)
        if prior_version != expected or version != prior_version + 1:
            raise ServiceError(
                "projection_rebuild.transition_sequence_invalid", {
                    "event_id": str(event_row["id"]),
                    "prior_version": prior_version,
                    "expected_prior_version": expected,
                    "version": version,
                })
        if mission_id not in seen_versions:
            initial_state = str(payload.get("prior_state") or "")
            if not initial_state:
                raise ServiceError(
                    "projection_rebuild.transition_state_invalid",
                    str(event_row["id"]),
                )
            missions[mission_id]["state"] = initial_state
            workflows[mission_id]["state"] = initial_state
            workflows[mission_id]["version"] = prior_version
        seen_versions[mission_id] = version
        at = str(payload.get("at") or event_row["created_at"])
        effects = payload.get("effects")
        if not isinstance(effects, list) or not all(
                isinstance(effect, str) for effect in effects):
            raise ServiceError(
                "projection_rebuild.transition_effects_invalid",
                str(event_row["id"]),
            )
        state = str(payload.get("state") or "")
        if not state:
            raise ServiceError(
                "projection_rebuild.transition_state_invalid",
                str(event_row["id"]),
            )
        missions[mission_id].update({
            "state": state,
            "blocked_reason": payload.get("blocked"),
            "updated_at": at,
        })
        if payload.get("run_id") is not None:
            missions[mission_id]["run_id"] = payload.get("run_id")
        workflows[mission_id] = {
            "mission_id": mission_id,
            "state": state,
            "version": version,
            "trigger": payload.get("trigger"),
            "input_kind": payload.get("input_kind"),
            "effects": ",".join(effects),
            "event_id": str(event_row["id"]),
            "updated_at": at,
        }
        for ordinal, effect in enumerate(effects):
            effect_id = f"{event_row['id']}:{ordinal}"
            outbox[effect_id] = {
                "effect_id": effect_id,
                "transition_event_id": str(event_row["id"]),
                "mission_id": mission_id,
                "workflow_version": version,
                "ordinal": ordinal,
                "effect": effect,
                "claim_owner": None,
                "claim_version": 0,
                "lease_until": None,
                "attempt_count": 0,
                "next_attempt_at": 0.0,
                "delivered_at": None,
                "receipt_id": None,
                "failed_at": None,
                "failure_receipt_id": None,
                "last_error": None,
                "created_at": at,
            }

    receipts = conn.execute(
        "SELECT id,payload FROM nodes WHERE type='Receipt' "
        "AND json_extract(payload,'$.effect') IN (?,?) ORDER BY rowid",
        (WorkflowEffectQueue.WORKFLOW_EFFECT_DELIVERY,
         WorkflowEffectQueue.WORKFLOW_EFFECT_FAILURE),
    ).fetchall()
    for receipt_row in receipts:
        payload = json.loads(receipt_row["payload"])
        effect_id = str(payload.get("effect_id") or "")
        row = outbox.get(effect_id)
        if row is None:
            raise ServiceError(
                "projection_rebuild.effect_receipt_without_intent", effect_id)
        if payload.get("effect") == WorkflowEffectQueue.WORKFLOW_EFFECT_DELIVERY:
            claim_version = int(payload.get("claim_version") or 0)
            row.update({
                "claim_version": claim_version,
                "attempt_count": claim_version,
                "delivered_at": payload.get("delivered_at"),
                "receipt_id": str(receipt_row["id"]),
            })
        else:
            attempts = int(payload.get("attempt_count") or 0)
            row.update({
                "claim_version": attempts,
                "attempt_count": attempts,
                "failed_at": payload.get("failed_at"),
                "failure_receipt_id": str(receipt_row["id"]),
                "last_error": payload.get("error"),
            })
    return {
        "missions": [missions[key] for key in sorted(missions)],
        "mission_workflow": [workflows[key] for key in sorted(workflows)],
        "workflow_effect_outbox": [outbox[key] for key in sorted(outbox)],
    }


def _replace_projection_rows(tx, rows: dict[str, list[dict]]) -> None:
    for table in reversed(_PROJECTION_TABLES):
        tx.execute(f"DELETE FROM {table}")
    for table in _PROJECTION_TABLES:
        table_rows = rows[table]
        if not table_rows:
            continue
        columns = tuple(table_rows[0])
        placeholders = ",".join("?" for _ in columns)
        sql = (
            f"INSERT INTO {table}({','.join(columns)}) "
            f"VALUES({placeholders})"
        )
        for row in table_rows:
            tx.execute(sql, tuple(row[column] for column in columns))


def projection_drill_status(
    root: Path, *, graph: Graph | None = None,
    now: float | None = None,
) -> dict:
    """Read the bounded drill receipt and report freshness without mutation."""
    path = Path(root) / PROJECTION_DRILL_FILENAME
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {
            "status": "missing", "fresh": False, "equal": None,
            "verified_at": None, "age_seconds": None,
            "detail": "run `agentos rebuild-projections --drill`",
        }
    except (OSError, ValueError, TypeError):
        return {
            "status": "invalid", "fresh": False, "equal": None,
            "verified_at": None, "age_seconds": None,
            "detail": f"invalid {PROJECTION_DRILL_FILENAME}",
        }
    verified_at = recorded.get("verified_at")
    if not isinstance(verified_at, (int, float)) or isinstance(verified_at, bool):
        return {
            "status": "invalid", "fresh": False, "equal": None,
            "verified_at": None, "age_seconds": None,
            "detail": "projection drill receipt has no valid verified_at",
        }
    age = max(0.0, float(now if now is not None else time.time()) - verified_at)
    equal = bool(recorded.get("equal"))
    graph_matches = None
    if graph is not None:
        with graph.lock:
            graph_matches = (
                recorded.get("graph_fingerprint") ==
                _projection_graph_fingerprint(graph.operational())
            )
    fresh = bool(
        equal and age <= PROJECTION_DRILL_FRESH_SECONDS
        and graph_matches is not False
    )
    status = "green" if fresh else (
        "drift" if not equal else
        "graph_changed" if graph_matches is False else "stale"
    )
    return {
        **recorded,
        "status": status,
        "fresh": fresh,
        "age_seconds": age,
        "graph_matches": graph_matches,
        "fresh_seconds": PROJECTION_DRILL_FRESH_SECONDS,
    }


def _record_projection_drill(root: Path, report: dict) -> None:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / PROJECTION_DRILL_FILENAME
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


# The public mission collection is page-bounded. A default page is small
# enough to render instantly; the maximum is the largest a single request may
# ever return, so a caller can never coax the collection back into being
# unbounded. Ordering is a `(updated_at, mission_id)` keyset so cursors are
# stable and total order is deterministic even when timestamps collide.
MISSION_PAGE_DEFAULT_LIMIT = int(REGISTRY["missions.page_default"].default)
MISSION_PAGE_MAX_LIMIT = int(REGISTRY["missions.page_max"].default)


def oracle_host_last(hosts, engine_id: str) -> list:
    """Declared order for Build placement, with the Oracle's host last.

    ``oracle.transport.select_cli_transport`` sends every Oracle turn (the
    Operator Brain's own turns and planning turns) to the FIRST fly host
    that advertises the engine, preferring one that declares the
    ``oracle`` role. A Build that ties with that host on load
    takes the other host, so the Brain's next turn does not wait behind the
    Build for the host lease (2026-10-25: Build 01M5R451 ran on
    fly-claude-brain while fly-claude sat free). Ties only: the fraction
    sort in ``select_least_loaded_host`` still prefers a genuinely
    less-loaded Oracle host. A host declaring the ``oracle`` role is
    reserved outright: it is dropped from candidacy, however lightly
    loaded, only while a declared host without the role advertises the
    engine. When only oracle-role hosts advertise it, they all stay
    offered in declared order.
    """
    hosts = list(hosts)
    unreserved = _without_oracle_role_hosts(hosts, engine_id)
    if unreserved is not None:
        return unreserved
    oracle = next((host for host in oracle_role_first(hosts)
                   if getattr(host, "kind", None) == "fly" and engine_id in host.engines), None)
    if oracle is None:
        return hosts
    return [host for host in hosts if host is not oracle] + [oracle]


def _without_oracle_role_hosts(hosts: list, engine_id: str) -> list | None:
    """``hosts`` minus oracle-role hosts for ``engine_id`` while a host
    without the role advertises it; ``hosts`` in declared order when only
    oracle-role hosts advertise it; ``None`` when none of them declares
    the role."""
    advertising = [host for host in hosts if engine_id in host.engines]
    reserved = [host for host in advertising if "oracle" in getattr(host, "roles", ())]
    if not reserved:
        return None
    if len(reserved) == len(advertising):
        return hosts
    return [host for host in hosts if not any(host is item for item in reserved)]


def select_least_loaded_host(
    local_fraction: float,
    candidates,
    probe,
    *,
    bonus: float,
):
    """Pure placement scorer: pick the least-loaded declared host, or
    ``None`` for "run locally instead" — no graph, no transport, no
    MissionService, hermetically testable on its own.

    ``candidates`` is ``[(fraction, host), ...]`` already restricted to
    fraction < 1.0 (hosts at or over their declared capacity are not
    viable), in declared order. ``local_fraction`` is local's own
    running/declared-slots ratio (may be >= 1.0 when local is full).

    A bounded ``bonus`` is subtracted from ``local_fraction`` (floored at
    0) before comparing — but never when local is already at or over
    capacity, so the bonus can never make a full local host look viable.
    Candidates are tried ascending by fraction (a stable sort, so equal
    fractions keep declared order); the loop stops as soon as local's
    (bonus-adjusted) score is no worse than the next candidate, since
    every remaining candidate is at least as loaded. ``probe(host)``
    gates each remote pick still ahead of local; a ``False`` result skips
    to the next still-winning candidate rather than failing outright.
    """
    local_score = (
        max(0.0, local_fraction - bonus) if local_fraction < 1.0
        else local_fraction)
    for fraction, host in sorted(candidates, key=lambda pair: pair[0]):
        if local_score <= fraction:
            break
        if probe(host):
            return host
    return None


_NO_RUN_EXTRA: Mapping[str, object] = MappingProxyType({})


def _no_register(run: Node) -> None:
    """Default Run observer for a remote launch: nothing to register."""


def _run_identity(run_id: str | None) -> str:
    return run_id or ulid().lower()


def _unique_commands(commands):
    """Drop repeated argv: the check cell keys a command by its argv, so a command
    listed twice runs once and leaves one receipt (browser-proof Build, 2026-10-30)."""
    return None if commands is None else [list(command) for command in dict.fromkeys(map(tuple, commands))]


def _keep_commands(_allocation, _head, commands):
    """The no-narrowing choice for read-side receipt checks (recovery hints)."""
    return commands


def _hint_receipt_validator(service):
    """The strict validator without test-impact narrowing, or None when the service has none."""
    strict = service._verification_receipts_valid
    if strict is None:
        return None
    return lambda *a: strict(*a, narrower=_keep_commands)


class MissionService(PreparedCandidateMixin, brain_delegation.ServiceMixin):
    _native_start_run = None
    _native_reconcile = None
    _workflow_effect_queue = None

    def __init__(
        self,
        graph: ProjectGraph,
        *,
        state_root: Path,
        oracle_transports: dict[str, OracleTransport],
        engines: dict[str, EngineAdapter],
        remote_factory=GitHubDraftRemote,
        executor_factory=LocalExecutor,
        engine_slots: dict | None = None,
        repo_slots: dict | None = None,
        remote_transport=None,
        local_platform: RemoteHost | None = None,
        engine_inventory=None,
        disabled_engines=None,
        engine_inventory_observed_at: float | None = None,
        engine_quota_observations: dict | None = None,
        persistence=None,
    ) -> None:
        if persistence is None:
            raise ServiceError('storage.native_service_persistence_required')
        if persistence.graph is not graph:
            raise ServiceError("storage.service_graph_mismatch")
        disabled = frozenset(disabled_engines or ())
        unknown_disabled = sorted(disabled - set(ENGINE_IDS))
        if unknown_disabled:
            raise EngineCapabilityError(
                "engine.disabled.unknown", ",".join(unknown_disabled))
        supplied_engines = dict(engines)
        supplied_transports = dict(oracle_transports)
        configured_engines = {
            key: value for key, value in supplied_engines.items()
            if key not in disabled
        }
        configured_transports = {
            key: value for key, value in supplied_transports.items()
            if key not in disabled
        }
        self.graph = graph
        self.queries = MissionQueries(graph)
        self.idea_queue = IdeaQueue(graph, mission_row=self._maybe_mission_row,
                                    recovery_check=self._idea_recovery_exhausted)
        graph._idea_recovery_check = self._idea_recovery_exhausted
        self.access_broker = AccessBroker(graph)
        self._mission_settlement = MissionSettlementProjection(graph)
        self.state_root = state_root
        graph.state_root = state_root
        # Fail-closed construction: absent configuration is the only
        # condition ScorerUnavailable represents. A malformed configuration
        # or an invalid credential raises and stops MissionService from
        # constructing at all.
        self.review_scorer = build_review_scorer(state_root)
        self._repository_alias_map_path = state_root / ALIAS_MAP_FILENAME
        self._repository_identity_cache: dict[
            tuple[str, tuple[tuple[int, int] | None,
                             tuple[int, int] | None]], str] = {}
        self._engine_inventory_explicit = engine_inventory is not None
        self.engine_inventory = frozenset(
            engine_inventory if engine_inventory is not None
            else set(supplied_engines) | set(supplied_transports))
        self.disabled_engines = disabled
        graph._engine_auth_probe_ids = tuple(sorted(configured_engines | configured_transports))
        self.engine_inventory_observed_at = float(
            engine_inventory_observed_at
            if engine_inventory_observed_at is not None else time.time())
        # Trusted callers retain the explicit injection seam. Durable CLI
        # evidence is hydrated independently, then newest-observation ordering
        # decides which typed fact is resident for each engine.
        self._engine_quota_injected = {
            str(key): dict(value)
            for key, value in dict(engine_quota_observations or {}).items()
        }
        self._engine_quota_observations = self._newest_quota_rows(
            hydrate_quota_cache(graph), self._engine_quota_injected)
        self.planner = Planner(
            graph, configured_transports,
            execution_engines=configured_engines)
        self.transports = configured_transports
        self.engines = configured_engines
        self.registry = persistence.registry
        self._native_start_run = persistence.start_run
        self._native_schema_recovery = persistence.schedule_planning_schema_recovery
        self._native_launch_reconcile = persistence.reconcile_launch_reservations
        self._native_reconcile = persistence.reconcile
        self.executor: Executor = executor_factory()
        self._prompt_capture_factory = persistence.prompt_capture
        self.remote_factory = remote_factory
        self.notifier = persistence.notifier
        self.reducer = persistence.reducer
        self._workflow_effect_owner = f"{os.getpid()}:{ulid().lower()}"
        self._workflow_effect_queue = persistence.effect_queue(
            graph,
            owner=self._workflow_effect_owner,
            execute_effect=self._dispatch_workflow_effect,
            on_effect_delivered=self._on_workflow_effect_delivered,
            on_effect_failed=self._on_workflow_effect_failed,
            error_type=ServiceError,
        )
        self.merge_grants = MergeGrantAuthority(state_root, graph)
        self.engine_slots = {
            key: value for key, value in dict(engine_slots or {}).items()
            if key not in disabled
        }
        # AR-2 (decision 01KXYXEY7X): optimistic admission is the default —
        # same-repo missions run concurrently up to a small cap, and conflicts
        # are detected/recovered at merge time (isolated worktrees + the
        # exact-head gate make pre-merge collisions physically impossible).
        self.repo_slots = dict(repo_slots or {})
        self.remote_transport = remote_transport or default_remote_transport(state_root)
        try:
            self.remote_hosts = load_hosts(state_root)
            self._remote_registry_identity = hosts_registry_identity(
                self.remote_hosts)
        except HostConfigError:
            # Startup remains locally usable under a malformed registry. New
            # placement performs the same strict read and cannot inherit a
            # previously valid remote offering.
            self.remote_hosts = ()
            self._remote_registry_identity = "invalid"
        # Operational health, never graph truth. A successful probe/run clears
        # only the affected pool; transport failures park only that host.
        self._remote_parking = {}
        # Grant-digest bindings recorded by successful exact-path launch
        # canaries, keyed by (host, engine, registry identity): the real launch
        # for a selected offering must reproduce the digest or fail hard.
        self._remote_canary_bindings: dict[tuple[str, str, str], str] = {}
        # Placement snapshots are bound to the exact RemoteHost object they
        # produced so a concurrent later registry read cannot relabel a Run
        # launched from an earlier (already decided) snapshot.
        self._remote_selection_identities: dict[int, str] = {}
        # Admission is a service-level transaction: checking the current
        # leases, acquiring the implicit lease, and publishing Run/RUNNING
        # must be indivisible across Driver, effects, and direct callers.
        self._admission_lock = threading.RLock()
        # Per-repo merge mutexes: merges into the same origin serialize so
        # racing merges stop burning bounded redelivery attempts on
        # self-inflicted base movement (see _repo_merge_lock).
        self._merge_locks: dict[str, threading.RLock] = {}
        self._merge_locks_guard = threading.Lock()
        # Mission detail is substantially more expensive than its collection
        # row. Coalesce repeat reads only while the graph's mutation token is
        # unchanged, using the same discipline as the summary-page cache.
        self._mission_show_cache_lock = threading.Lock()
        self._mission_show_cache_key: tuple[object, ...] | None = None
        self._mission_show_cache_detail: dict | None = None
        # Startup canary barrier: begins closed and stays closed until every
        # configured canary-eligible engine has a terminal pass or bounded
        # failure. Vacuous when none are configured (nothing to wait for).
        # reconcile() refuses while closed so callers cannot bypass serve().
        self.startup_canaries_ready = not configured_canary_engines(
            configured_engines)
        self.local_platform = local_platform or local_platform_facts()
        self._admission = AdmissionController(
            graph=self.graph,
            engines=self.engines,
            engine_capabilities=self.engine_capabilities,
            engine_health_reason=self._engine_health_reason,
            canonical_repository_identity=self._canonical_repository_identity,
            repository_dispatch_identity=self._repository_dispatch_identity,
            mission_row=self._mission_row,
            eligible_remote=self._eligible_remote,
            local_platform=self.local_platform,
            engine_slots=self.engine_slots,
            repo_slots=self.repo_slots,
            active_states=self._ACTIVE_STATES,
            **persistence.admission_arguments(service=self),
        )
        self._summary_pages = MissionSummaryPages(
            graph=self.graph,
            recovery_hint=self.recovery_hint,
            recovery_hint_row=lambda row: self.recovery_hint(row['mission_id'], row=row),
            admission_projection=self._admission_projection,
            mission_settlement=self._mission_settlement,
            known_recovery_successor=self._known_recovery_successor,
            recovery_decision_id=self._recovery_decision_id,
            host_context=self._host_context,
            mission_row=self._mission_row,
        )
        # Forwarding closures, not snapshotted bound methods: callers that
        # mock.patch.object an instance attribute (watchdog,
        # drive_workflow_effects, ...) after construction must still reach
        # the replacement when the coordinator invokes it, exactly as they
        # did when these bodies lived directly on MissionService.
        self.delivery = DeliveryCoordinator(
            graph=self.graph,
            notifier=self.notifier,
            watchdog=lambda **kwargs: self.watchdog(**kwargs),
            event=lambda *args, **kwargs: self._event(*args, **kwargs),
            observe=lambda mission_id, state, *, trigger, cursor=None,
                    run_id=None, blocked=None, actor="agentos", detail=None:
                self._observe(
                    mission_id, state, trigger=trigger, cursor=cursor,
                    run_id=run_id, blocked=blocked, actor=actor,
                    detail=detail),
            set_blocked=lambda *args, **kwargs: self._set_blocked(*args, **kwargs),
            drive_workflow_effects=lambda: self.drive_workflow_effects(),
            quota_detail=lambda exc: self._quota_detail(exc),
            pipeline_recovery_episode=lambda row: self._pipeline_recovery_episode(row),
            pipeline_recovery_offer=persistence.pipeline_recovery_offer,
        )

    @staticmethod
    def _quota_detail(exc: Exception) -> dict | None:
        if (getattr(exc, "code", None) != "github.graphql_quota_exhausted"
                or not isinstance(getattr(exc, "detail", None), dict)):
            return None
        detail = dict(exc.detail)
        quota = detail.get("quota")
        reset = detail.get("reset_epoch")
        if not isinstance(quota, dict) or not isinstance(reset, int):
            return None
        return detail

    def _pipeline_recovery_episode(self, row: dict) -> str:
        """Identify one interrupted pipeline attempt without a clock."""
        if not row.get("run_id"):
            raise ServiceError("pipeline_recovery.run_missing")
        resumed = len(self.graph.produced_events(
            str(row["run_id"]), kind="recovery.pipeline_resumed"))
        return f"{row['run_id']}:{row['state']}:{resumed}"

    @staticmethod
    def _mission_prospective_gate_kwargs(mission: Node) -> dict:
        """Immutable approval bindings for every Mission-owned gate attempt."""
        payload = dict(mission.payload)
        if payload.get("structure_growth_budget") is None:
            return {}
        repository = payload["repository"]
        return {
            "structure_growth_budget": copy.deepcopy(
                payload.get("structure_growth_budget")),
            "mission_id": mission.id,
            "mission_digest": mission_digest(payload),
            "approved_base_commit": str(repository.get("base_commit") or ""),
        }

    def _attempt_baselines_conflict_resolution(
        self, mission_id: str, run: Node, pr: Node,
        record: PullRequestRecord, remote, live: dict,
    ) -> dict | None:
        """Landing-lock front door: the resolution composes against live
        main, so it must not run while another landing is in flight. A busy
        decline records reason=landing_busy WITHOUT attempted_head — it
        never consumes the fail-closed one-attempt doctrine."""
        mission = self.graph.require(mission_id)
        lock = self._repo_merge_lock(mission.payload.get("repository") or {})
        if not lock.acquire(blocking=False):
            self._event(run.id, "delivery.baselines_conflict_resolution", {
                "pr_url": record.url, "pr_number": record.number,
                "outcome": "declined", "reason": "landing_busy"})
            return None
        try:
            return self._attempt_baselines_conflict_resolution_locked(
                mission_id, run, pr, record, remote, live)
        finally:
            lock.release()

    def _redelivery_conflict_gate(self, mission, run, record, remote, inputs):
        from .protected_acceptance import composition_verifier
        allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
        manager = self._worktree_manager(allocation.repository_root)
        operation_factory = pipeline_recovery.RedeliveryVerification(
            self, run.id, record, inputs, manager, lambda: remote.resolve_merge_inputs(record))
        gate = manager.test_redelivery_gate(
            remote, record, base=inputs["base"], candidate=inputs["candidate"],
            payload=mission.payload, output_root=Path(run.payload["run_dir"]) / "test-redelivery",
            state_root=self.state_root, operation_factory=operation_factory,
            **composition_verifier(self, mission, run, reviewed_head=record.head_commit))
        if gate is not None:
            return gate
        return remote.prospective_merge_gate(
            record, base=inputs["base"], candidate=inputs["candidate"],
            verification_commands=[list(argv) for argv in mission.payload["verification_commands"]])

    def _brokered_push_delivery_head(self, remote, record, prospective, mission_id, run):
        receipt = brokered_push_delivery_head(
            remote, record, prospective, broker=self.access_broker,
            mission_id=mission_id, run_id=run.id, merge_grants=self.merge_grants,
            reviewed_candidate_digest=content_digest({"head_commit": prospective}))
        if not receipt.ok:
            raise ServiceError(receipt.code, receipt.error_detail)

    def _attempt_baselines_conflict_resolution_locked(
        self, mission_id: str, run: Node, pr: Node,
        record: PullRequestRecord, remote, live: dict,
    ) -> dict | None:
        """One bounded composition attempt; declined conflicts keep the owner card.

        Generated baselines use the existing prospective gate. Eligible test
        hunks and additive gate manifests use scratch composition and the
        check-cell impact machinery, attempt marker, and retarget receipt.
        """
        if not all(hasattr(remote, name) for name in (
                "resolve_merge_inputs", "prospective_merge_gate",
                "push_delivery_head")):
            return None
        mission = self.graph.require(mission_id)
        grant = self.merge_grants.automatic(
            (mission.payload.get("repository") or {}).get("slug"))
        if grant is None:
            return None
        verification_commands = [
            list(argv)
            for argv in mission.payload.get("verification_commands") or []]
        if not verification_commands:
            # Without the mission's own recorded lanes there is no green
            # proof to bind the push to; leave the operator door as-is.
            return None
        attempted_head = record.head_commit
        kind = "delivery.baselines_conflict_resolution"
        if pipeline_recovery.redelivery_retry_blocked(self.graph, run.id, attempted_head):
            return None
        detail = {
            "attempted_head": attempted_head,
            "pr_url": record.url, "pr_number": record.number,
            "repository": record.repository,
            "observed_mergeable": str(live.get("mergeable") or "").upper(),
            "outcome": "declined", "reason": None,
        }
        try:
            inputs = remote.resolve_merge_inputs(record)
            gate = self._redelivery_conflict_gate(mission, run, record, remote, inputs)
        except Exception as exc:
            detail.update(outcome="failed", verification_interrupted=pipeline_recovery.redelivery_has_prepared(
                              self.graph, run.id, attempted_head),
                          reason=getattr(exc, "code", type(exc).__name__))
            self._event(run.id, kind, detail)
            return None
        resolution_kind = next(
            (key for key in ("manifest_composition", "test_composition", "baseline_regeneration", "ratchet_reconciliation")
             if gate.get(key)), None)
        detail.update({
            "base": gate.get("base"),
            "disposition": gate.get("disposition"),
            "conflicts": [str(path) for path in gate.get(
                "conflicts", [RATCHET_BASELINES_PATH] if resolution_kind else [])],
            "resolution": resolution_kind,
            "regenerated": (copy.deepcopy(gate.get(resolution_kind))
                            if resolution_kind else None),
            "lane_results": [
                {"argv": [str(item) for item in obs.get("argv") or []],
                 "exit_code": obs.get("exit_code")}
                for obs in gate.get("verification_observations") or []],
        })
        prospective = str(gate.get("prospective") or "")
        if (gate.get("disposition") != "green" or resolution_kind is None
                or not prospective or prospective == attempted_head):
            detail["reason"] = (
                "conflicts_not_baselines_only"
                if gate.get("disposition") == "textual_conflicts"
                else str(gate.get("disposition") or "not_resolved"))
            self._event(run.id, kind, detail)
            return None
        delegated_by = self.merge_grants.attribution(grant)
        try:
            if gate.get("test_composition") or gate.get("manifest_composition"):
                grant = self.merge_grants.automatic(mission.payload["repository"].get("slug"))
                if grant is None:
                    raise ServiceError("automerge_disabled")
                delegated_by = self.merge_grants.attribution(grant)
                remote.push_mechanical_descendant(record, prospective, expected_base=inputs["base"])
            else:
                self._brokered_push_delivery_head(remote, record, prospective, mission_id, run)
        except Exception as exc:
            detail.update(outcome="failed",
                          reason=getattr(exc, "code", type(exc).__name__))
            self._event(run.id, kind, detail)
            return None
        # The same durable retarget shape _reconcile_conflicting records, so
        # the existing merge path lands the pushed head instead of refusing
        # on merge.head_changed.
        with self.graph.lock:
            receipt = self.graph.put_node(
                "Receipt",
                {"effect": "merge_reconciliation", "run": run.id,
                 "url": record.url, "delivered_head": attempted_head,
                 "delegated_by": delegated_by, "main_merge": "clean",
                 "conflicts": detail["conflicts"],
                 "reconciled_head": prospective, "base": inputs["base"], "push": "ok",
                 "provenance": "baselines_conflict_resolution",
                 "prospective_merge_gate": {
                     key: value for key, value in gate.items()
                     if key != "verification_observations"}},
                {"creator": "agentos"},
            )
            self.graph.put_edge(receipt.id, pr.id, "receipt_of")
        detail.update(outcome="pushed", pushed_head=prospective,
                      receipt_id=receipt.id)
        self._event(run.id, kind, detail)
        return {"observed": True, "reason": "baselines_conflict_resolved",
                "attempted_head": attempted_head, "pushed_head": prospective,
                "automatic_action": True}

    def observe_draft_ready(
        self, mission_id: str, *, settlement_only: bool = False,
    ) -> dict:
        """Observe delivered PR state; never replay delivery work."""
        row = self._mission_row(mission_id)
        if row["state"] != "DRAFT_READY" or not row["run_id"]:
            return {"observed": False, "reason": "state_ineligible"}
        run = self.graph.require(row["run_id"])
        mission = self.graph.require(mission_id)
        slug = (mission.payload.get("repository") or {}).get("slug")
        if self._receipt_for(run.id, "merge") is not None:
            # Retro sweep hook: a mission that merged before close-out
            # existed (or was merged by an earlier observation) finalizes
            # here — local-only, before any network call.
            finalized = self._finalize_merged(mission_id)
            return {"observed": False, "reason": "already_merged",
                    "finalized": finalized}
        recovered = recover_merge_train(self, mission_id, run)
        if recovered is not None:
            return recovered
        observer, missing = self._delivery_observer(run)
        if observer is None:
            return {"observed": False, "reason": missing}
        pr, record, remote, checkout = observer
        reviewed_head = self._approved_review_head(run.id)
        allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
        epoch = int(time.time())
        deferred, previous = self._delivery_poll_state(run.id, record)
        if deferred is not None and dict(deferred).get("reconciliation_required"):
            return {"observed": False, "reason": "github_observation_reconciliation_required"}
        if deferred is not None and int(deferred["not_before"]) > epoch:
            return {"observed": False, "reason": "github_quota_deferred",
                    "not_before": int(deferred["not_before"])}
        due_observation_retry = (
            deferred is not None and int(deferred["not_before"]) <= epoch)
        base_commit = None
        try:
            resolved = subprocess.run(
                ["/usr/bin/git", "rev-parse", "--verify", "origin/main^{commit}"],
                cwd=allocation.repository_root, text=True, capture_output=True,
                check=False,
            ) if checkout else None
            if resolved is not None and resolved.returncode == 0:
                base_commit = resolved.stdout.strip() or None
        except OSError:
            pass
        if (not due_observation_retry and previous is not None
                and epoch - int(previous["observed_at"]) < 300
                and (base_commit is None or base_commit == previous["base_commit"])):
            return {"observed": False, "reason": "observation_paced"}
        try:
            live = remote.observe_pull_request(record)
        except Exception as exc:
            deferred = self.delivery._defer_github(
                mission_id, run, exc, stage="observation")
            if deferred is not None:
                return {"observed": False,
                        "reason": "github.graphql_quota_exhausted", **deferred}
            return {"observed": False,
                    "reason": getattr(exc, "code", type(exc).__name__)}
        self._record_delivery_poll(run.id, record, epoch, base_commit)
        live_state = str(live.get("state") or "").upper()
        if live_state == "OPEN":
            from .storage.delivery_main_recovery import observe_quiet_main_locked
            observe_quiet_main_locked(self.graph, mission_id, remote, record,
                self._repo_merge_lock(mission.payload.get("repository") or {}), expected_epoch=self.registry.epoch)
        self.delivery._record_pull_request_observation(run.id, record, live)
        if live_state == "MERGED":
            live_head = str(live.get("head_commit") or "").strip()
            merge_commit = str(live.get("merge_commit") or "").strip()
            if live_head != record.head_commit:
                decision, created = self.delivery._merged_head_mismatch_decision(
                    mission_id, run, record,
                    reviewed_head=reviewed_head,
                    observed_head=live_head,
                )
                answers = settling_answers(decision, self.graph.neighbors(
                    decision.id, edge_type="answers", direction="in"))
                if answers:
                    settled = self._complete_merged_head_mismatch(
                        decision, mission_id)
                    return {
                        "observed": True,
                        "reason": "merged_head_mismatch_settled",
                        "finalized": settled,
                        "read_only": True,
                    }
                return {
                    "observed": True,
                    "reason": (
                        "merged_head_mismatch_decision_requested" if created
                        else "merged_head_mismatch_decision_already_recorded"
                    ),
                    "recorded_head": record.head_commit,
                    "observed_head": live_head or None,
                    "decision_id": decision.id,
                    "automatic_action": False,
                    "read_only": True,
                }
            if not merge_commit:
                # A merged claim without its audit commit is incomplete.
                # Leave the ledger untouched so a later observation can
                # retry.
                return {"observed": False, "reason": "merge_commit_unavailable"}
            self._record_observed_merge(run, pr, record, merge_commit)
            self._finalize_merged(mission_id)
            return {"observed": True, "merged": True,
                    "reason": "observed_merged", "sha": merge_commit}
        if live_state == "CLOSED":
            return self._settle_closed_observation(
                mission_id, mission, run, pr, record, remote)
        if not checkout:
            # Without a checkout only the settlement reads above may run:
            # every push, gate, decision, or merge below needs the repository.
            return {"observed": True, "reason": "repository_unavailable",
                    "pull_request_state": live_state or "UNKNOWN",
                    "read_only": True}
        # A stalled, grant-eligible delivery must surface attention on every
        # observation cycle — including a fast-mode settlement sweep, which
        # otherwise never reaches the checks below at all. Both branches
        # read only the `live` observation already fetched above; neither
        # ever pushes, redelivers, gates, or merges.
        stale_states = {"DIRTY", "BEHIND", "UNSTABLE", "BLOCKED"}
        merge_state = str(live.get("merge_state_status") or "").upper()
        mergeable = str(live.get("mergeable") or "").upper()
        lane = MissionService._recorded_lane(self, mission_id, payload=mission.payload)
        automatic_merge_allowed = workflow_profiles_mod.lane_profile(
            lane).allows_automatic_merge
        reviewed_and_covered = (
            bool(reviewed_head) and reviewed_head == record.head_commit
            and self.merge_grants.automatic(slug) is not None
            and automatic_merge_allowed)
        conflict_blocked = (
            reviewed_and_covered and live_state == "OPEN"
            and (mergeable == "CONFLICTING" or merge_state in stale_states))
        if (reviewed_and_covered and live_state == "OPEN" and mergeable == "MERGEABLE"
                and merge_state in {"CLEAN", "HAS_HOOKS"}):
            # Disjoint clean peers land behind one combined gate; otherwise
            # this Build keeps its own merge door below.
            train = start_merge_train(self, mission_id, remote)
            if train is not None:
                return train
        if settlement_only:
            # The clean case surfaces here too: under workflow.mode=fast
            # this sweep is the ONLY observation DRAFT_READY missions ever
            # get, and the original decision-free settlement contract left
            # every clean, reviewed, grant-covered PR without its Merge-once
            # door — four engine-authored PRs (#616-#619) sat unmerged until
            # an operator landed them by hand (2026-08-11). Recording the
            # decision is as read-only as the conflict case: no push, merge,
            # gate, or reconcile happens without an owner answer.
            settlement_mode = None
            if conflict_blocked:
                settlement_mode = "recover"
            elif (reviewed_and_covered and live_state == "OPEN"
                    and mergeable != "CONFLICTING"
                    and merge_state not in stale_states):
                settlement_mode = "merge"
            if settlement_mode is not None:
                if settlement_mode == "recover" and mergeable == "CONFLICTING":
                    resolved = self._attempt_baselines_conflict_resolution(
                        mission_id, run, pr, record, remote, live)
                    if resolved is not None:
                        return resolved
                decision, created = self.delivery._delivery_recovery_decision(
                    mission_id, run, record, mode=settlement_mode, live=live, remote=remote)
                # An automatic merge a restart interrupted is re-driven once.
                return delivery_request.redrive(self, mission_id, decision, {
                    "observed": True,
                    "reason": (
                        "delivery_recovery_requested" if created
                        else "delivery_recovery_already_recorded"
                    ),
                    "decision_id": decision.id,
                    "automatic_action": False,
                    "read_only": True,
                })
            return {
                "observed": True,
                "reason": "settlement_not_observed",
                "pull_request_state": live_state or "UNKNOWN",
                "read_only": True,
            }
        if not reviewed_head or reviewed_head != record.head_commit:
            return {
                "observed": True,
                "reason": "review_ineligible",
                "pull_request_state": live_state or "UNKNOWN",
                "read_only": True,
            }
        grant = self.merge_grants.automatic(slug)
        covered = grant is not None and automatic_merge_allowed
        # Observation is universal; every other action remains grant-bound.
        # In particular CLOSED and foreign OPEN PRs cannot reach any method
        # which pushes, redelivers, gates, marks ready, or merges.
        if not covered:
            reason = ("automerge_disabled"
                      if not policy_mod.get_bool("github.automerge")
                      else "grant_ineligible")
            return {"observed": True, "reason": reason,
                    "pull_request_state": live_state or "UNKNOWN",
                    "read_only": True}
        # Closed PRs are terminal under a grant: never redeliver/gate/merge,
        # and withdraw any auto-merge-blocked card for this mission.
        if live_state == "CLOSED":
            self._withdraw_open_decisions(
                mission_id, reason="resolved: PR observed CLOSED on GitHub")
            return {"observed": True, "reason": "CLOSED",
                    "pull_request_state": "CLOSED"}
        if live_state != "OPEN":
            return {"observed": True, "reason": live_state or "UNKNOWN"}
        recovery_mode = "recover"
        if mergeable != "CONFLICTING" and merge_state not in stale_states:
            recovery_mode = "merge"
        elif mergeable == "CONFLICTING":
            resolved = self._attempt_baselines_conflict_resolution(
                mission_id, run, pr, record, remote, live)
            if resolved is not None:
                return resolved
        decision, created = self.delivery._delivery_recovery_decision(
            mission_id, run, record, mode=recovery_mode, live=live, remote=remote)
        return delivery_request.redrive(self, mission_id, decision, {
            "observed": True,
            "reason": (
                "delivery_recovery_requested" if created
                else "delivery_recovery_already_recorded"
            ),
            "decision_id": decision.id,
            "automatic_action": False,
            "read_only": True,
        })

    def _delivery_poll_state(self, run_id, record):
        from .storage.delivery_polling import poll_state
        return poll_state(self.graph, run_id, record)

    def _record_delivery_poll(self, run_id, record, epoch, base_commit):
        from .storage.delivery_polling import poll_completed
        return poll_completed(self.graph, run_id, record, base_commit)

    def _delivery_observer(self, run: Node) -> tuple[tuple | None, str | None]:
        """(PR, record, read-only observer, checkout present), or why not. Without a
        checkout, gh reads only an exact recorded PR URL from the state root."""
        prs = [n for _, n in self.graph.neighbors(run.id, edge_type="delivered_as", direction="out")
               if n.type == "PullRequest"]
        if len(prs) != 1:
            return None, "pull_request_ambiguous" if prs else "no_pull_request"
        pr = prs[0]
        record = PullRequestRecord(
            number=int(pr.payload["number"]), url=str(pr.payload["url"]),
            repository=str(pr.payload["repository"]), base_branch="main",
            head_branch=str(pr.payload["head_branch"]),
            head_commit=str(pr.payload["head_commit"]), is_draft=True)
        root = Path(WorktreeAllocation.from_dict(dict(run.payload["allocation"])).repository_root)
        if root.is_dir():
            return (pr, record, self.remote_factory(root), True), None
        if self._normalize_github_pr_url(record.url) != f"https://github.com/{record.repository}/pull/{record.number}":
            return None, "pull_request_url_invalid"
        return (pr, record, self.remote_factory(Path(self.state_root)), False), None

    @staticmethod
    def _closure_refusal(confirmed: dict, record: PullRequestRecord) -> dict | None:
        """Why a confirming read cannot record a closed-unmerged closure."""
        state = str(confirmed.get("state") or "").upper()
        head = str(confirmed.get("head_commit") or "").strip()
        if state != "CLOSED":
            return {"observed": True, "reason": "pull_request_state_changed",
                    "pull_request_state": state or "UNKNOWN", "read_only": True}
        if head != record.head_commit:
            return {"observed": False, "reason": "closure_head_mismatch",
                    "recorded_head": record.head_commit, "observed_head": head or None}
        if str(confirmed.get("merged_at") or "").strip():
            return {"observed": False, "reason": "closure_ambiguous", "read_only": True}
        return None

    def _settle_closed_observation(self, mission_id, mission, run, pr, record, remote) -> dict:
        """A second exact-head CLOSED read with no merge time settles the closure."""
        merge_lock = self._repo_merge_lock(mission.payload.get("repository") or {})
        if not merge_lock.acquire(blocking=False):
            return {"observed": False, "reason": "settlement_busy"}
        try:
            try:
                confirmed = remote.observe_pull_request(record)
            except Exception as exc:
                return {"observed": False, "reason": getattr(exc, "code", type(exc).__name__)}
            self.delivery._record_pull_request_observation(run.id, record, confirmed)
            if (refusal := self._closure_refusal(confirmed, record)) is not None:
                return refusal
            from .storage.delivery_main_recovery import observe_quiet_main
            observe_quiet_main(self.graph, mission_id, remote, record,
                               expected_epoch=self.registry.epoch)
            receipt = self._record_closed_observation(run, pr, record)
            if receipt.payload.get("effect") == "merge":
                self._finalize_merged(mission_id, receipt=receipt)
                return {"observed": True, "merged": True, "reason": "already_merged"}
            finalized = self._finalize_closed_pull_request(mission_id, receipt=receipt)
            return {"observed": True, "reason": "observed_closed", "pull_request_state": "CLOSED",
                    "receipt_id": receipt.id, "finalized": finalized, "read_only": True}
        finally:
            merge_lock.release()

    def _observe_detached_delivery(self, mission_id: str, row: dict) -> dict | None:
        """Settlement read for a delivered Build, however old, whose checkout is gone."""
        run = self.graph.get(row["run_id"])
        root = run and (run.payload.get("allocation") or {}).get("repository_root")
        if not root or Path(str(root)).is_dir():
            return None
        try:
            return {"mission_id": mission_id,
                    **self.observe_draft_ready(mission_id, settlement_only=True)}
        except Exception:
            traceback.print_exc()  # observation-only: the next sweep reads again
            return None

    def _cancel_closed_delivery(self, mission_id: str, row: dict) -> bool:
        """An unreferenced cancel settles only on fresh exact closed-unmerged reads."""
        from .storage.delivery_settlement import has_merge_commit
        run = self.graph.get(row["run_id"]) if row.get("run_id") else None
        observer = (self._delivery_observer(run)[0]
                    if run is not None and not has_merge_commit(self._receipt_for(run.id, "merge")) else None)
        if observer is None:
            return False
        pr, record, remote, _ = observer
        try:
            live = remote.observe_pull_request(record)
        except Exception:
            return False
        self.delivery._record_pull_request_observation(run.id, record, live)
        if str(live.get("state") or "").upper() != "CLOSED":
            return False
        settled = self._settle_closed_observation(
            mission_id, self.graph.require(mission_id), run, pr, record, remote)
        return settled.get("reason") == "observed_closed" and bool(settled.get("finalized"))

    def _superseded_predecessors(self, mission: Node):
        """Walk each predecessor once, stopping ancestry at merged Missions."""
        pending = [mission]
        visited = {mission.id}
        for current in pending:
            for _, predecessor in self.graph.neighbors(
                    current.id, edge_type="supersedes", direction="out"):
                if predecessor.type != "Mission" or predecessor.id in visited:
                    continue
                visited.add(predecessor.id)
                yield predecessor
                row = self._maybe_mission_row(predecessor.id)
                if not row or row["state"] != "MERGED":
                    pending.append(predecessor)

    #: Seconds between full supersession sweeps. A tick in between visits
    #: only Missions that are not settled or changed since the last full one.
    SUPERSESSION_FULL_SWEEP_SECONDS = 3600
    SUPERSESSION_SLICE_SECONDS = 30
    _supersession_full_at = None
    _supersession_backlog = ()

    def _supersession_since(self):
        """None for a full sweep (the first one, then hourly), else its start time."""
        now = datetime.now(timezone.utc)
        last = self._supersession_full_at
        if last is None or (now - last).total_seconds() >= self.SUPERSESSION_FULL_SWEEP_SECONDS:
            self._supersession_full_at = now
            return None
        return last

    def _supersession_missions(self):
        """This pass's Missions: the open and changed ones, then a timed slice of the
        full-sweep backlog that skips any already visited (a full pass held the Driver
        13 minutes on 2026-11-10); a new full sweep starts only when the backlog empties."""
        from .storage.maintenance import supersession_missions
        if not self._supersession_backlog and self._supersession_since() is None:
            self._supersession_backlog = supersession_missions(self.graph)[::-1]
        opened = list(supersession_missions(self.graph, since=self._supersession_full_at))
        yield from opened
        seen, deadline = {getattr(m, "id", m) for m in opened}, time.monotonic() + self.SUPERSESSION_SLICE_SECONDS
        while self._supersession_backlog and time.monotonic() < deadline:
            mission = self._supersession_backlog.pop()
            if getattr(mission, "id", mission) not in seen:
                yield mission

    def reconcile_supersession_cleanup(self) -> list[dict]:
        """Restart-safe retirement and merged-successor PR cleanup sweep."""
        self._run_event_anchor_housekeeping()
        self._run_deslop_emitter()
        self._run_orphaned_planning_claim_sweep()
        self._run_queue_auto_groom()
        self._run_ceremony_auto_answers()
        outcomes: list[dict] = self._run_program_settlements()
        missions = self._supersession_missions()
        for mission in missions:
            row = self._maybe_mission_row(mission.id)
            outcomes.extend(self._observe_stalled_verification(mission, row))
            if row and row["state"] in ("MERGED", "CANCELLED", "FAILED"):
                # FAILED is parked, not settled: its merged_head_mismatch
                # settlement door (raised below) must survive this tidy-up.
                self._withdraw_open_decisions(
                    mission.id,
                    reason=f"resolved: mission closed out as {row['state']}",
                    keep_kinds=(
                        frozenset({"merged_head_mismatch"})
                        if row["state"] == "FAILED" else frozenset()),
                )
            if row and row["state"] in ("RECOMPOSE_BLOCKED", "FAILED"):
                outcome = self._observe_stuck_merged_pr(mission.id, row)
                if outcome is not None:
                    outcomes.append(outcome)
            if row and row["state"] == "DRAFT_READY" and row.get("run_id"):
                outcome = self._observe_detached_delivery(mission.id, row)
                if outcome is not None:
                    outcomes.append(outcome)
                    row = self._maybe_mission_row(mission.id)
            if row and row.get("run_id") and self._mission_has_open_decisions(mission.id):
                if self._observe_mission_pr_state(mission.id, row["run_id"]) == "CLOSED":
                    self._withdraw_open_decisions(
                        mission.id, reason="resolved: PR observed CLOSED on GitHub")
            if not row or not row.get("run_id") or not self._receipt_for(row["run_id"], "merge"):
                continue
            for predecessor in self._superseded_predecessors(mission):
                result = self._close_superseded_pr(mission, row, predecessor)
                if result is not None:
                    outcomes.append(result)
        return outcomes

    @staticmethod
    def _verification_commands_settled(events: list[Node]) -> bool:
        return MissionService._unanswered_command_wait(events) == 0

    @staticmethod
    def _unanswered_command_wait(events: list[Node]) -> float | None:
        """The longest a live waiter may still wait for an unanswered command.

        0 when every dispatched command has its result. A check cell waiter
        gives up at the duration its command intent expects, plus a 120-second
        result margin, so past that no live advance can record the result.
        A command with an intent and no dispatch was never sent: the dispatch
        record precedes the provider call, so nothing waits for that command.
        None when no command was announced, a dispatch lacks its identity, or
        an unanswered command's intent records no expected duration.
        """
        expected, pending, announced = {}, set(), False
        for node in events:
            kind = node.payload.get("kind")
            identity = (node.payload.get("operation_id"), node.payload.get("command_id"))
            if kind == "verification.command.intent":
                announced = True
                expected[identity] = MissionService._expected_seconds(node)
            elif kind == "verification.command.dispatch":
                if None in identity:
                    return None
                announced = True
                pending.add(identity)
            elif kind == "verification.command.result":
                pending.discard(identity)
        waits = [expected.get(identity) for identity in pending]
        return None if not announced or None in waits else max(waits, default=0.0)

    @staticmethod
    def _expected_seconds(intent: Node) -> float | None:
        data = intent.payload.get("data")
        seconds = data.get("expected_duration_seconds") if isinstance(data, dict) else None
        return float(seconds) if type(seconds) in (int, float) and 0 < seconds < float("inf") else None

    def _verification_events(self, run_id: str) -> list[Node]:
        # A pipeline resume restarts the idle clock: measured from the prior attempt's
        # last command, a resumed run was declared stalled 20 s in (2026-10-30).
        return sorted(
            (node for _, node in self.graph.neighbors(run_id, edge_type="produced", direction="out")
             if node.type == "Event" and (str(node.payload.get("kind", "")).startswith("verification.")
                                          or node.payload.get("kind") == "recovery.pipeline_resumed")),
            key=lambda node: (node.created_at, node.id))

    def recover_failed_advance(self, mission_id: str, run_id: str | None, exc: Exception) -> None:
        """Recover a dead Driver advance from settled verification facts, without replay."""
        pipeline_recovery._log_failure("driver_advance_failed", mission_id, exc)
        row = self._maybe_mission_row(mission_id)
        if (not row or not run_id or row.get("run_id") != run_id
                or row["state"] not in ("VERIFYING", "REVIEWING")):
            return
        frames = traceback.extract_tb(exc.__traceback__)
        location = f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else "unknown:0"
        reason = f"driver advance failed: {type(exc).__name__} at {location}"
        if self._verification_commands_settled(self._verification_events(run_id)):
            self._observe(
                mission_id, "RECOVERY_REQUIRED", trigger="inspection_failed",
                cursor=self._cursor_for(mission_id, row), blocked=reason)
        else:
            self._set_blocked(mission_id, reason, run_id=run_id, run_states=("VERIFYING", "REVIEWING"))

    def _observe_stalled_verification(self, mission: Node, row: dict | None) -> list[dict]:
        """Recover an idle pipeline using only its journal and registry."""
        from .storage import pipeline_restart
        now = time.time()
        stalled = pipeline_restart.stalled(self, mission, row, now)
        if stalled is None:
            return []
        idle, wait, quiet = stalled
        parked = row["state"] == "RECOVERY_REQUIRED"
        if not parked:
            unanswered = ", and a command never returned its result" if wait else ""
            self._observe(
                mission.id, "RECOVERY_REQUIRED", trigger="inspection_failed",
                cursor=self._cursor_for(mission.id, row),
                blocked=f"verification stalled: no live operation for {idle} seconds{unanswered}")
        pipeline_restart.settle_stalled(self, mission.id, row["run_id"], quiet_seconds=quiet, now=now)
        return [] if parked else [{"mission_id": mission.id, "state": "RECOVERY_REQUIRED"}]

    def _verification_idle_from(self, mission_id: str, state: str, events: list[Node]):
        """(waiter deadline, idle start) of a pipeline with no live writer, or None.

        A command that never returned is stalled only once its own waiter
        has given up: on 2026-11-05 a Driver advance died on a database
        timeout mid-command and held the core release for six hours. An
        advance that died before announcing any command leaves no waiter, so
        its idle time counts from entering this state (2026-11-08: two Builds
        sat in VERIFYING for an hour with no verification Event).
        """
        announced = any(node.payload.get("kind") in (
            "verification.command.intent", "verification.command.dispatch") for node in events)
        wait = self._unanswered_command_wait(events) if announced else 0.0
        stamps = [parse_timestamp(events[-1].created_at)] if events else []
        if not announced:
            stamps.append(self._entered_state_at(mission_id, state))
        stamps = [stamp for stamp in stamps if stamp is not None]
        return None if wait is None or not stamps else (wait, max(stamps))

    def _entered_state_at(self, mission_id: str, state: str):
        """When this Mission last entered ``state``, from its transition Events."""
        stamps = [parse_timestamp(str(node.payload.get("at") or node.created_at))
                  for _, node in self.graph.neighbors(mission_id, edge_type="produced", direction="out")
                  if node.type == "Event" and node.payload.get("kind") == "workflow.transition"
                  and node.payload.get("state") == state]
        return max((stamp for stamp in stamps if stamp is not None), default=None)

    def _run_event_anchor_housekeeping(self) -> None:
        """Commit Event-diet Merkle anchors on the restart-safe sweep this
        method already rides.

        Driver gates this whole method behind its 5-minute ``cleanup_due``
        tick (server.py); a dedicated cadence thread for anchoring alone is
        unnecessary. Bounded and idempotent per
        ``corpus/notes/2026-07-30-event-anchor-decision.md``: each call
        anchors at most ``event_anchors.DEFAULT_MAX_BATCHES_PER_CYCLE``
        windows and never re-anchors an already-anchored one. A failure
        here must never block the rest of this sweep — it leaves a durable
        degraded Event instead of raising, per the AR-1 silent-swallows
        discipline (corpus/notes/2026-08-03-silent-except-inventory.md).
        """
        try:
            event_anchors.run_cycle(self.graph)
        except Exception as exc:
            try:
                self.graph.put_node("Event", {
                    "kind": "event_anchor.degraded",
                    "at": utc_now(),
                    "reason": getattr(exc, "code", type(exc).__name__),
                }, {"creator": "agentos"})
            except Exception:
                traceback.print_exc()

    def _run_deslop_emitter(self) -> None:
        """Bounded recurring deslop-idea emitter, on this same cadence.

        All emitter logic lives in agentos/deslop.py — off by default
        (``deslop.emit_enabled``), deterministic, zero LLM involvement. A
        failure here must never block the rest of this sweep, per the AR-1
        silent-swallows discipline (corpus/notes/2026-08-03-silent-except-
        inventory.md).
        """
        try:
            deslop.run_cycle(self)
        except Exception as exc:
            try:
                self.graph.put_node("Event", {
                    "kind": "deslop.degraded",
                    "at": utc_now(),
                    "reason": getattr(exc, "code", type(exc).__name__),
                }, {"creator": "agentos"})
            except Exception:
                traceback.print_exc()

    def _run_program_settlements(self) -> list[dict]:
        """Prove and settle each current Program once (agentos/program_candidates.py, roadmap E12)."""
        from .program_candidates import reconcile_settlements
        return reconcile_settlements(self)

    def _run_orphaned_planning_claim_sweep(self) -> None:
        """Reconcile abandoned claims through the selected storage owner."""
        from .storage.maintenance import reconcile_planning_claims
        reconcile_planning_claims(self, _planning_claim_owner_is_alive)

    #: The purely ceremonial decision kinds and the one deterministic choice
    #: each accepts. Closed set: ``autonomy.ceremony_auto_answers`` may
    #: answer these and nothing else — approvals, Brain ratifications, and
    #: interview questions are out of scope by construction. pipeline_recovery
    #: is answered only resume, and only once its interrupted run succeeded
    #: and its worktree survives; defer and abandon carry real judgment and
    #: stay with the operator. operator_attention is a watchdog notice whose
    #: push already went out; its card only asked the owner to acknowledge it.
    CEREMONY_AUTO_ANSWER_CHOICES = {
        "merged_head_mismatch": "supersede",
        "delivery_recovery": "resume",
        "auto_merge_blocked": "acknowledge",
        "pipeline_recovery": "resume",
        "operator_attention": "acknowledge",
    }
    CEREMONY_AUTO_ANSWER_ACTOR = "agentos-policy"

    def _run_ceremony_auto_answers(self) -> None:
        """Answer ceremonial decisions the operator answers the same way
        every time, when the mechanical condition verifiably holds now.

        Policy switch ``autonomy.ceremony_auto_answers`` (default on).
        Every auto-answer flows through ``answer_decision`` — the exact code
        an operator answer takes — with actor ``agentos-policy``, so the
        durable Answer, close-out, events, and decision memory are identical
        to a hand answer. The precondition is re-observed from the mission's
        own recorded pull request at answer time, never trusted from the
        card: merged_head_mismatch requires the PR observed MERGED,
        delivery_recovery requires it observed MERGED or OPEN and
        MERGEABLE (the block reason is gone), auto_merge_blocked is
        informational and needs nothing further. A failed GitHub
        observation, or a binding the answer path refuses, skips silently
        until the next sweep — the sweep never guesses.
        """
        try:
            if not policy_mod.get_bool("autonomy.ceremony_auto_answers"):
                return
            if hasattr(self.graph, "database"):
                from .storage.system_health_cards import open_decisions
                candidates = open_decisions(self.graph, self.CEREMONY_AUTO_ANSWER_CHOICES)
            else:
                candidates = self.graph.iter_type("Decision")
            for decision in candidates:
                payload = decision.payload or {}
                choice = self.CEREMONY_AUTO_ANSWER_CHOICES.get(
                    str(payload.get("kind") or ""))
                if choice is None:
                    continue
                if choice not in (payload.get("options") or []):
                    continue
                if self.graph.neighbors(
                        decision.id, edge_type="answers", direction="in"):
                    continue
                try:
                    if not self._ceremony_condition_holds(decision):
                        continue
                    self._ceremony_answer(decision, choice)
                except Exception:
                    # The decision stays open for the operator; the next
                    # sweep re-observes. Never guess past a refused binding
                    # or a failed action.
                    continue
        except Exception as exc:
            # AR-1 silent-swallows discipline: a broken enumeration must not
            # block the rest of this sweep, and leaves a durable record.
            try:
                self.graph.put_node("Event", {
                    "kind": "ceremony_auto_answers.degraded",
                    "at": utc_now(),
                    "reason": getattr(exc, "code", type(exc).__name__),
                }, {"creator": "agentos"})
            except Exception:
                traceback.print_exc()

    #: Starts a delivery_recovery resume off the driver thread. A resume runs
    #: a whole candidate merge gate (minutes); inline, it held the dispatch
    #: driver on 2026-11-02. Tests swap in ``lambda work: work()``.
    ceremony_resume_start: Callable[[Callable[[], None]], None] = staticmethod(
        lambda work: threading.Thread(
            target=work, name="agentos-delivery-resume", daemon=True).start())

    def _ceremony_answer(self, decision: Node, choice: str) -> None:
        """Answer inline, except the resumes: one background resume per
        delivery_recovery episode and one per pipeline_recovery run, through
        the same ``answer_decision`` path."""
        def answer() -> None:
            self.answer_decision(
                decision_id=decision.id, choice=choice,
                approver=self.CEREMONY_AUTO_ANSWER_ACTOR)
        kind = decision.payload.get("kind")
        if kind == "pipeline_recovery":
            key = f"pipeline_recovery:{decision.payload.get('run_id')}"
        elif kind == "delivery_recovery":
            key = str(decision.payload.get("delivery_episode") or decision.id)
        else:
            answer()
            return

        def work() -> None:
            try:
                answer()
            except Exception:
                # As inline: the card stays open; the next sweep re-observes.
                return
        self._start_background_resume(key, work)

    def _start_background_resume(self, key: str, work: Callable[[], None]) -> bool:
        """Start ``work`` through ``ceremony_resume_start`` unless a resume for
        ``key`` is already in flight; the key frees when the work ends.
        Returns whether this call started work."""
        with _CEREMONY_RESUME_LOCK:
            if key in _CEREMONY_RESUMES_IN_FLIGHT:
                return False
            _CEREMONY_RESUMES_IN_FLIGHT.add(key)

        def run() -> None:
            try:
                work()
            finally:
                with _CEREMONY_RESUME_LOCK:
                    _CEREMONY_RESUMES_IN_FLIGHT.discard(key)
        try:
            self.ceremony_resume_start(run)
        except BaseException:
            with _CEREMONY_RESUME_LOCK:
                _CEREMONY_RESUMES_IN_FLIGHT.discard(key)
            raise
        return True

    def _ceremony_condition_holds(self, decision: Node) -> bool:
        """Whether this ceremonial decision's mechanical precondition holds,
        re-observed from the mission's recorded pull request or pipeline."""
        kind = decision.payload.get("kind")
        if kind in delivery_cards.NOTICE_KINDS:
            return delivery_cards.notice_settled(self, decision)
        if kind == "pipeline_recovery":
            return self._pipeline_ceremony_holds(decision)
        run_id = str(decision.payload.get("run_id") or "")
        if not run_id:
            return False
        value = self._mission_pr(run_id)
        if value is None:
            return False
        _, record, root = value
        try:
            live = self.remote_factory(root).observe_pull_request(record)
        except Exception:
            return False
        state = str(live.get("state") or "").upper()
        if kind == "merged_head_mismatch":
            return state == "MERGED"
        mergeable = str(live.get("mergeable") or "").upper()
        return state == "MERGED" or (
            state == "OPEN" and mergeable == "MERGEABLE")

    def _pipeline_ceremony_holds(self, decision: Node) -> bool:
        """Resume needs no judgment only for the Mission's newest
        pipeline_recovery card whose episode, run and stage are still the
        Mission's own, once that run's supervisor finished succeeded and its
        allocation worktree is still a directory. A Mission without a run
        raises, which leaves the card open."""
        payload = decision.payload
        mission_id = decision_mission_target(self.graph, decision.id)
        row = self._maybe_mission_row(mission_id) if mission_id else None
        if row is None:
            return False
        cards = [node.id for _, node in self.graph.neighbors(
            mission_id, edge_type="decides", direction="in")
            if node.payload.get("kind") == "pipeline_recovery"]
        current = (max(cards), self._pipeline_recovery_episode(row),
                   row["run_id"], row["state"])
        if current != (decision.id, payload.get("pipeline_episode"),
                       payload.get("run_id"), payload.get("pipeline_stage")):
            return False
        handle = self.registry.get(row["run_id"])
        allocation = self.graph.require(row["run_id"]).payload["allocation"]
        return (handle is not None
                and (handle.outcome() or {}).get("status") == "succeeded"
                and os.path.isdir(allocation.get("worktree_path", "")))

    def _run_queue_auto_groom(self) -> None:
        """Retire proven-obsolete queued Ideas on the recurring Driver sweep.

        Matching remains a read-only shared projection.  Each chosen match is
        revalidated and appended independently so one lifecycle racing to a
        planned or retired head cannot block the rest of the deterministic
        sweep.  The policy getter is called every cycle, making the registry's
        ordinary hot reload the disable switch.  Enabled passes persist their
        latest observation operationally.  A changed outcome appends one
        summary Receipt; repeated action-free outcomes reuse the accepted
        fingerprint, while consequential actions and failures always append.
        """
        if not policy_mod.get_bool("queue.auto_groom"):
            return
        summary: dict[str, list] = {"retired": [], "suggested": [], "deferred": [], "kept": [], "withdrawn": [], "degraded": [], "held": []}
        summary["evidence"] = groom_evidence.sweep(self)
        try:
            summary["withdrawn"] = self._withdraw_stale_retirement_cards()
            matches, pass_data = self._queue_groom_inputs()
            deploy_evidence = queue_groom.deploy_evidence_from_attestation(
                self._queue_groom_deploy_attestation(), self._canonical_repository_identity)
            gate = queue_groom.obsolete_gate_repair_findings(
                pass_data, deploy_evidence)
            forked = queue_groom.forked_head_findings(pass_data)
            delivery = queue_groom.delivery_suggestion_findings(
                pass_data, probe=self._queue_groom_probe())
        except Exception as exc:
            self._queue_groom_degraded(summary, "load", exc)
            self._record_queue_groom_receipt(summary)
            return
        for match in matches:
            try:
                if self._retire_completed_idea_match(match):
                    summary["retired"].append({
                        "idea_id": str(match["queued_idea_id"]),
                        "reason": "complete merge receipt evidence",
                        "evidence": dict(match["evidence"]),
                    })
            except Exception as exc:
                self._queue_groom_degraded(summary, "finding", exc)
        for finding in gate["retire"]:
            try:
                self._retire_gate_repair_finding(finding, summary)
            except Exception as exc:
                self._queue_groom_degraded(summary, "finding", exc)
        queue_groom_dependencies.retire_dependency_dead(self, summary)
        for finding in forked["retire"]:
            try:
                self._retire_forked_head_finding(finding, summary)
            except Exception as exc:
                self._queue_groom_degraded(summary, "finding", exc)
        try:
            self._record_groom_delivery_suggestions(delivery, summary)
        except Exception as exc:
            self._queue_groom_degraded(summary, "suggestions", exc)
        summary["deferred"] = list(gate["defer"]) + list(forked["defer"]) + list(delivery["defer"])
        summary["kept"] = list(gate["kept"])
        self._record_queue_groom_receipt(summary)

    def _queue_groom_inputs(self):
        from .storage.groom_reads import load
        return load(self.graph, canonical_repository_identity=self._canonical_repository_identity)

    def _record_groom_delivery_suggestions(self, delivery, summary):
        open_batch, resolved_batch = retirement_batch_fingerprint_state(
            self.graph)
        batchable = [
            finding for finding in delivery["suggest"]
            if str(finding["outcome_fingerprint"])
            not in open_batch | resolved_batch
        ]
        by_repository: dict[str, list[dict]] = {}
        for finding in batchable:
            by_repository.setdefault(
                str(finding["repository_key"]), []).append(finding)
        batched: set[str] = set()
        for repository_key in sorted(by_repository):
            cohort = sorted(
                by_repository[repository_key],
                key=lambda item: str(item["idea_id"]))
            if len(cohort) < 2:
                continue
            try:
                if self._raise_retirement_batch(
                        repository_key, cohort, summary):
                    batched.update(str(item["outcome_fingerprint"])
                                   for item in cohort)
            except Exception as exc:
                self._queue_groom_degraded(summary, "finding", exc)
        # Refresh after creation so a concurrent sweep that won the exact
        # batch race cannot be followed by duplicate legacy cards here.
        open_batch, _ = retirement_batch_fingerprint_state(self.graph)
        for finding in delivery["suggest"]:
            fingerprint = str(finding["outcome_fingerprint"])
            if fingerprint in batched or fingerprint in open_batch:
                continue
            try:
                self._raise_retirement_suggestion(finding, summary)
            except Exception as exc:
                self._queue_groom_degraded(summary, "finding", exc)

    def _withdraw_stale_retirement_cards(self) -> list[dict]:
        from .storage.groom_reconcile import reconcile
        return reconcile(self.graph, same_repository=self._same_repository)

    def _queue_groom_probe(self) -> queue_groom.OriginMainProbe:
        """One read-only origin/main probe instance per groom pass."""
        return queue_groom.OriginMainProbe()

    def _queue_groom_deploy_attestation(self) -> dict | None:
        """The recorded continuous-deploy attestation, or None when unreadable."""
        try:
            return json.loads(
                (self.state_root / "continuous-deploy.json").read_text(
                    encoding="utf-8"))
        except Exception:
            return None

    @staticmethod
    def _queue_groom_degraded(
            summary: dict, stage: str, exc: Exception) -> None:
        """Fold one degraded lifecycle into the pass's single summary Receipt."""
        summary["degraded"].append({
            "stage": stage,
            "reason": getattr(exc, "code", type(exc).__name__),
        })

    def _record_queue_groom_receipt(self, summary: dict) -> None:
        """Persist every heartbeat and append only changed sweep Receipts.

        The timestamp-free outcome is the stable identity.  The Receipt and
        accepted fingerprint share one transaction, so a restart can suppress
        an unchanged observation only after its required Receipt is durable.
        The operational heartbeat retains the latest observation time; the
        append-only graph records changes, not repeated polling noise.
        """
        outcome = {
            key: summary.get(key, []) for key in (
                "retired", "suggested", "deferred", "kept", "withdrawn",
                "degraded", "held",
            )
        }
        observed_at = utc_now()
        try:
            from .storage.queue_groom import record
            record(self.graph, outcome, observed_at)
        except Exception:
            traceback.print_exc()

    def _groom_retire_if_actionable(self, idea_id: str, reason: str) -> bool:
        """Atomically revalidate and retire one queued Idea, if still eligible."""
        from .storage.groom_auto_retire import retire_if_actionable
        return retire_if_actionable(self.graph, idea_id, reason)

    def _retire_completed_idea_match(self, match: dict) -> bool:
        """Atomically revalidate and retire one complete matcher finding."""
        idea_id = str(match["queued_idea_id"])
        evidence = dict(match["evidence"])
        mission_id = str(evidence["mission_id"])
        merge_sha = str(evidence["merge_sha"])
        receipt_id = str(evidence["merge_receipt_id"])
        reason = (
            f"automatic queue grooming: mission {mission_id}; "
            f"merge SHA {merge_sha}; merge receipt {receipt_id}"
        )
        return self._groom_retire_if_actionable(idea_id, reason)

    def _retire_gate_repair_finding(self, finding: dict, summary: dict) -> bool:
        """Retire a gate-repair idea whose SHA left the parked red tip."""
        idea_id = str(finding["idea_id"])
        sha = str(finding["gate_sha"])
        evidence = dict(finding["evidence"])
        parked = evidence.get("parked_red_tip") or "none"
        deployed = evidence.get("deployed_commit") or "unknown"
        reason = (
            f"automatic queue grooming: gate repair for {sha} is obsolete; "
            f"deploy attestation records parked red tip {parked} and "
            f"deployed commit {deployed}, so {sha} is no longer the parked "
            "red tip"
        )
        if not self._groom_retire_if_actionable(idea_id, reason):
            return False
        summary["retired"].append({
            "idea_id": idea_id, "reason": reason, "evidence": evidence,
        })
        return True

    def _retire_forked_head_finding(self, finding: dict, summary: dict) -> bool:
        """Retire an older forked head its newest sibling supersedes.

        A forked component has more than one head by definition, so the
        single-head lifecycle resolver (and retire_idea, which uses it)
        cannot validate it; the checks below revalidate the exact head
        facts directly and append the retired revision in the same shape
        retire_idea writes.
        """
        idea_id = str(finding["idea_id"])
        kept_id = str(finding["kept_idea_id"])
        reason = (
            f"automatic queue grooming: superseded by newer queued revision "
            f"{kept_id} with the same normalized first line in the same "
            "repository-scoped ancestry"
        )
        from .storage.groom_auto_retire import retire_fork
        changed = retire_fork(self.graph, idea_id, kept_id, reason, same_repository=self._same_repository)
        if not changed:
            return False
        summary["retired"].append({"idea_id": idea_id, "reason": reason,
            "evidence": {"kind": "forked_head", "kept_idea_id": kept_id, "first_line": finding.get("first_line")}})
        return True

    def _raise_retirement_batch(
        self, repository_key: str, findings: list[dict], summary: dict,
    ) -> bool:
        """Raise one owner-controlled card for a same-repository cohort."""
        if len(findings) < 2:
            return False
        candidates = batch_candidates(findings)
        batch_key = queue_groom.retirement_batch_key(
            repository_key, candidates)
        roots = [str(item["repository_root"]) for item in findings]
        if (not roots or any(not self._same_repository(roots[0], root)
                             for root in roots[1:])):
            return False
        payload = batch_payload(batch_key, roots[0], candidates,
            option_effects=decision_option_effects(["retire_all", "keep_all"]), observed_at=utc_now())
        from .storage.groom_offers import suggest_batch
        decision = suggest_batch(self.graph, repository_key, payload, same_repository=self._same_repository)
        if decision is None:
            return False
        try:
            self.notifier.notify(decision)
        except Exception:
            traceback.print_exc()
        summary["suggested"].append({
            "decision_id": decision.id, "batch_key": batch_key,
            "idea_ids": [item["idea_id"] for item in candidates],
            "outcome_fingerprints": [item["outcome_fingerprint"] for item in candidates],
        })
        return True

    def _raise_retirement_suggestion(self, finding: dict, summary: dict) -> bool:
        """Record at most one owner-answerable Decision per Idea lifecycle."""
        from .storage.groom_offers import suggest
        decision = suggest(self.graph, finding, option_effects=decision_option_effects(["retire", "keep"]), observed_at=utc_now())
        if decision is None:
            return False
        try:
            self.notifier.notify(decision)
        except Exception:
            traceback.print_exc()
        summary["suggested"].append({"idea_id": str(finding["idea_id"]), "decision_id": decision.id,
                                     "authority_sha": str(finding["authority_sha"]), "evidence": list(finding["evidence"])})
        return True

    def _mission_has_open_decisions(self, mission_id: str) -> bool:
        return any(decision.type == "Decision" and not self.graph.neighbors(
            decision.id, edge_type="answers", direction="in")
            for _, decision in self.graph.neighbors(
                mission_id, edge_type="decides", direction="in"))

    def _mission_pr(self, run_id: str) -> tuple[Node, PullRequestRecord, Path] | None:
        run = self.graph.get(run_id)
        if run is None:
            return None
        prs = [node for _, node in self.graph.neighbors(
            run_id, edge_type="delivered_as", direction="out")
            if node.type == "PullRequest"]
        if not prs:
            return None
        pr = prs[-1]
        allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
        return pr, PullRequestRecord(
            number=int(pr.payload["number"]), url=str(pr.payload["url"]),
            repository=str(pr.payload["repository"]), base_branch="main",
            head_branch=str(pr.payload["head_branch"]),
            head_commit=str(pr.payload["head_commit"]),
            is_draft=bool(pr.payload.get("is_draft", True))), Path(allocation.repository_root)

    def _observe_mission_pr_state(self, mission_id: str, run_id: str) -> str | None:
        value = self._mission_pr(run_id)
        if value is None:
            return None
        _, record, root = value
        try:
            return str(self.remote_factory(root).observe_pull_request(
                record).get("state") or "").upper() or None
        except Exception:
            return None

    def _observe_stuck_merged_pr(self, mission_id: str, row: dict) -> dict | None:
        """Settlement door for a parked mission whose own PR merged outside.

        RECOMPOSE_BLOCKED and FAILED missions sit outside the DRAFT_READY
        observation loop, so a pull request merged externally (an operator
        hand-resolving the conflict, GitHub automerge landing it) previously
        left them parked forever with no settlement door (missions
        01M0DJ6QYR1DRHDY8PE8SENCEQ and 01M0D7GGEY4F7BEQARJMXEVKJQ,
        2026-08-19). This sweep observes ONLY the mission's own recorded
        pull request and raises the same single merged_head_mismatch
        supersede Decision the DRAFT_READY path uses; it never merges,
        pushes, retries, or changes state on its own. An OPEN or absent PR
        leaves the mission — and its retry_pipeline/retry_run/cancel doors —
        completely untouched.
        """
        run_id = row.get("run_id")
        if not run_id:
            return None
        value = self._mission_pr(run_id)
        if value is None:
            return None
        pr, record, root = value
        run = self.graph.get(run_id)
        if run is None:
            return None
        # One door per mission: an open card needs no re-observation, and a
        # durably answered one replays its close-out after any crash gap.
        prior = [
            node for _, node in self.graph.neighbors(
                mission_id, edge_type="decides", direction="in")
            if node.type == "Decision"
            and node.payload.get("kind") == "merged_head_mismatch"
            and node.payload.get("run_id") == run_id
        ]
        if prior:
            latest = max(prior, key=lambda node: (node.created_at, node.id))
            answers = self.graph.neighbors(
                latest.id, edge_type="answers", direction="in")
            if not any(node.payload.get("choice") == "supersede"
                       for _, node in answers):
                return None
            settled = self._complete_merged_head_mismatch(latest, mission_id)
            return {
                "mission_id": mission_id,
                "reason": "merged_head_mismatch_settled",
                "finalized": settled,
                "read_only": True,
            }
        try:
            live = self.remote_factory(root).observe_pull_request(record)
        except Exception:
            # Observation-only sweep hook: a failed read never blocks the
            # rest of housekeeping; the next cycle observes again.
            return None
        if str(live.get("state") or "").upper() != "MERGED":
            return None
        self.delivery._record_pull_request_observation(run_id, record, live)
        decision, created = self.delivery._merged_head_mismatch_decision(
            mission_id, run, record,
            reviewed_head=self._approved_review_head(run_id),
            observed_head=str(live.get("head_commit") or "").strip(),
            parked_state=str(row["state"]),
        )
        return {
            "mission_id": mission_id,
            "reason": (
                "merged_head_mismatch_decision_requested" if created
                else "merged_head_mismatch_decision_already_recorded"
            ),
            "decision_id": decision.id,
            "automatic_action": False,
            "read_only": True,
        }

    def _close_superseded_pr(
        self, successor: Node, successor_row: dict, predecessor: Node,
    ) -> dict | None:
        old_row = self._maybe_mission_row(predecessor.id)
        if not old_row or not old_row.get("run_id"):
            return None
        value = self._mission_pr(old_row["run_id"])
        if value is None:
            return None
        pr, record, root = value
        from .storage.node_reads import select
        receipts = select(self.graph, "Receipt", payload={
            "effect": "superseded_pull_request_close", "predecessor_pr": pr.id,
            "successor_mission": successor.id}, limit=1)
        if any(node.payload.get("effect") == "superseded_pull_request_close"
               and node.payload.get("predecessor_pr") == pr.id
               and node.payload.get("successor_mission") == successor.id
               for node in receipts):
            return None
        try:
            state = str(self.remote_factory(root).observe_pull_request(
                record).get("state") or "").upper()
        except Exception as exc:
            return {"mission_id": predecessor.id, "closed": False,
                    "reason": getattr(exc, "code", type(exc).__name__)}
        if state in ("CLOSED", "MERGED"):
            if state == "CLOSED":
                self._withdraw_open_decisions(
                    predecessor.id, reason="resolved: PR observed CLOSED on GitHub")
            return {"mission_id": predecessor.id, "closed": False, "reason": state}
        if state != "OPEN":
            return {"mission_id": predecessor.id, "closed": False,
                    "reason": state or "UNKNOWN"}
        grant = self.merge_grants.current()
        successor_repo = (successor.payload.get("repository") or {}).get("slug")
        if (not policy_mod.get_bool("delivery.supersession_closes_pr")
                or not grant or not self.merge_grants.covers(grant, record.repository)
                or successor_repo != record.repository):
            return {"mission_id": predecessor.id, "closed": False,
                    "reason": "grant_ineligible"}
        successor_value = self._mission_pr(successor_row["run_id"])
        if successor_value is None:
            return None
        _, successor_record, _ = successor_value
        marker = f"<!-- agentos-supersession-close:{successor.id}:{predecessor.id} -->"
        comment = (f"Closed because replacement PR {successor_record.url} from merged "
                   f"Agent OS mission `{successor.id}` supersedes mission "
                   f"`{predecessor.id}`.")
        try:
            self.remote_factory(root).close_superseded_pull_request(
                record, comment=comment, marker=marker)
        except Exception as exc:
            return {"mission_id": predecessor.id, "closed": False,
                    "reason": getattr(exc, "code", type(exc).__name__)}
        receipt = self.graph.put_node("Receipt", {
            "effect": "superseded_pull_request_close",
            "predecessor_mission": predecessor.id, "predecessor_pr": pr.id,
            "url": record.url, "successor_mission": successor.id,
            "successor_pr": successor_record.url,
        }, {"creator": "agentos"})
        self.graph.put_edge(receipt.id, pr.id, "receipt_of")
        self._withdraw_open_decisions(
            predecessor.id, reason=f"superseded by merged mission {successor.id}")
        return {"mission_id": predecessor.id, "closed": True, "receipt": receipt.id}

    def _bump_counter(self, name: str) -> None:
        """Monotonic operational counter, keyed by name."""
        from .storage.service_observations import increment
        with self.graph.transaction() as transaction:
            increment(transaction, name)

    def _redelivery_fingerprint(
        self, run_id: str, stage: str, base: str | None, trigger: dict,
    ) -> dict:
        """See agentos.delivery.redelivery_fingerprint (both backends)."""
        return redelivery_fingerprint(self.graph, run_id, stage, base, trigger)

    def _redelivery_matching_observation(
        self, *, kind: str, run_id: str, reviewed_head: str,
        new_base: str | None, fingerprint: dict, node_type: str,
        attempt: int | None = None,
    ) -> Node | None:
        """The most recently recorded redelivery observation of ``kind``
        for this (run, reviewed_head, new_base[, attempt]) identity, if
        its fingerprint exactly matches ``fingerprint`` — meaning nothing
        external has changed since it was written and the caller should
        write nothing new. Returns None when the identity is unseen or
        the last recorded fingerprint differs, which is exactly a
        material change (base moved, PR mergeable/state changed, quota
        window cleared) and calls for exactly one new observation.

        Callers must hold ``self.graph.lock`` across both this read and
        any resulting write — otherwise two concurrent observers of the
        same tuple can both see "nothing recorded yet" and each append
        their own copy.
        """
        if node_type == "Event":
            candidates = [
                node for node in self.graph.produced_events(run_id, kind=kind)
                if node.payload.get("reviewed_head") == reviewed_head
                and node.payload.get("new_base") == new_base
                and (attempt is None or node.payload.get("attempt") == attempt)]
        else:
            candidates = [
                node for node in self.graph.iter_type("Receipt")
                if node.payload.get("effect") == kind
                and node.payload.get("run") == run_id
                and node.payload.get("reviewed_head") == reviewed_head
                and node.payload.get("new_base") == new_base
                and (attempt is None or node.payload.get("attempt") == attempt)]
        if not candidates:
            return None
        latest = max(candidates, key=lambda node: node.id)
        return latest if latest.payload.get("fingerprint") == fingerprint else None

    def _mechanical_redelivery(
        self, mission_id: str, run: Node, pr: Node, record: PullRequestRecord,
        remote, *, delegated_by: str, trigger: dict,
        canonical_argv: list[str] | None = None, automatic: bool = False,
    ) -> dict:
        closed = self._closed_pull_request_short_circuit(
            mission_id, run, pr, record, remote,
            delegated_by=delegated_by,
            stage=("automatic_redelivery" if automatic
                   else "mechanical_redelivery"),
        )
        if closed is not None:
            return closed
        self._bump_counter("mechanical_redelivery_started")
        stage = "automatic_redelivery" if automatic else "mechanical_redelivery"
        inputs = None
        try:
            inputs = remote.resolve_merge_inputs(record)
        except Exception as exc:
            deferred = self.delivery._defer_github(
                mission_id, run, exc, stage=stage, delegated_by=delegated_by)
            if deferred is not None:
                return {"merged": False, "reason": "github.graphql_quota_exhausted",
                        "blocker": "github_quota", **deferred}
            fingerprint = self._redelivery_fingerprint(run.id, stage, None, trigger)
            result = {"merged": False,
                      "reason": getattr(exc, "code", type(exc).__name__),
                      "blocker": "mechanical_redelivery",
                      "evidence": {"trigger": trigger, "attempt": 1,
                                   "detail": str(exc)[:1000],
                                   "reviewed_head": record.head_commit,
                                   "new_base": None, "fingerprint": fingerprint}}
            return self._record_merge_blockage(
                mission_id, run, pr, record, result, delegated_by)
        fingerprint = self._redelivery_fingerprint(
            run.id, stage, inputs["base"], trigger)
        with self.graph.lock:
            starts = [n for n in self.graph.nodes_of_type("Receipt", limit=1000)
                      if n.payload.get("effect") == "mechanical_redelivery"
                      and n.payload.get("run") == run.id
                      and n.payload.get("reviewed_head") == record.head_commit
                      and n.payload.get("new_base") == inputs["base"]]
            if len(starts) >= 2:
                result = {"merged": False, "reason": "attempts_exhausted",
                          "blocker": "mechanical_redelivery",
                          "evidence": {
                              "attempts": len(starts), "trigger": trigger,
                              "reviewed_head": record.head_commit,
                              "new_base": inputs["base"],
                              "fingerprint": fingerprint,
                          }}
                if self._redelivery_matching_observation(
                    kind="mechanical_redelivery.exhausted", run_id=run.id,
                    reviewed_head=record.head_commit, new_base=inputs["base"],
                    fingerprint=fingerprint, node_type="Event",
                ) is None:
                    self._event(
                        run.id, "mechanical_redelivery.exhausted",
                        result["evidence"],
                    )
                return self._record_merge_blockage(
                    mission_id, run, pr, record, result, delegated_by,
                    create_receipt=False)
            attempt = len(starts) + 1
            start_payload = {
                "effect": "mechanical_redelivery_start", "run": run.id,
                "attempt": attempt, "reviewed_head": record.head_commit,
                "old_head": record.head_commit, "old_base": str(
                    (self.graph.require(mission_id).payload.get("repository") or {})
                    .get("base_commit") or ""),
                "new_base": inputs["base"], "trigger": trigger,
                "delegated_by": delegated_by, "url": record.url,
                "fingerprint": fingerprint,
            }
            # A prior call for this exact attempt already recorded this
            # exact fingerprint — most often because it returned before
            # reaching the terminal write below (e.g. the automerge grant
            # disappeared mid-flight) and got re-entered with nothing
            # about the world changed. Reuse that Receipt instead of
            # appending a duplicate; the actual redelivery work below
            # still runs exactly as it would have otherwise.
            reused_start = self._redelivery_matching_observation(
                kind="mechanical_redelivery_start", run_id=run.id,
                reviewed_head=record.head_commit, new_base=inputs["base"],
                fingerprint=fingerprint, node_type="Receipt", attempt=attempt)
            if reused_start is not None:
                started = reused_start
            else:
                started = self.graph.put_node(
                    "Receipt", start_payload, {"creator": "agentos"})
                self.graph.put_edge(started.id, pr.id, "receipt_of")
                self._event(
                    run.id, "mechanical_redelivery.started", start_payload)
        repository = self.graph.require(mission_id).payload.get("repository") or {}
        if canonical_argv is None:
            verification = repository.get("canonical_verification")
            if "canonical_verification" not in repository:
                canonical_argv = CANONICAL_GATE_COMMAND.split()
            elif not isinstance(verification, dict) or verification.get("argv") is None:
                canonical_argv = []
            else:
                canonical_argv = list(verification["argv"])
        allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
        manager = self._worktree_manager(allocation.repository_root)
        proof = manager.mechanical_redelivery(
            allocation, expected_head=record.head_commit,
            old_base=str(repository.get("base_commit") or allocation.base_commit),
            new_base=str(inputs["base"]), base_branch=record.base_branch,
            canonical_argv=canonical_argv)
        evidence = {**start_payload, **proof, "start_receipt": started.id,
                    "push_result": {"pushed": False},
                    "final_disposition": proof.get("disposition")}
        result: dict = {"merged": False, "reason": proof.get("disposition"),
                        "blocker": "mechanical_redelivery", "evidence": evidence}
        if proof.get("disposition") == "ready_to_push":
            if automatic:
                slug = repository.get("slug")
                grant = self.merge_grants.automatic(slug)
                if grant is None:
                    evidence["final_disposition"] = "automerge_disabled"
                    evidence["local_restore"] = manager.restore_redelivery_head(
                        allocation, expected_head=record.head_commit)
                    return {"merged": False, "reason": "automerge_disabled",
                            "evidence": evidence}
                delegated_by = self.merge_grants.attribution(grant)
                evidence["delegated_by"] = delegated_by
            quota_exc = None
            try:
                evidence["push_result"] = remote.push_mechanical_descendant(
                    record, str(proof["new_head"]),
                    expected_base=str(inputs["base"]))
                retry = PullRequestRecord(
                    number=record.number, url=record.url,
                    repository=record.repository, base_branch=record.base_branch,
                    head_branch=record.head_branch,
                    head_commit=str(proof["new_head"]), is_draft=True)
                if automatic:
                    grant = self.merge_grants.automatic(slug)
                    if grant is None:
                        raise ServiceError("automerge_disabled")
                    delegated_by = self.merge_grants.attribution(grant)
                    evidence["delegated_by"] = delegated_by
                self._gh_ready(remote, retry)
                if automatic:
                    grant = self.merge_grants.automatic(slug)
                    if grant is None:
                        raise ServiceError("automerge_disabled")
                    delegated_by = self.merge_grants.attribution(grant)
                    evidence["delegated_by"] = delegated_by
                result = MissionService._brokered_merge(
                    self, remote, retry, run, mission_id, expected_base=str(inputs["base"]),
                    automatic=automatic, delegated_by=delegated_by)
                evidence["final_disposition"] = (
                    "merged" if result.get("merged") else result.get("reason"))
                evidence["merge_result"] = dict(result)
            except Exception as exc:
                if self._quota_detail(exc) is not None:
                    quota_exc = exc
                evidence["final_disposition"] = getattr(
                    exc, "code", type(exc).__name__)
                evidence["push_result"] = {
                    **dict(evidence.get("push_result") or {}),
                    "error": str(exc)[:1000]}
                result = {"merged": False,
                          "reason": evidence["final_disposition"],
                          "blocker": "mechanical_redelivery",
                          "evidence": evidence}
                if evidence.get("push_result", {}).get("pushed"):
                    try:
                        evidence["remote_rollback"] = remote.restore_mechanical_head(
                            record, str(proof["new_head"]),
                            expected_base=str(inputs["base"]))
                        evidence["push_result"]["pushed"] = False
                    except Exception as rollback_exc:
                        evidence["remote_rollback"] = {
                            "restored": False,
                            "error": str(rollback_exc)[:1000]}
            evidence["local_restore"] = manager.restore_redelivery_head(
                allocation, expected_head=record.head_commit)
            if quota_exc is not None:
                deferred = self.delivery._defer_github(
                    mission_id, run, quota_exc, stage=stage,
                    delegated_by=delegated_by)
                return {"merged": False, "reason": "github.graphql_quota_exhausted",
                        "blocker": "github_quota", **(deferred or {})}
        with self.graph.lock:
            # Same reuse rationale as the start Receipt above: two
            # concurrent observers of this exact attempt, or a re-entry
            # after an early return further up, must not each append
            # their own terminal fact for identical evidence.
            reused_terminal = self._redelivery_matching_observation(
                kind="mechanical_redelivery", run_id=run.id,
                reviewed_head=record.head_commit, new_base=inputs["base"],
                fingerprint=fingerprint, node_type="Receipt", attempt=attempt)
            if reused_terminal is not None:
                terminal = reused_terminal
            else:
                terminal = self.graph.put_node(
                    "Receipt", {**evidence, "effect": "mechanical_redelivery"},
                    {"creator": "agentos"})
                self.graph.put_edge(terminal.id, pr.id, "receipt_of")
                self._event(run.id, "mechanical_redelivery.terminal", evidence)
        if result.get("merged"):
            receipt = self.graph.put_node(
                "Receipt", {"effect": "merge", "run": run.id,
                            "sha": result.get("sha"), "url": record.url,
                            "delegated_by": delegated_by,
                            "mechanical_redelivery_receipt": terminal.id},
                {"creator": "agentos"})
            self.graph.put_edge(receipt.id, pr.id, "receipt_of")
            self._event(run.id, "delivery.merged", {
                "sha": result.get("sha"), "delegated_by": delegated_by})
            return result
        terminal_dispositions = {
            "textual_conflicts", "content_delta", "canonical_gate_unavailable",
            "canonical_gate_failed", "canonical_gate_timeout",
            "canonical_gate_error", "verification_dirtied_worktree",
            "redelivery.worktree_dirty", "redelivery.head_mismatch",
            "redelivery.branch_mismatch", "redelivery.allocation_invalid",
        }
        if proof.get("disposition") in terminal_dispositions or attempt >= 2:
            return self._record_merge_blockage(
                mission_id, run, pr, record, result, delegated_by,
                create_receipt=False)
        return result

    def _record_observed_merge(self, run, pr, record, merge_commit, **evidence):
        detail = {"repository": record.repository, "url": record.url, "sha": merge_commit,
                  "provenance": "github_read_only_observation", **evidence}
        payload = {"effect": "merge", "run": run.id, **detail, "observed_via": "gh", "read_only": True}
        from .storage.delivery_settlement import record_completion
        return record_completion(self.graph, run.id, record, {**payload, "head_commit": record.head_commit},
                                 event=("delivery.merge_observed", detail))

    def _record_closed_observation(self, run, pr, record, **detail):
        payload = {"effect": "pull_request_closed", "run": run.id, "repository": record.repository,
            "number": record.number, "url": record.url, "head_commit": record.head_commit, "pull_request_state": "CLOSED",
            "merged": False, "provenance": "github_read_only_observation", "observed_via": "gh",
            "observed_at": utc_now(), "read_only": True, **detail}
        from .storage.delivery_settlement import record_completion
        return record_completion(self.graph, run.id, record, payload)

    def _finalize_merged(
        self, mission_id: str, *, receipt: Node | None = None,
    ) -> bool:
        """Close out a DRAFT_READY mission whose PR has durably merged.

        The merge Receipt is the proof the branch content is durable. The
        close-out records that the story ended as canonical MERGED with
        close_out="merged", and then reclaims the worktree. Idempotent and
        best-effort by design: the transition commits FIRST, and no cleanup
        failure (pre-schema allocation payloads, moved/deleted repos,
        already-removed dirs) can undo it, surface as an error to a merge
        caller, or wedge a sweep.
        """
        return self._finalize_native_delivery(mission_id, receipt=receipt)

    def _cleanup_merged_worktree(self, run_id: str) -> None:
        run = None
        try:
            run = self.graph.require(run_id)
            allocation = WorktreeAllocation.from_dict(
                dict(run.payload["allocation"]))
            worktree = Path(allocation.worktree_path)
            if worktree.is_dir():
                manager = self._worktree_manager(allocation.repository_root)
                # Never remove a path outside the manager's allocation root
                # (a stale/tampered allocation payload must not aim git
                # worktree remove anywhere else). Managers without the
                # attribute (test doubles) skip cleanup entirely.
                if worktree.resolve().parent == getattr(
                        manager, "allocation_root", None):
                    manager.cleanup(allocation, force=True, evidence=self.graph)
                    self._event(run_id, "worktree.cleaned", {
                        "path": str(worktree), "reason": "merge_finalized"})
        except Exception:
            traceback.print_exc()
        self._reclaim_prepared_remote_ancestor_safely(
            run, reason="merge_finalized")

    def _finalize_native_delivery(self, mission_id: str, *, receipt: Node | None, closed: bool = False) -> bool:
        from .storage.delivery_settlement import finalize
        settled = finalize(self.graph, mission_id, receipt=receipt, closed=closed)
        if settled is None:
            return False
        result, run_id = settled
        self._run_effects(result)
        if closed:
            self._cleanup_cancelled_worktree(mission_id)
        else:
            idea_settlement.queue_follow_up(self, mission_id)
            self._cleanup_merged_worktree(run_id)
        return True

    def _finalize_closed_pull_request(
        self, mission_id: str, *, receipt: Node | None = None,
    ) -> bool:
        """Settle an exact delivered PR observed closed without merging."""
        return self._finalize_native_delivery(mission_id, receipt=receipt, closed=True)

    def _closed_pull_request_result(
        self, mission_id: str, run_id: str,
    ) -> dict | None:
        """Return the stable public result for an already-settled delivery."""
        receipt = self._receipt_for(run_id, "pull_request_closed")
        if receipt is None or receipt.payload.get("merged") is not False:
            return None
        row = self._mission_row(mission_id)
        finalized = row["state"] == "CANCELLED" or (
            self._finalize_closed_pull_request(mission_id, receipt=receipt)
        )
        return {
            "merged": False,
            "observed": True,
            "reason": "observed_closed",
            "pull_request_state": "CLOSED",
            "receipt_id": receipt.id,
            "finalized": finalized,
            "read_only": True,
        }

    def _closed_pull_request_short_circuit(
        self, mission_id: str, run: Node, pr: Node,
        record: PullRequestRecord, remote, *, delegated_by: str,
        stage: str,
    ) -> dict | None:
        """Settle one exact closed-unmerged observation before merge work."""
        observe = getattr(remote, "observe_pull_request_completion", None)
        if observe is None:
            return None
        try:
            observed = observe(record)
        except Exception as exc:
            deferred = self.delivery._defer_github(
                mission_id, run, exc, stage=stage,
                delegated_by=delegated_by)
            if deferred is not None:
                return {
                    "merged": False,
                    "reason": "github.graphql_quota_exhausted",
                    "blocker": "github_quota",
                    **deferred,
                }
            # An inconclusive auxiliary read must not replace the existing
            # exact-head reconciliation path. Its own authenticated reads
            # still fail closed where they already did.
            return None
        if observed.outcome is not PullRequestOutcome.CLOSED_UNMERGED:
            return None
        receipt = self._record_closed_observation(run, pr, record, repository=observed.repository,
            number=observed.number, head_commit=observed.reviewed_head, closed_at=observed.closed_at, merged_at=observed.merged_at)
        if receipt.payload.get("effect") == "merge":
            self._finalize_merged(mission_id, receipt=receipt)
            return {"merged": True, "observed": True, "reason": "already_merged", "read_only": True}
        finalized = self._finalize_closed_pull_request(
            mission_id, receipt=receipt)
        return {
            "merged": False,
            "observed": True,
            "reason": "observed_closed",
            "pull_request_state": "CLOSED",
            "receipt_id": receipt.id,
            "finalized": finalized,
            "read_only": True,
        }

    #: Human-gated draft PRs (non-covered repos) re-notify at these ages —
    #: the entry push fires exactly once, and a draft that waits days used
    #: to wait silently.
    _DRAFT_AGING_THRESHOLDS = ((86400, "24h"), (259200, "72h"), (604800, "7d"))

    def nudge_draft_aging(self, mission_id: str) -> None:
        """Threshold re-notification for an unmerged, human-gated draft PR.

        Exactly-once per threshold: the notifier's state-notification
        receipt is keyed on (mission, channel, state, transition), and each
        threshold gets its own transition token. Grant-covered repos are
        auto-merge territory — aging does not apply.
        """
        row = self._mission_row(mission_id)
        if row["state"] != "DRAFT_READY" or not row["run_id"]:
            return
        if self._receipt_for(row["run_id"], "merge") is not None:
            return
        mission = self.graph.require(mission_id)
        slug = (mission.payload.get("repository") or {}).get("slug")
        if self.merge_grants.automatic(slug) is not None:
            return
        age = wait_age_seconds(row["updated_at"])
        if age is None:
            return
        label = None
        for threshold, name in self._DRAFT_AGING_THRESHOLDS:
            if age >= threshold:
                label = name
        if label is None:
            return
        goal = str(mission.payload.get("goal") or mission_id)
        notification = {
            "title": f"Draft PR waiting {label}: {goal}"[:120],
            "body": (f"{goal}\nDelivered {label}+ ago and still unmerged — "
                     "review or supersede it."),
            "mission": mission_id, "state": "DRAFT_READY",
            "transition": f"aging-{label}",
        }
        from .storage.database import skip_when_busy
        from .storage.notification_warnings import notify
        # A background tick: a busy commit-order lock retries next tick.
        with skip_when_busy():
            notify(self.notifier, mission, {**notification, 'event_class': 'draft_aging'})

    def _repository_authority(self, repository: dict | str) -> str:
        """Verified operational authority used by merge locking.

        Resolves through the same canonical identity authority as admission
        and dispatch, so one mutex is granted per verified repository
        identity, never merely because two payloads agree on an unverified
        ``repository.slug`` field.
        """
        return self._repository_dispatch_identity(repository)

    def _canonical_repository_identity(
        self, repository: dict | str,
    ) -> str:
        root = (
            str(repository.get("root") or "")
            if isinstance(repository, dict) else str(repository or "")
        )
        identity_version = repository_identity_version(
            root, self._repository_alias_map_path)
        key = (root, identity_version)
        cached = self._repository_identity_cache.get(key)
        if cached is not None:
            return cached
        identity = resolve_repository_identity(
            root, alias_map_path=self._repository_alias_map_path)
        self._repository_identity_cache = {
            existing_key: value
            for existing_key, value in self._repository_identity_cache.items()
            if existing_key[1][0] == identity_version[0]
        }
        self._repository_identity_cache[key] = identity
        return identity

    def _repository_dispatch_identity(
        self, repository: dict | str,
    ) -> str:
        """Total ordering key; malformed configuration is admitted nowhere."""
        try:
            return self._canonical_repository_identity(repository)
        except RepositoryIdentityError as exc:
            root = (
                str(repository.get("root") or "")
                if isinstance(repository, dict) else str(repository or "")
            )
            return f"!refused:{exc.code}:{root}"

    def _repo_merge_lock(self, repository: dict | str) -> "landing.LandingMutex":
        """One mutex per verified repository identity — cross-process.

        LandingMutex layers the per-repo flock under the process-local
        RLock, so every landing writer (this service, a second in-process
        CLI service, the deployer's drift re-record, fastlane operator
        verbs, interactive mergepr) excludes every other. Cross-process
        contention surfaces through the existing merge_busy return."""
        key = self._repository_authority(repository)
        with self._merge_locks_guard:
            lock = self._merge_locks.get(key)
            if lock is None:
                lock = self._merge_locks[key] = landing.LandingMutex(
                    key, self.state_root, owner={"kind": "mission"})
            return lock

    def merge_delivered(self, mission_id: str, *, delegated_by: str,
                        wait: bool = True, automatic: bool = False,
                        fresh_composition_check: bool = False,
                        goal_delegation: Mapping[str, object] | None = None) -> dict:
        """Merge a DRAFT_READY mission's PR, bound to the exact reviewed head.
        Conflicts or failures raise a Decision instead of guessing.

        Same-repo merges serialize under a per-repo mutex so a racing loser
        composes against the winner's base instead of burning one of its two
        lifetime redelivery attempts. wait=False (pipeline/Driver callers)
        returns {"reason": "merge_busy"} instead of stalling behind a rival's
        canonical gate; operator/HTTP callers block. State is RE-CHECKED
        after the lock is held: a supersession that landed during a long
        wait must not be overridden by a stale merge.
        """
        from .brain_maintenance import require_landing
        require_landing(self, mission_id, goal_delegation, delegated_by=delegated_by,
                        automatic=automatic, fresh_composition_check=fresh_composition_check)
        row = self._mission_row(mission_id)
        # Durable delivery outcomes outrank the state gate. Both close-outs
        # leave the mission terminal, but the public merge path remains
        # idempotent for the exact run which recorded them.
        if row["run_id"]:
            if self._receipt_for(row["run_id"], "merge") is not None:
                return {"merged": True, "reason": "already_merged"}
            closed = self._closed_pull_request_result(
                mission_id, row["run_id"])
            if closed is not None:
                return closed
        if row["state"] != "DRAFT_READY":
            raise ServiceError("merge.state_invalid", row["state"])
        mission = self.graph.require(mission_id)
        lane = MissionService._recorded_lane(self, mission_id, payload=mission.payload)
        if (automatic and not workflow_profiles_mod.lane_profile(
                lane).allows_automatic_merge):
            return {"merged": False, "reason": "high_assurance_manual_merge_required"}
        routed = recompose_recovery.route_manual(
            self, row, fresh_composition_check, delegated_by)
        if routed is not None:
            return routed
        from .storage.delivery_request import merge
        return merge(self, row, delegated_by=delegated_by, automatic=automatic, wait=wait,
                     goal_delegation=goal_delegation)

    def _brokered_merge(self, remote, record, run, mission_id, *, expected_base=None,
                        automatic=False, delegated_by=None):
        # An automatic merge is approved by the current merge grant; an
        # explicit one by the owner delegation require_landing accepted.
        delegated_by = None if automatic else delegated_by
        receipt = brokered_merge_exact_head(
            remote, record, broker=self.access_broker, mission_id=mission_id,
            run_id=run.id, merge_grants=self.merge_grants,
            reviewed_candidate_digest=(MissionService._approved_review_digest(self, run.id)
                                       or content_digest({"head_commit": record.head_commit})),
            expected_base=expected_base, delegated_by=delegated_by,
            reviewed_head=record.head_commit)
        outcome = {"status": receipt.status, "code": receipt.code, "grant_id": receipt.grant_id}
        node = self.graph.put_node("Receipt", {
            "effect": "merge_access_outcome", "run": run.id, **outcome}, {"creator": "agentos"})
        self.graph.put_edge(node.id, run.id, "receipt_of")
        result = {**dict(receipt.result or {}), "merged": receipt.ok,
                  "reason": (receipt.result or {}).get("reason", receipt.code),
                  "access_receipt": outcome}
        if not receipt.ok and receipt.code.startswith("access."):
            # A refused or unsettled merge is the Build's blocker, not a
            # silent DRAFT_READY.
            result["blocker"] = "access_broker"
            self._set_blocked(mission_id, f"merge blocked: {DeliveryError(receipt.code, receipt.error_detail)}")
        return result

    def _merge_delivered_locked(self, mission_id: str, row: dict, *,
                                delegated_by: str,
                                automatic: bool = False,
                                fresh_composition_check: bool = False) -> dict:
        from .storage.database import StorageError
        raise StorageError("storage.native_delivery_execution_unavailable")

    def _record_prospective_merge_gate(self, run, pr, evidence):
        from .storage.delivery_gates import record
        return record(self.graph, run.id, pr, evidence)

    def _prior_blocked_composition(self, run, pr, inputs):
        from .storage.delivery_gates import prior_blocked
        return prior_blocked(self.graph, run.id, pr, inputs)

    def _should_raise_merge_blockage(self, pr_url: str) -> bool:
        """Whether to open a new auto-merge-blocked Decision for this PR.

        ``cards.reraise_blocked`` default is OFF: any prior Decision for the
        same PR (open or answered) suppresses a re-raise. When ON, only an
        still-open card suppresses a duplicate.
        """
        from .storage.delivery_gates import should_offer
        from .storage.ideas import require_complete
        with self.graph.transaction() as tx:
            require_complete(tx)
            return should_offer(tx, pr_url, reraise=policy_mod.get_bool("cards.reraise_blocked"))

    def _record_merge_blockage(
        self, mission_id: str, run: Node, pr: Node, record: PullRequestRecord,
        result: dict, delegated_by: str, *, create_receipt: bool = True,
    ) -> dict:
        """Persist operational composition failures and raise one Decision."""
        details = result.get("evidence") or {}
        command = _render_gate_command(details)
        evidence = None
        if create_receipt:
            evidence = {
                "effect": "prospective_merge_gate", "run": run.id,
                "url": record.url, "delegated_by": delegated_by,
                **({"command": details.get("command")}
                   if "command" in details else {}),
                "disposition": result.get("reason"),
                "output": str(result.get("detail") or "")[-2000:],
                **({"reviewed_head": details["reviewed_head"]}
                   if "reviewed_head" in details else {}),
                **({"new_base": details["new_base"]}
                   if "new_base" in details else {}),
                **({"fingerprint": details["fingerprint"]}
                   if "fingerprint" in details else {}),
            }
            # Mechanical-redelivery callers stamp reviewed_head/new_base/
            # fingerprint onto ``details`` to opt into idempotent blockage
            # recording — a repeat call carrying the same fingerprint for
            # the same identity writes nothing new. Other callers of this
            # method (composition-gate blockage, textual-conflict
            # blockage) don't stamp those fields and are unaffected.
        diagnostic = str(details.get("output") or result.get("detail") or "")
        why = ("canonical composition gate blocked auto-merge: "
               f"{result.get('reason')}; command: {command}"
               + (f"; evidence: {diagnostic[:800]}" if diagnostic else ""))
        payload = {"title": f"Auto-merge blocked: {record.url}",
                   "why_now": why, "options": ["acknowledge"],
                   "default": "PR stays open and unmerged",
                   "consequence_if_ignored": "the batch continues; this PR waits",
                   **self._blockage_fields(mission_id, pr, result.get("blocker"), result)}
        from .storage.delivery_gates import blockage
        decision = blockage(self.graph, mission_id, run, pr, record, evidence=evidence,
                            card_payload=payload, reraise=policy_mod.get_bool("cards.reraise_blocked"))
        if decision is not None:
            self.notifier.notify(decision)
        if blocked := delivery_cards.gate_blocked_reason(result):
            self._set_blocked(mission_id, blocked)
        return result

    def _record_recompose_blockage(
        self, mission_id: str, run: Node, pr: Node, record: PullRequestRecord,
        gate: dict, delegated_by: str,
    ) -> dict:
        """Park a guarded-lane mission whose recompose-and-reverify stayed red.

        Both prospective_merge_gate attempt Receipts (the first check and the
        one recompose retry) are already recorded by the caller; this only
        transitions the mission out of DRAFT_READY and raises the operator
        Decision naming what stayed red — merge_exact_head is never reached.
        """
        command = gate.get("verification_command")
        disposition = gate.get("disposition")
        base = gate.get("base")
        if command:
            why = (
                "guarded-lane recompose-and-reverify stayed red after one "
                f"retry: verification command {' '.join(str(c) for c in command)!r} "
                f"exited {gate.get('verification_exit_code')} against base {base}"
            )
        else:
            why = (
                "guarded-lane recompose-and-reverify stayed red after one "
                f"retry: {disposition} against base {base}"
            )
        detail = {
                "disposition": disposition,
                "verification_command": command,
                "verification_exit_code": gate.get("verification_exit_code"),
                "base": base,
                # Tolerant reads: stub remotes and historical Receipts
                # predating this field simply carry None, never a KeyError.
                "verification_stdout_tail": gate.get("verification_stdout_tail"),
                "verification_stderr_tail": gate.get("verification_stderr_tail"),
            }
        payload = {"title": f"Auto-merge blocked: {record.url}",
                 "why_now": why, "options": ["acknowledge"],
                 "default": "mission parked in RECOMPOSE_BLOCKED",
                 "consequence_if_ignored":
                     "the mission stays parked until manually retried or cancelled",
                 **self._blockage_fields(
                     mission_id, pr, "recompose_reverify_failed",
                     {"evidence": gate, "reason": disposition})}
        result = {"merged": False, "reason": disposition,
                  "blocker": "recompose_reverify", "evidence": gate}
        from .storage.delivery_recompose import record as record_recompose
        record_recompose(self, mission_id, run, pr, record, gate, why=why, detail=detail, card_payload=payload)
        return result

    def _mission_goal_line(self, mission_id: str | None, mission: Node | None = None) -> str | None:
        """The mission's goal one-liner, for cards read cold. None when the
        mission is unreachable — an absent goal is never invented."""
        if not mission_id:
            return None
        if mission is None or mission.id != mission_id:
            try:
                mission = self.graph.require(mission_id)
            except Exception:
                return None
        goal = " ".join(str((mission.payload or {}).get("goal") or "").split())
        if not goal:
            return None
        return goal if len(goal) <= 240 else goal[:239] + "…"

    def _merge_receipt_detail(self, pr: Node) -> dict:
        """Recover why a merge was blocked from the receipts hanging off the
        PullRequest — the durable record when the Decision payload predates
        the structured fields."""
        found = {"conflicts": [], "gate_command": None, "diagnostic": None,
                 "blocker": None}
        for _, receipt in self.graph.neighbors(
                pr.id, edge_type="receipt_of", direction="in"):
            payload = receipt.payload or {}
            if payload.get("effect") not in (
                "prospective_merge_gate", "merge_reconciliation",
            ):
                continue
            conflicts = [str(path) for path in (payload.get("conflicts") or [])]
            if conflicts:
                found["conflicts"] = conflicts
                found["blocker"] = found["blocker"] or "textual_conflicts"
            gate = payload.get("canonical_gate") or {}
            if gate and (gate.get("exit_code") or
                         gate.get("disposition") not in (None, "green")):
                found["blocker"] = found["blocker"] or "canonical_gate"
                found["gate_command"] = _render_gate_command(gate)
                found["diagnostic"] = str(gate.get("output") or "")[:2000] or None
            if payload.get("effect") == "prospective_merge_gate" \
                    and payload.get("disposition") not in (None, "green"):
                found["blocker"] = found["blocker"] or "composition_gate"
                if found["gate_command"] is None:
                    found["gate_command"] = _render_gate_command(payload)
                found["diagnostic"] = found["diagnostic"] or (
                    str(payload.get("output") or "")[:2000] or None)
        return found

    def _blockage_fields(
        self, mission_id: str | None, pr: Node, blocker, result: dict,
    ) -> dict:
        """Structured detail stamped onto an auto-merge-blocked Decision at
        creation, so no surface has to parse the prose to explain the card."""
        details = result.get("evidence") or {}
        conflicts = [str(path) for path in
                     (result.get("conflicts") or details.get("conflicts") or [])]
        diagnostic = str(details.get("output") or result.get("detail") or "")
        gate_command = _render_gate_command(details)
        if not conflicts or not diagnostic:
            recovered = self._merge_receipt_detail(pr)
            conflicts = conflicts or recovered["conflicts"]
            diagnostic = diagnostic or (recovered["diagnostic"] or "")
        try:
            pr_number = int(pr.payload["number"])
        except Exception:
            pr_number = None
        return {
            "kind": "auto_merge_blocked",
            "pr_url": str(pr.payload.get("url") or "") or None,
            "pr_number": pr_number,
            "repository": str(pr.payload.get("repository") or "") or None,
            "blocker": str(blocker) if blocker else None,
            "conflicts": conflicts,
            "gate_command": gate_command,
            "diagnostic": _protected_host_diagnostic(self.graph, pr, details, diagnostic)[:2000] or None,
            "mission_goal": self._mission_goal_line(mission_id),
        }

    def _reconcile_conflicting(
        self, run: Node, pr: Node, record, remote, *, delegated_by: str,
        canonical_argv: list[str], automatic: bool = False,
    ) -> dict:
        """Conflicts use the same lease-bound mechanical redelivery path."""
        mission_id = self._mission_for_run(run.id)
        if mission_id is None:
            return {"merged": False, "reason": "mission_missing",
                    "blocker": "mechanical_redelivery"}
        try:
            live = remote.observe_pull_request(record)
        except Exception:
            live = {}
        return self._mechanical_redelivery(
            mission_id, run, pr, record, remote,
            delegated_by=delegated_by,
            trigger={"source": "prospective_merge_gate",
                     "mergeable": live.get("mergeable"),
                     "merge_state_status": live.get("merge_state_status")},
            canonical_argv=canonical_argv, automatic=automatic)

    @staticmethod
    def _gh_ready(remote, record, *, sleep=time.sleep) -> None:
        # A draft PR cannot merge; make it ready first (idempotent). A GitHub
        # 5xx answer is repeated briefly; any other failure stays as before.
        for pause in (*_GH_READY_PAUSES, None):
            try:
                remote._gh(["pr", "ready", str(record.number),
                            "--repo", record.repository])
                return
            except DeliveryError as exc:
                detail = exc.detail if isinstance(exc.detail, dict) else {}
                if (pause is None or exc.code != "gh.command_failed"
                        or re.search(r"\bHTTP 5\d\d\b", str(detail.get("stderr") or "")) is None):
                    raise
                sleep(pause)

    def queue_idea(
        self, text: str, repo_root: str, actor: str,
        tags: list[str] | None = None, *, import_digest: str | None = None,
        work_revision: dict | None = None, requirements: list | None = None,
    ) -> dict:
        return self.idea_queue.queue(
            text, repo_root, actor, tags, import_digest=import_digest,
            work_revision=work_revision, requirements=requirements)

    def defer_requirements(self, idea_id: str, ids: list[str], reason: str, *, actor: str) -> dict:
        from .storage.ideas import defer_requirements
        result = defer_requirements(self.graph, idea_id, ids, reason, actor)
        if result.get("retired"):
            self._close_project(idea_id)
        return result

    def queue_project(self, **options) -> dict:
        return project_plan.queue_project(self, **options)

    def project_progress(self, project_id: str) -> dict:
        return project_plan.progress(self, project_id)

    def _close_project(self, idea_id: str) -> None:
        try:
            project_plan.close_parent(self, idea_id)
        except ServiceError:
            return
        except Exception:
            # Project close-out must never disrupt the child's own close-out.
            traceback.print_exc()

    def queued_ideas(self) -> list[dict]:
        return self.idea_queue.queued()

    def raw_queued_ideas(self) -> list[dict]:
        return self.idea_queue.raw_queued()

    def idea_lifecycle(self, idea_id: str) -> tuple[Node, Node, set[str]]:
        return self.idea_queue.lifecycle(idea_id)

    def append_idea_revision(
        self, idea_id: str, *, expected_digest: str, payload: dict,
        actor: str = "brian", operation: str = "save",
        provenance: dict | None = None,
    ) -> tuple[Node, Node]:
        return self.idea_queue.append_revision(
            idea_id, expected_digest=expected_digest, payload=payload, actor=actor,
            operation=operation, provenance=provenance)

    def active_idea_planning_job(self, idea_id: str) -> dict | None:
        return self.idea_queue.active_planning_job(idea_id)

    def assert_idea_plannable(self, idea_id: str) -> Node:
        return self.idea_queue.assert_plannable(idea_id)

    def retire_idea(
        self, idea_id: str, reason: str, *, actor: str = "agent",
        planning_job_id: str | None = None,
        evidence: list | None = None,
        authority_sha: str | None = None,
    ) -> dict:
        from .storage.ideas import retire
        retired = retire(self.graph, idea_id, reason, actor=actor, planning_job_id=planning_job_id,
                         evidence=evidence, authority_sha=authority_sha)
        self._close_project(idea_id)
        return retired

    def plan_queued_idea(
        self, idea_id: str, engine: str, *, actor: str = "brian",
        stream_path: Path | None = None,
        role: str | None = None,
        planning_job_id: str | None = None,
        execution_engine: str | None = None,
        review_engine: str | None = None,
        managed_planning_source: bool = False,
        refresh_planning_snapshot: bool = False,
        planning_goal: str = "",
    ) -> dict:
        from .storage.queued_planning import run
        return run(self, idea_id, engine, actor=actor, stream_path=stream_path, role=role,
            planning_job_id=planning_job_id, execution_engine=execution_engine, review_engine=review_engine,
            managed_planning_source=managed_planning_source, refresh_planning_snapshot=refresh_planning_snapshot,
            planning_goal=planning_goal)

    def new_idea(
        self, *, idea_text: str, repo_root: str, engine: str = "codex",
        actor: str = "brian", stream_path: Path | None = None,
        role: str | None = None,
        planning_job_id: str | None = None,
        execution_engine: str | None = None,
        review_engine: str | None = None,
    ) -> dict:
        resolve_role(role, phase="execution")
        self.check_engine_mix(engine=engine, execution_engine=execution_engine,
                              review_engine=review_engine)
        planner = Planner(self.graph, self.transports, execution_engines=self._planning_execution_engines(execution_engine),
                          quota_fallback=self._planning_quota_fallback)
        view = planner.start(
            idea_text=idea_text, repo_root=repo_root, engine=engine,
            actor=actor, stream_path=stream_path,
            role=role,
            planning_job_id=planning_job_id,
            execution_engine=execution_engine,
            review_engine=review_engine,
        )
        self._absorb_planner_view(view)
        return view

    def submit_spec(
        self, *, spec: dict, repo_root: str, actor: str = "brian",
        role: str | None = None,
        execution_engine: str | None = None,
        review_engine: str | None = None,
        origin_idea: str | None = None,
    ) -> dict:
        """Owner-authored complete spec straight to SPEC_READY.

        No Oracle turn is spent; validation, repository observation,
        digest binding, and the approval Decision are identical to the
        planned path (Planner.import_spec reuses _advance).
        """
        resolve_role(role, phase="execution")
        self.check_engine_mix(
            engine="codex", execution_engine=execution_engine,
            review_engine=review_engine)
        planner = Planner(
            self.graph, self.transports,
            execution_engines=self._planning_execution_engines(
                execution_engine))
        if origin_idea is None:
            view = planner.import_spec(
                spec=spec, repo_root=repo_root, actor=actor, role=role,
                execution_engine=execution_engine,
                review_engine=review_engine,
            )
        else:
            if not isinstance(origin_idea, str) or not origin_idea.strip():
                raise ServiceError("origin_idea.invalid")
            # Validation, claim (the Conversation -> Idea edge), Mission and
            # approval Decision are one write transaction. BEGIN IMMEDIATE
            # serializes independent submitters, while rollback guarantees a
            # rejected or incomplete submission leaves no graph residue.
            with self.graph.transaction():
                try:
                    root, revision, lifecycle_ids = self.idea_lifecycle(
                        origin_idea)
                except ServiceError as exc:
                    aliases = {
                        "idea.not_found": "origin_idea.not_found",
                        "idea.wrong_type": "origin_idea.wrong_type",
                    }
                    if exc.code in aliases:
                        raise ServiceError(
                            aliases[exc.code], exc.detail) from None
                    raise
                if revision.payload.get("status") == "retired":
                    raise ServiceError("origin_idea.retired", origin_idea)
                if revision.payload.get("status") != "queued":
                    raise ServiceError(
                        "origin_idea.not_queued", origin_idea)
                if (self.idea_queue.has_active_planning_job(lifecycle_ids)
                        or self.idea_queue.has_live_mission_claim(lifecycle_ids)):
                    raise ServiceError(
                        "origin_idea.already_claimed", origin_idea)
                binding = {
                    "work_id": f"idea-{root.id}",
                    "revision_id": revision.id,
                    "revision_digest": revision.digest,
                }
                view = planner.import_spec(
                    spec=spec, repo_root=repo_root, actor=actor, role=role,
                    execution_engine=execution_engine,
                    review_engine=review_engine,
                    origin_idea=revision, work_binding=binding,
                )
        self._absorb_planner_view(view)
        return view

    def role_presets(self) -> list[dict[str, str]]:
        """Configured presets for read-only client discovery."""
        return list_role_presets()

    @staticmethod
    def _newest_quota_rows(*tables: dict) -> dict[str, dict]:
        """Merge typed sources without letting late, older evidence win."""
        merged: dict[str, dict] = {}
        for table in tables:
            for engine, value in dict(table or {}).items():
                row = dict(value or {})
                try:
                    order = float(row.get("observed_at"))
                except (TypeError, ValueError):
                    order = float("-inf")
                current = merged.get(str(engine))
                try:
                    current_order = (
                        float(current.get("observed_at"))
                        if current else float("-inf"))
                except (TypeError, ValueError):
                    current_order = float("-inf")
                if current is None or order >= current_order:
                    merged[str(engine)] = row
        return merged

    def _planning_execution_engines(self, explicit: str | None = None) -> set[str]:
        capabilities = self.engine_capabilities()
        choices = {name for name in self.engines if name == explicit or capabilities[name]["eligibility"]["automatic_routing"]}
        if not choices:
            raise ServiceError("routing.auto_engine_unavailable")
        from .routing_ledger import EngineChoices
        return EngineChoices(choices, {name: f"engine-unavailable:{capabilities[name]['reason_code']}"
                                       for name in set(self.engines) - choices})

    def _planning_quota_fallback(
        self, engine: str, error: Exception, attempted: tuple[str, ...], *,
        may_substitute: bool,
    ) -> dict | None:
        """Substitute a planning engine once after a provider quota refusal.

        Non-quota failures return None and propagate unchanged. A quota
        refusal is recorded through the execution quota lineage, then the
        next eligible planning engine (the capability table's planning,
        selectable, and automatic-routing bits; configured subscription
        transports only) is returned in engine-id order. With no substitute
        left the typed ``oracle.quota_exhausted`` error names the reset time.
        """
        observation = turn_failure_quota(error, engine)
        if observation is None:
            return None
        self._record_quota_observation(observation)
        reset_at = datetime.fromtimestamp(
            float(observation["cooldown_until"]), timezone.utc,
        ).isoformat(timespec="minutes")
        limit = {"usage_exhausted": "usage limit",
                 "quota_exhausted": "quota limit"}.get(
                     str(observation["family"]), "rate limit")
        detail = {"limited_engine": engine, "family": observation["family"],
                  "reset_at": reset_at, "attempted": list(attempted)}
        capabilities = self.engine_capabilities() if may_substitute else {}
        eligible = sorted(
            name for name in self.transports
            if name not in attempted and all(
                (capabilities.get(name) or {}).get("eligibility", {}).get(flag)
                for flag in ("selectable", "planning", "automatic_routing")))
        if not eligible:
            raise OracleError("oracle.quota_exhausted", {
                **detail, "reason": f"{engine} {limit} until {reset_at}; "
                "no eligible planning engine remains"})
        return {**detail, "requested_engine": attempted[0],
                "engine": eligible[0],
                "reason": f"{engine} {limit} until {reset_at}; "
                          f"planned with {eligible[0]}"}

    def _reroute_replacement(
        self, payload: dict, blocked_engine: str, *,
        capabilities: dict[str, dict] | None = None,
    ) -> str | None:
        """First reroute candidate on a provider allowance, or None."""
        allowed, _ = self._reroute_candidates(
            payload, blocked_engine, capabilities=capabilities)
        return allowed[0] if allowed else None

    def _reroute_candidates(
        self, payload: dict, blocked_engine: str, *,
        capabilities: dict[str, dict] | None = None,
    ) -> tuple[list[str], list[dict]]:
        """Ready execution engines split into allowed ids and withheld entries.

        The capability table's ``automatic_routing`` bit is the unified
        health + configuration authority used by planning and review routing.
        Reroute takes that ready set in the same deterministic engine-id order
        exposed by the mixer, then removes the blocked engine and an
        explicitly bound reviewer that would violate executor/reviewer
        separation. An engine billed per use or of unknown cost is withheld:
        a reroute never moves work onto a route that needs consent.
        """
        table = capabilities if capabilities is not None else self.engine_capabilities()
        mix = mission_engine_mix(payload)
        explicit_reviewer = (
            str(mix.get("review") or "")
            if mix.get("review_mode") == "explicit" else ""
        )
        eligible = sorted(
            engine for engine in self.engines
            if engine != blocked_engine
            and engine != explicit_reviewer
            and bool((table.get(engine) or {}).get(
                "eligibility", {}).get("automatic_routing"))
        )
        return split_by_consent(eligible)

    def engine_capabilities(self, *, now: float | None = None) -> dict[str, dict]:
        """One capability derivation shared by runtime engine consumers."""
        engines = getattr(self, "engines", {})
        configured = set(engines) | set(getattr(self, "transports", {}))
        inventory = getattr(self, "engine_inventory", frozenset(configured))
        if not getattr(self, "_engine_inventory_explicit", False):
            inventory = frozenset(set(inventory) | configured)
        disabled = getattr(self, "disabled_engines", frozenset())
        observed_at = getattr(self, "engine_inventory_observed_at", time.time())
        graph = getattr(self, "graph", None)
        graph = graph if isinstance(graph, ProjectGraph) else None
        quota = self._newest_quota_rows(
            cached_quota_table(graph) if graph is not None else {},
            getattr(self, "_engine_quota_injected", {}),
        )
        self._engine_quota_observations = quota
        return build_engine_capability_table(
            configured_engines=configured,
            discovered_engines=inventory,
            disabled_engines=disabled,
            startup_observed_at=observed_at,
            auth_observations=cached_auth_table(graph, now=now),
            canary_observations=(
                cached_canary_table(graph, now=now) if graph is not None else {}),
            quota_observations=quota,
            planning_schema_observations=(
                cached_planning_schema_table(graph) if graph is not None else {}),
            graph_observations_available=graph is not None,
            now=now,
            remote_only_states=(
                remote_only_states(engines, self.state_root, graph)
                if any(map(is_remote_only, engines.values())) else None),
        )

    def engine_mix_options(self) -> dict[str, object]:
        """What this host can actually put in each phase of the mixer.

        Read-only discovery so the cockpit offers only workable selections
        instead of a fixed list that fails at submit time.
        """
        capabilities = self.engine_capabilities()
        selectable = {
            engine for engine, row in capabilities.items()
            if row["eligibility"]["selectable"]
        }
        planning_eligible = {
            engine for engine, row in capabilities.items()
            if row["eligibility"]["planning"]
        }
        oracle = sorted(set(self.transports) & selectable & planning_eligible)
        review = sorted(
            engine for engine in self.transports
            if engine in selectable and
            engine not in REVIEW_INELIGIBLE_ENGINES)
        return {
            "planning": oracle,
            "execution": sorted(set(self.engines) & selectable),
            "review": review,
            "review_ineligible": list(REVIEW_INELIGIBLE_ENGINES),
            "containment": {
                engine: engine_claim(engine)["summary"]
                for engine in sorted(set(oracle) | set(self.engines))
            },
        }

    def check_engine_mix(
        self, *, engine: str, execution_engine: str | None = None,
        review_engine: str | None = None,
    ) -> dict[str, str]:
        """Validate a requested mix against this host, before any Oracle turn."""
        request = engine_mix_request(
            planning=engine, execution=execution_engine, review=review_engine)
        capabilities = self.engine_capabilities()
        selectable = {
            name for name, row in capabilities.items()
            if row["eligibility"]["selectable"]
        }
        planning_ineligible = {
            name for name, row in capabilities.items()
            if not row["eligibility"]["planning"]
        }
        check_engine_mix_request(
            request, oracle_engines=set(self.transports) & selectable,
            execution_engines=set(self.engines) & selectable,
            reviewer_engines={
                name for name in self.transports
                if name in selectable and
                name not in REVIEW_INELIGIBLE_ENGINES},
            planning_ineligible_engines=planning_ineligible)
        return request

    def reply(
        self, *, conversation_id: str, message: str,
        actor: str = "brian", stream_path: Path | None = None,
        planning_job_id: str | None = None,
        amendments: dict | None = None, expected_conversation_id: str | None = None,
    ) -> dict:
        if amendments is not None or expected_conversation_id is not None:
            from .planning_amendments import reply
            return reply(self, conversation_id=conversation_id, message=message, actor=actor,
                amendments=amendments, expected_conversation_id=expected_conversation_id, planning_job_id=planning_job_id)
        conversation = self.graph.head_of(conversation_id)
        if not isinstance(conversation.payload.get("planning_snapshot"), dict):
            root = (conversation.payload.get("repository") or {}).get("root")
            if root:
                from .repositories import RepositoryRegistry
                RepositoryRegistry(self.state_root).observe_submission_base(
                    str(root))
        requested = (conversation.payload.get("engine_mix") or {}).get("execution")
        explicit = requested if requested and requested != AUTO else None
        planner = Planner(self.graph, self.transports, execution_engines=
                          self._planning_execution_engines(explicit))
        view = planner.reply(
            conversation_id=conversation_id, user_message=message,
            actor=actor, stream_path=stream_path,
            planning_job_id=planning_job_id,
            recovery_context=self._review_blocked_recovery_context(
                conversation_id),
        )
        self._absorb_planner_view(
            view, supersession_cause=_supersession_cause(message))
        return view

    def activity(self, *, limit: int = 25) -> list[dict]:
        """The observation deck: newest graph appends with attribution."""
        return [
            {
                "node_id": node.id,
                "type": node.type,
                "creator": node.provenance.get("creator"),
                "summary": _summarize(node),
                "created_at": node.created_at,
            }
            for node in self.graph.recent(limit=limit)
        ]

    def cockpit_activity(self, *, limit: int = 25) -> list[dict]:
        """Bounded recent product activity, excluding durable memory history."""
        from .storage.cockpit_reads import activity_nodes
        candidates = activity_nodes(self.graph, limit)
        candidates.sort(key=lambda node: node.id, reverse=True)
        return [
            {
                "node_id": node.id,
                "type": node.type,
                "creator": node.provenance.get("creator"),
                "summary": _summarize(node),
                "created_at": node.created_at,
            }
            for node in candidates[:limit]
        ]

    def run_stream(self, mission_id: str, *, limit: int = 40) -> list[str]:
        """Live tail of the executor's stream for a RUNNING/terminal mission."""
        from .streamview import remote_preview_events, tail_events
        row = self._mission_row(mission_id)
        if not row["run_id"]:
            return []
        run = self.graph.require(row["run_id"])
        run_dir = Path(str(run.payload['run_dir']))
        if run.payload.get('remote_run_dir') and row['state'] == 'RUNNING':
            return remote_preview_events(run_dir, engine=str(run.payload['engine']), limit=limit)
        stdout = _run_stdio_dir(run, run_dir) / "stdout"
        return tail_events(stdout, engine=str(run.payload.get("engine", "codex")),
                           limit=limit)

    def _absorb_planner_view(
        self, view: dict, *, supersession_cause: str | None = None,
    ) -> None:
        quota_observation = view.pop("quota_observation", None)
        if quota_observation is not None:
            self._record_quota_observation(quota_observation)
        conversation_root = self._conversation_root(view["conversation_id"])
        now = utc_now()
        from .planning_amendments import adoption_predecessor
        from .storage.database import StorageError
        from .storage.planning_reconciliation import ADOPTION_REFUSALS, roll_back_refused_adoption

        def adopt():
            try:
                return self.graph.absorb_planner_view(conversation_root, view, now)
            except StorageError as error:
                if str(error) in ADOPTION_REFUSALS:
                    roll_back_refused_adoption(self.graph, view, str(error), actor="agentos")
                raise
        prior = adopt()
        superseded_mission = adoption_predecessor(self.graph, view, prior)
        if superseded_mission:
            cursor = self._cursor(superseded_mission)
            respin_reason = {
                "tag": (supersession_cause
                        if supersession_cause in RESPIN_CAUSE_TAGS
                        else ("other" if supersession_cause
                              else "owner_pivot")),
                "note": (supersession_cause or
                         f"superseded by revised spec {view['mission_id']}"),
            }
            respin_cause, respin_note = self._normalize_respin_cause(respin_reason)
            if cursor.state in ("SPEC_READY", "FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED"):
                self._command(
                    superseded_mission, "CANCELLED", trigger="cancel",
                    cursor=cursor,
                    blocked=f"superseded by revised spec {view['mission_id']}",
                    detail=self._respin_detail(
                        view["mission_id"], respin_cause, respin_note),
                )
                self._withdraw_open_decisions(
                    superseded_mission,
                    reason=f"superseded by revised spec {view['mission_id']}",
                )
                self.graph.put_edge(
                    view["mission_id"], superseded_mission, "supersedes",
                    method=respin_cause)
            elif cursor.state == "DRAFT_READY":
                self.graph.put_edge(
                    view["mission_id"], superseded_mission, "supersedes",
                    method=respin_cause)
        if view.get("decision_id"):
            decision = self.graph.require(view["decision_id"])
            automatic = False
            try:
                mission = self.graph.require(view["mission_id"])
                evaluation = self.automatic_approval_evaluation(
                    mission, decision)
                if evaluation["eligible"]:
                    approved = self.approve(
                        mission_id=mission.id,
                        digest=str(decision.payload["mission_digest"]),
                        base_commit=str(decision.payload["base_commit"]),
                        approver=brain_delegation.AUTO_APPROVAL_ACTOR,
                        policy_checks=evaluation["checks"],
                    )
                    view.update(approved)
                    automatic = True
            except Exception:
                # Automatic approval is optional authority. Any observation,
                # evidence-write, or canonical transition failure leaves the
                # operator path intact and visible instead of blocking spec
                # creation itself.
                traceback.print_exc()
            if not automatic:
                answered = self.graph.neighbors(decision.id, edge_type="answers", direction="in")
                automatic = any(
                    answer.type == "Answer" and answer.payload.get("choice") == "approve"
                    and answer.payload.get("approver") == brain_delegation.AUTO_APPROVAL_ACTOR
                    for _, answer in answered)
                if automatic:
                    view.update(self.show(view["mission_id"]))
            if not automatic:
                self.notifier.notify(decision)

    def _withdraw_open_decisions(
        self, mission_id: str, *, reason: str,
        keep_kinds: frozenset = frozenset(),
    ) -> None:
        """Append-only withdrawal: unanswered decisions targeting the mission
        get an Answer recording why they no longer need the owner.

        ``keep_kinds`` names decision kinds a tidy-up must leave open — the
        recurring sweep's FAILED pass must not swallow the
        merged_head_mismatch settlement door it itself raises."""
        for _, decision in self.graph.neighbors(
                mission_id, edge_type="decides", direction="in"):
            if decision.type != "Decision":
                continue
            if decision.payload.get("kind") in keep_kinds:
                continue
            if self.graph.neighbors(decision.id, edge_type="answers", direction="in"):
                continue
            answer = self.graph.put_node(
                "Answer",
                {"choice": "withdrawn", "reason": reason, "approver": "agentos"},
                {"creator": "agentos"},
            )
            self.graph.put_edge(answer.id, decision.id, "answers")

    def _withdraw_advanced_pipeline_recovery_decisions(self, mission_id: str) -> None:
        """Withdraw an open pipeline_recovery Decision its episode outran.

        `_pipeline_recovery_episode` fingerprints one interrupted attempt as
        `run_id:state:resumed_count`. Once that fingerprint moves on (another
        state transition, another plain resume), the earlier Decision can
        never be legally answered again (`_answer_pipeline_recovery` raises
        `pipeline_recovery.episode_changed`) -- so it is withdrawn the same
        way `_withdraw_open_decisions` retires a superseded one, instead of
        sitting in Inbox as a permanently-unanswerable zombie.
        """
        from .storage.pipeline_choices import withdraw_advanced
        return withdraw_advanced(self.graph, mission_id, expected_epoch=self.registry.epoch)

    def retire_stale_recovery_decisions(self) -> int:
        """Withdraw fix-exhausted cards after their mission has moved on.

        The card is advice for RECOVERY_REQUIRED only. A successful external
        recovery can legitimately advance the mission without answering that
        old question; leaving it in Inbox is then actively misleading.
        """
        retired = 0
        candidates = self.graph.iter_type('Decision', kinds=['fix_exhausted_disposition'])
        for decision in candidates:
            if decision.payload.get("kind") != "fix_exhausted_disposition":
                continue
            if self.graph.neighbors(
                    decision.id, edge_type="answers", direction="in"):
                continue
            mission_id = str(decision.payload.get("mission_id") or "")
            if not mission_id:
                linked = [
                    node for _, node in self.graph.neighbors(
                        decision.id, edge_type="decides", direction="out")
                    if node.type == "Mission"
                ]
                mission_id = linked[-1].id if linked else ""
            row = self._maybe_mission_row(mission_id) if mission_id else None
            if row is not None and row["state"] != "RECOVERY_REQUIRED":
                self._withdraw_open_decisions(
                    mission_id,
                    reason=f"stale recovery card: mission is {row['state']}")
                retired += 1
        return retired

    def _review_blocked_recovery_context(
        self, conversation_id: str,
    ) -> str | None:
        """Corrective-replan context after a binding-review block.

        When this conversation chain's newest FAILED mission was blocked by
        the binding review and its candidate commit survives as recorded
        verification evidence, the successor spec should start from that
        candidate and scope changes to the findings — regenerating from
        scratch made each review round surface new defects in new places
        (the 2026-08-23 scorer saga ran eight rounds; the loop broke only
        when the operator hand-anchored the spec to the candidate).
        """
        try:
            root = self._conversation_root(conversation_id)
        except Exception:
            return None
        rows = self.graph.mission_rows(review_blocked=True, limit=25)
        for row in rows:
            try:
                if self._conversation_root(row["conversation_id"]) != root:
                    continue
            except Exception:
                continue
            head = None
            for _, node in self.graph.neighbors(
                    row["run_id"], edge_type="produced", direction="out"):
                candidate = str(node.payload.get("head_commit") or "")
                if node.type == "Evidence" and candidate:
                    head = candidate
            if not head:
                continue
            findings = str(row["blocked_reason"])[:2400]
            return (
                "Corrective-replan context (recorded by Agent OS, "
                "authoritative):\n"
                f"The prior mission {row['mission_id']} in this conversation "
                "FAILED because the binding review blocked its candidate on "
                "substantive findings, and that candidate survives as commit "
                f"{head} in the repository object store.\n"
                "Unless Brian's reply says otherwise, plan a MINIMAL-DELTA "
                "successor: record that commit in the spec as the executor's "
                "starting point (the executor checks out its content before "
                "changing anything), scope the change to exactly the review "
                "findings below, restate those findings in the success "
                "criteria, and do not regenerate work the review already "
                "accepted.\n"
                f"Review findings:\n{findings}")
        return None

    def _conversation_root(self, conversation_id: str) -> str:
        return self.graph.conversation_root(conversation_id)

    # -- approval ----------------------------------------------------------
    def approve(
        self, *, mission_id: str, digest: str, base_commit: str,
        approver: str = "brian", override_preflight: bool = False,
        preflight_override_reason: str | None = None,
        goal_delegation: Mapping[str, object] | None = None,
        policy_checks: Sequence[Mapping[str, object]] | None = None,
    ) -> dict:
        """Validate the stored contract, then use the established approval.

        This deliberately does not call the compiler. Historical approved
        Missions remain usable through the existing digest checks, while a
        Mission currently entering approval must already carry the exact
        contract that composition put inside its digest.
        """
        row = self._mission_row(mission_id)
        if row["state"] != "SPEC_READY":
            raise ServiceError("approve.state_invalid", row["state"])
        mission = self.graph.require(mission_id)
        try:
            resolve_execution_model(mission.payload.get("engine"),
                                    mission.payload.get("model"), allow_default=False)
        except RoutingPolicyError as exc:
            raise ServiceError("approve.claude_coding_model_invalid", str(exc)) from exc
        if (mission.payload.get("engine") == "claude"
                and isinstance(mission.payload.get("routing_decision"), dict)
                and mission.payload["routing_decision"].get("model") != mission.payload.get("model")):
            raise ServiceError("approve.claude_coding_model_invalid", "routing decision model mismatch")
        from .planning_consistency import require_approval
        require_approval(dict(mission.payload))
        problems = obligation_contract_problems(dict(mission.payload))
        from .protected_acceptance import require_suite
        require_suite(self,dict(mission.payload))
        if problems:
            raise ServiceError("approve.obligation_contract_invalid", {
                "problems": problems,
                "findings": obligation_preapproval_findings(
                    dict(mission.payload)),
            })
        return super().approve(
            mission_id=mission_id, digest=digest, base_commit=base_commit,
            approver=approver, override_preflight=override_preflight,
            preflight_override_reason=preflight_override_reason,
            goal_delegation=goal_delegation, policy_checks=policy_checks)

    @staticmethod
    def _validate_preflight_override_reason(
        override: bool, reason: str | None,
    ) -> str | None:
        """Overrides are exceptional human judgments, never an unlabeled bit."""
        if not override:
            return None
        if not isinstance(reason, str) or not reason.strip():
            raise ServiceError("approve.preflight_override_reason_required")
        if reason != reason.strip() or "\n" in reason or "\r" in reason:
            raise ServiceError("approve.preflight_override_reason_invalid",
                               "reason must be one trimmed line")
        if len(reason) > 240:
            raise ServiceError("approve.preflight_override_reason_invalid",
                               "reason must be at most 240 characters")
        return reason

    def answer_decision(
        self, *, decision_id: str, choice: str, approver: str = "brian",
        override_preflight: bool = False, channel: str | None = None, note: object = None,
        preflight_override_reason: str | None = None, background_resume: bool = False, consent=None,
    ) -> dict:
        decision = self.graph.require(decision_id)
        from .brain_trust import OWNER_ONLY_DECISION_KINDS, decision_answer_closed, record_decision_answer
        if channel is None and decision.payload.get("kind") in OWNER_ONLY_DECISION_KINDS:
            # A token without the owner mark cannot answer for the owner;
            # refusing here keeps the card open instead of recording an
            # Answer the Brain would ignore.
            raise ServiceError("decision.owner_channel_required",
                               "answer this from the browser or a device "
                               "the owner marked")
        note = decision_packet.checked_answer_note(decision, choice, note)
        # An answered Decision is closed. Answering again would append a second
        # Answer node and re-run a state transition (cancel, deliver, discard)
        # that already happened, so the repeat is refused outright.
        answered = settling_answers(decision, self.graph.neighbors(
            decision_id, edge_type="answers", direction="in"))
        if answered and decision.payload.get("kind") == "merged_head_mismatch":
            targets = self.graph.neighbors(
                decision_id, edge_type="decides", direction="out")
            mission = next(
                (node for _, node in targets if node.type == "Mission"), None)
            return self._complete_merged_head_mismatch(
                decision, mission.id if mission else None)
        if answered and decision.payload.get("kind") == "engine_reroute":
            prior = max((node for _, node in answered), key=lambda node: node.id)
            if prior.payload.get("choice") in ("reroute", PAID_SWITCH_CHOICE):
                targets = self.graph.neighbors(
                    decision_id, edge_type="decides", direction="out")
                mission = next(
                    (node for _, node in targets if node.type == "Mission"), None)
                return self._complete_engine_reroute(
                    decision, mission.id if mission else None,
                    approver=str(prior.payload.get("approver") or approver),
                )
            if prior.payload.get("choice") == "withdrawn":
                raise ServiceError("engine_reroute.episode_changed")
        approval_binding.require_answerable(
            decision, closed=decision_answer_closed(decision, choice, answered))
        options = decision.payload.get("options") or []
        if choice not in options:
            raise ServiceError("decision.choice_invalid", {"choice": choice, "options": options})
        # Revising a proposal is not a context-free answer: the oracle needs
        # the owner's actual direction to produce a replacement spec.  Older
        # clients sent only ``{"choice": "revise"}``, which permanently
        # consumed the approval Decision without creating a successor.  Fail
        # closed before writing an Answer so those clients leave the proposal
        # recoverable.  The Work surface submits revision text through the
        # planning conversation instead.
        if choice == "revise":
            raise ServiceError(
                "decision.revision_context_required",
                "Submit revision direction through the planning conversation.",
            )
        mission_id = decision_mission_target(self.graph, decision_id)
        handled = self._answer_by_kind(decision, mission_id, choice, approver, channel, consent)
        if handled is not None:
            return handled
        if decision.payload.get("kind") == "pipeline_recovery":
            return self._answer_pipeline_recovery(
                decision=decision, mission_id=mission_id, choice=choice,
                approver=approver, background=background_resume,
            )
        if (decision.payload.get("kind") == "wedged_idle"
                and choice == "cancel_run"):
            return self._answer_wedged_idle_cancel(
                decision=decision, mission_id=mission_id, approver=approver,
            )
        if decision.payload.get("kind") == queue_groom.RETIREMENT_BATCH_KIND:
            return self._answer_queue_groom_retirement_batch(
                decision=decision, choice=choice, approver=approver,
            )
        if decision.payload.get("kind") == queue_groom.RETIREMENT_SUGGESTION_KIND:
            return self._answer_queue_groom_retirement(
                decision=decision, choice=choice, approver=approver,
            )
        if choice == "approve" and mission_id:
            return self.approve(
                mission_id=mission_id,
                digest=str(decision.payload["mission_digest"]),
                base_commit=str(decision.payload["base_commit"]),
                approver=approver,
                override_preflight=override_preflight,
                preflight_override_reason=preflight_override_reason,
            )
        # The cancelling choices are commands, so they must carry the workflow
        # version this request was decided against — read it now, before the
        # Answer and memory writes below. Reading it after them would let a
        # transition that landed in between be adopted as this request's
        # premise, and a stale abandon would cancel work it never saw.
        cancel_cursor = (
            self._cursor(mission_id)
            if mission_id and choice in ("discard", "abandon") else None
        )
        answer = record_decision_answer(self.graph, decision, choice, approver, channel, note)
        # The choice itself is durable: record it before any state change so a
        # cancel/deliver branch below cannot swallow it. Keyed on the Decision
        # node — answering is not repeatable, and approve() records the same
        # memory for its own path, so the overlap collapses to one node.
        # Best-effort: the answer's own state transition below is authoritative
        # and must not be lost to a memory write that failed.
        try:
            self._record_decision_memory(decision, choice, approver)
        except Exception:
            traceback.print_exc()
        if mission_id:
            if choice in ("discard", "abandon"):
                self._command(mission_id, "CANCELLED", trigger="cancel",
                              cursor=cancel_cursor, actor=approver,
                              detail={"decision": decision_id, "choice": choice})
            elif choice == "cancel_run":
                return self.cancel(mission_id)
            elif choice == "let_finish":
                self._set_blocked(mission_id, None)
            elif choice == "deliver":
                return self.retry_delivery(mission_id)
        return {"decision_id": decision_id, "choice": choice}

    def _answer_by_kind(self, decision: Node, mission_id: str | None, choice: str, approver: str, channel=None,
                        consent=None):
        """The kind-specific answer paths that need no further context; None when none applies."""
        kind = decision.payload.get("kind")
        if consent is not None and kind != "engine_reroute":
            raise ServiceError("decision.consent_unsupported", "only an engine re-route takes spending consent")
        if kind == block_remedy.KIND:
            return block_remedy.answer(
                self, decision=decision, mission_id=mission_id, choice=choice, approver=approver)
        if kind in system_health.KINDS and choice == system_health.APPROVE_ACTION:
            return system_health.approve_action(
                self, decision=decision, choice=choice, approver=approver)
        handler = {
            "engine_reroute": partial(self._answer_engine_reroute, consent=consent),
            "envelope_amendment": self._answer_envelope_amendment,
            "fix_exhausted_disposition": self._answer_fix_exhausted_disposition,
            "github_quota_recovery": self._answer_github_quota_recovery,
            "recovery_unpark": self._answer_recovery_unpark,
            "delivery_recovery": self._answer_delivery_recovery,
            "merged_head_mismatch": self._answer_merged_head_mismatch,
            delegations.RECOMMENDATION_KIND: partial(delegations.answer_recommendation, self, channel=channel),
        }.get(kind)
        if handler is None:
            return None
        return handler(decision=decision, mission_id=mission_id, choice=choice, approver=approver)

    def _answer_wedged_idle_cancel(
        self, *, decision: Node, mission_id: str | None, approver: str,
    ) -> dict:
        """Stop exactly one wedged run while preserving its Mission approval."""
        if not mission_id:
            raise ServiceError("wedged_idle.mission_missing")
        row = self._mission_row(mission_id)
        run_id = str(decision.payload.get("run_id") or "")
        if (row["state"] != "RUNNING" or not run_id
                or row.get("run_id") != run_id):
            raise ServiceError("wedged_idle.run_changed", {
                "decision_run_id": run_id,
                "current_run_id": row.get("run_id"),
                "state": row["state"],
            })
        run = self.graph.require(run_id)
        if run.payload.get("execution_host", "local") != "local":
            raise ServiceError("wedged_idle.run_changed", "run is not local")
        handle = self.registry.get(run_id)
        if (handle is None or handle.outcome() is not None
                or not handle.supervisor_alive()):
            raise ServiceError("wedged_idle.run_changed", "supervisor is not active")
        cursor = self._cursor_for(mission_id, row)
        answer = self.graph.put_node(
            "Answer", {
                "choice": "cancel_run", "approver": approver,
                "run_id": run_id,
            }, {"creator": approver},
        )
        self.graph.put_edge(answer.id, decision.id, "answers")
        try:
            self._record_decision_memory(decision, "cancel_run", approver)
        except Exception:
            traceback.print_exc()
        try:
            self.executor.cancel(handle)
        except Exception:
            self.executor.cancel(handle, force=True)
        self.registry.mark(run_id, "stopped")
        if not run.payload.get("prepared_candidate"):
            self._record_run_usage(run)
        self._event(run_id, "run.cancelled", {
            "decision_id": decision.id, "actor": approver,
        })
        self._release_resolved_launch_claim(mission_id, run_id)
        self._command(
            mission_id, "APPROVED", trigger="retry_run", cursor=cursor,
            run_id=run_id, actor=approver,
            detail={
                "decision_id": decision.id,
                "choice": "cancel_run",
                "cancelled_run_id": run_id,
            },
            drive_effects=False,
        )
        return self.show(mission_id)

    def _answer_engine_reroute(
        self, *, decision: Node, mission_id: str | None, choice: str,
        approver: str, consent: dict | None = None,
    ) -> dict:
        """Apply exactly the engine choice offered for one health episode; paid needs consent."""
        if not mission_id:
            raise ServiceError("engine_reroute.mission_missing")
        row = self._mission_row(mission_id)
        mission = self.graph.require(mission_id)
        payload = dict(mission.payload)
        blocked_engine = str(decision.payload.get("blocked_engine") or "")
        if row["state"] != "APPROVED" or payload.get("engine") != blocked_engine:
            raise ServiceError("engine_reroute.episode_changed")
        capabilities = self.engine_capabilities()
        health_reason = self._engine_health_reason(
            blocked_engine, capability=capabilities.get(blocked_engine))
        assessment = self._admission_assessment(
            mission_id, payload, blocked_engine)
        current_episode = (
            f"{mission_id}:{blocked_engine}:{row.get('updated_at')}"
            if health_reason and assessment.blocker == health_reason else None
        )
        if current_episode != decision.payload.get("reroute_episode"):
            raise ServiceError("engine_reroute.episode_changed")
        offered, _ = reroute_offer(*self._reroute_candidates(payload, blocked_engine, capabilities=capabilities),
                                   paid=bool(decision.payload.get("paid_switch")))
        if offered != decision.payload.get("offered_engine"):
            raise ServiceError("engine_reroute.episode_changed")
        consent = reroute_answer_consent(decision.id, dict(decision.payload), choice, approver, consent,
                                         episode=current_episode, policy_limit=self._paid_switch_limit())
        from .storage.engine_reroute import answer
        answer(self.graph, decision, mission_id, choice, approver,
               expected_version=row["workflow_version"], episode=current_episode, consent=consent)
        try:
            self._record_decision_memory(decision, choice, approver)
        except Exception:
            traceback.print_exc()
        if choice == "keep_waiting":
            self._event(mission_id, "engine_reroute.keep_waiting", {
                "decision_id": decision.id,
                "reroute_episode": current_episode,
                "engine": blocked_engine,
                "actor": approver,
            })
            return self.show(mission_id)
        return self._complete_engine_reroute(
            decision, mission_id, approver=approver)

    @staticmethod
    def _paid_switch_limit() -> float:
        return paid_switch_limit(policy_mod.get_float(PAID_SWITCH_POLICY))

    @staticmethod
    def _rerouted_model_evidence(payload: dict) -> None:
        for field in ("routing_decision", "routing_rationale"):
            record = payload.get(field)
            if not isinstance(record, dict):
                continue
            evidence = record.setdefault("evidence", {})
            evidence.pop("owner_model", None)
            evidence.pop("requested_model", None)
            if payload["engine"] == "claude":
                evidence["requested_model"] = payload["model"]

    @staticmethod
    def _rerouted_payload(payload: dict, offered_engine: str) -> dict:
        """Copy a Mission while changing only its engine-routing bindings."""
        successor = copy.deepcopy(payload)
        model = resolve_execution_model(offered_engine, None)
        successor["engine"] = offered_engine
        routing = successor.get("routing")
        if isinstance(routing, dict):
            if isinstance(routing.get("selected"), dict):
                routing["selected"]["executor"] = offered_engine
            if isinstance(routing.get("overrides"), dict):
                routing["overrides"]["executor"] = True
        mix = successor.get("engine_mix")
        if isinstance(mix, dict):
            mix["execution"] = offered_engine
            mix["execution_mode"] = "explicit"
            mix["execution_fallback_reason"] = None
        decision = successor.get("routing_decision")
        if isinstance(decision, dict):
            if isinstance(decision.get("selected"), dict):
                decision["selected"]["executor"] = offered_engine
            if isinstance(decision.get("reasons"), dict):
                decision["reasons"]["executor"] = "owner-directive"
            decision["winning_rule"] = "owner-directive"
            decision["model"] = model
        successor["model"] = model
        rationale = successor.get("routing_rationale")
        if isinstance(rationale, dict):
            rationale["engine"] = offered_engine
            rationale["model"] = model
            rationale["winning_rule"] = "owner-directive"
            authority = rationale.get("executor_authority")
            if isinstance(authority, dict):
                authority["selected"] = offered_engine
                authority["mode"] = "explicit"
        MissionService._rerouted_model_evidence(successor)
        from .routing_ledger import rerouted_execution_effort
        rerouted_execution_effort(payload, successor)
        return successor

    def _reroute_artifacts(self, payload, decision, offered, approver):
        successor = self._rerouted_payload(payload, offered)
        return successor, {
            "title": f"Approve rerouted mission: {str(successor.get('goal') or '')[:80]}",
            "why_now": f"{approver} approved re-routing unchanged work from {decision.payload.get('blocked_engine')} to {offered}.",
            "options": ["approve"], "default": "none — mission waits for approval",
            "consequence_if_ignored": "nothing runs", "mission_digest": mission_digest(successor),
            "base_commit": successor["repository"]["base_commit"],
            approval_binding.BINDING_FIELD: approval_binding.issue(mission_digest(successor)),
        }

    def _reroute_successor(self, decision, mission_id, offered, approver):
        from .storage.engine_reroute import successor
        return successor(self.graph, decision, mission_id, offered, approver,
                         lambda payload: self._reroute_artifacts(payload, decision, offered, approver),
                         admit=lambda consent: admit_paid_switch(consent, self._paid_switch_limit()))

    def _complete_engine_reroute(
        self, decision: Node, mission_id: str | None, *, approver: str,
    ) -> dict:
        """Finish an answered reroute append-only, safely repeatable."""
        if not mission_id:
            raise ServiceError("engine_reroute.mission_missing")
        offered = str(decision.payload.get("offered_engine") or "")
        if not offered:
            raise ServiceError("engine_reroute.offered_engine_missing")
        from .storage.engine_reroute import recorded_consent
        successor = self._reroute_successor(decision, mission_id, offered, approver)
        original_row = self._mission_row(mission_id)
        if original_row["state"] == "APPROVED":
            self.cancel(
                mission_id, superseded_by=successor.id,
                reason={
                    "tag": "environment_defect",
                    "note": f"rerouted from unavailable engine to {offered}",
                },
            )
        successor_row = self._mission_row(successor.id)
        if successor_row["state"] == "SPEC_READY":
            repository = successor.payload.get("repository") or {}
            result = self.approve(
                mission_id=successor.id,
                digest=mission_digest(dict(successor.payload)),
                base_commit=str(repository.get("base_commit") or ""),
                approver=approver,
            )
            self._event(successor.id, "engine_reroute.approved_successor", {
                "decision_id": decision.id,
                "predecessor_mission": mission_id,
                "blocked_engine": decision.payload.get("blocked_engine"),
                "offered_engine": offered,
                "fresh_digest": mission_digest(dict(successor.payload)),
                "actor": approver, **recorded_consent(self.graph, decision.id),
            })
            return result
        return self.show(successor.id)

    def _answer_github_quota_recovery(
        self, *, decision: Node, mission_id: str | None, choice: str,
        approver: str,
    ) -> dict:
        if not mission_id:
            raise ServiceError("github_quota_recovery.mission_missing")
        row = self._mission_row(mission_id)
        run_id = str(decision.payload.get("run_id") or "")
        stage = str(decision.payload.get("quota_stage") or "")
        if not run_id or row.get("run_id") != run_id:
            raise ServiceError("github_quota_recovery.run_changed")
        expected_states = (
            ("WAITING", "RECOVERY_REQUIRED")
            if stage == "delivery" else ("DRAFT_READY",)
        )
        if row["state"] not in expected_states:
            raise ServiceError(
                "github_quota_recovery.state_changed", row["state"])
        answer = self.graph.put_node(
            "Answer", {
                "choice": choice,
                "approver": approver,
                "quota_episode": decision.payload.get("quota_episode"),
                "quota_stage": stage,
            },
            {"creator": approver},
        )
        self.graph.put_edge(answer.id, decision.id, "answers")
        try:
            self._record_decision_memory(decision, choice, approver)
        except Exception:
            traceback.print_exc()
        self._event(run_id, "github.quota_recovery_answered", {
            "decision_id": decision.id,
            "choice": choice,
            "stage": stage,
            "actor": approver,
        })
        if choice == "defer":
            self._set_blocked(
                mission_id,
                "GitHub work remains paused by your choice; no action will "
                "run automatically.",
            )
            return self.show(mission_id)
        if choice != "resume":
            raise ServiceError(
                "github_quota_recovery.choice_invalid", choice)
        self._set_blocked(mission_id, None)
        if stage == "delivery":
            return self.retry_delivery(mission_id)
        if stage in (
            "observation", "mechanical_redelivery", "automatic_redelivery",
        ):
            return self.observe_draft_ready(mission_id)
        if stage in ("automatic_merge", "operator_merge"):
            return self.merge_delivered(
                mission_id, delegated_by=approver, wait=True,
                automatic=False,
            )
        raise ServiceError("github_quota_recovery.stage_unsupported", stage)

    def _answer_pipeline_recovery(
        self, *, decision: Node, mission_id: str | None, choice: str,
        approver: str, background: bool = False,
    ) -> dict:
        from .storage.pipeline_choice_service import answer
        return answer(self, decision=decision, mission_id=mission_id, choice=choice, approver=approver, background=background)

    def _answer_queue_groom_retirement(
        self, *, decision: Node, choice: str, approver: str,
    ) -> dict:
        return self._answer_groom_choice(decision, choice, approver, batch=False)

    def _answer_groom_choice(self, decision: Node, choice: str, approver: str, *, batch: bool) -> dict:
        """Commit the choice before best-effort memory capture on either store."""
        from .storage.groom_retirement import answer, answer_batch
        result = (answer_batch(self.graph, decision, choice, approver, same_repository=self._same_repository)
                  if batch else answer(self.graph, decision, choice, approver))
        try:
            self._record_decision_memory(decision, choice, approver)
        except Exception:
            traceback.print_exc()
        return result

    def _answer_queue_groom_retirement_batch(
        self, *, decision: Node, choice: str, approver: str,
    ) -> dict:
        return self._answer_groom_choice(decision, choice, approver, batch=True)

    def _answer_recovery_unpark(
        self, *, decision: Node, mission_id: str | None, choice: str,
        approver: str,
    ) -> dict:
        """Only an explicit owner answer ever clears a park. ``unpark``
        supersedes the parked disposition append-only (an Event, never a
        mutation of the prior park record) and invokes the exact action the
        Decision was opened for, once. ``keep_parked`` closes this episode;
        the park itself, and its blocked_reason, are left untouched — a
        later retry call opens a fresh Decision."""
        from .storage.unpark import answer
        return answer(self, decision=decision, mission_id=mission_id, choice=choice, approver=approver)

    def _resume_delivery_inline(self, decision: Node, mission_id: str | None, approver: str) -> dict | None:
        """None once the owner's resume consumed the Answer; else the mission view.
        When another merge held the lock, queue the resume as this delivery
        episode's one background resume (the ceremony's key), waiting for it."""
        from .storage.database import StorageError
        from .storage.delivery_execution import resume
        episode = decision.payload.get("delivery_episode")
        key = str(episode or decision.id)
        queued = {"delivery_status": "queued: another merge is running"}
        # A resume still in flight for this episode (owner or ceremony) owns
        # it even once the lock frees; the ceremony's own work runs keyed.
        if approver != self.CEREMONY_AUTO_ANSWER_ACTOR:
            with _CEREMONY_RESUME_LOCK:
                if key in _CEREMONY_RESUMES_IN_FLIGHT:
                    return {**self.show(mission_id), **queued}
        busy: list[bool] = []
        if resume(self, decision, mission_id, approver=approver, on_busy=lambda: busy.append(True)):
            return None
        if not busy:
            return self.show(mission_id)

        def record(kind: str, **detail) -> None:
            self.graph.put_node("Event", {"kind": kind, "at": utc_now(), "decision_id": decision.id,
                                          "delivery_episode": episode, "actor": approver, **detail},
                                {"creator": approver})

        def work() -> None:
            try:
                consumed = resume(self, decision, mission_id, approver=approver, wait=True)
            except Exception as exc:
                # The card stays open for the owner; the episode key frees.
                record("delivery.resume_queue_failed", reason=getattr(
                    exc, "code", str(exc) if isinstance(exc, StorageError) else type(exc).__name__))
                return
            try:
                if consumed:
                    self._record_decision_memory(decision, "resume", approver)
            except Exception:
                traceback.print_exc()
        if self._start_background_resume(key, work):
            record("delivery.resume_queued")
        return {**self.show(mission_id), **queued}

    def _answer_delivery_recovery(
        self, *, decision: Node, mission_id: str | None, choice: str,
        approver: str,
    ) -> dict:
        """Perform the one owner-requested delivery attempt, if still bound."""
        if choice == "resume":
            view = self._resume_delivery_inline(decision, mission_id, approver)
            if view is not None:
                return view
        else:
            from .storage.delivery_recovery_cards import answer
            answer(self.graph, decision, mission_id, choice=choice, approver=approver)
        try:
            self._record_decision_memory(decision, choice, approver)
        except Exception:
            traceback.print_exc()
        return self.show(mission_id)

    def _answer_merged_head_mismatch(
        self, *, decision: Node, mission_id: str | None, choice: str,
        approver: str,
    ) -> dict:
        """Retire only the recorded attempt; never ratify the changed head."""
        return self._resolve_native_head_mismatch(decision, mission_id, choice=choice, approver=approver)

    def _complete_merged_head_mismatch(
        self, decision: Node, mission_id: str | None,
    ) -> dict:
        """Replay the owner-authorized close-out after any crash gap."""
        return self._resolve_native_head_mismatch(decision, mission_id)

    def _resolve_native_head_mismatch(self, decision, mission_id, *, choice=None, approver=None):
        from .storage.delivery_decisions import resolve_mismatch
        pr_url = self._normalize_github_pr_url(str(decision.payload.get("pr_url") or ""))
        if not mission_id or pr_url is None:
            raise ServiceError("merged_head_mismatch.binding_changed")
        result = resolve_mismatch(self.graph, decision, mission_id, normalized_url=pr_url,
                                  choice=choice, approver=approver)
        if result is not None:
            self._run_effects(result)
            self._cleanup_cancelled_worktree(mission_id)
            if choice is not None:
                try:
                    self._record_decision_memory(decision, choice, approver)
                except Exception:
                    traceback.print_exc()
        return self.show(mission_id)

    # -- execution ---------------------------------------------------------
    # -- parallel v2: repo caps (optimistic, AR-2), engine slots, queue
    #    dispatch -----------------------------------------------------------
    _ACTIVE_STATES = ("RUNNING", "VERIFYING", "REVIEWING")

    #: Bounded scoring nudge toward local in ``_eligible_remote``'s
    #: placement comparison: a remote host must beat local's true load
    #: fraction by more than this to win, so it can never make a
    #: fully-loaded local host (fraction >= 1) look viable.
    _LOCAL_WARM_AFFINITY_BONUS = 0.15
    _REMOTE_PROVIDER_FAILURE_LIMIT = 3
    _REMOTE_FAST_FAILURE_SECONDS = 10 * 60

    #: AdmissionController is the canonical owner (AR-9 admission seam-prep,
    #: decomposition program 01KZ50FG9Y); aliased here for external readers.
    PROTECTED_ADMISSION_PREFIXES = AdmissionController.PROTECTED_ADMISSION_PREFIXES

    def _admission_controller(self) -> AdmissionController:
        """The controller installed by the MissionService constructor."""
        controller = self._admission
        # These configuration dictionaries remain mutable runtime inputs.
        controller.engines = self.engines
        controller.engine_slots = self.engine_slots
        controller.repo_slots = self.repo_slots
        return controller

    def _repo_slot_cap(
        self, repository: dict | str, *, identity: str | None = None,
    ) -> int:
        return self._admission_controller()._repo_slot_cap(
            repository, identity=identity)

    def _engine_slot_registry_default(self) -> int:
        return self._admission_controller()._engine_slot_registry_default()

    def _engine_slot_cap(self, engine_id: str) -> int:
        return self._admission_controller()._engine_slot_cap(engine_id)

    def _admission_blocker(
        self, mission_id: str, payload: dict, engine_id: str,
    ) -> str | None:
        return self._admission_controller()._admission_blocker(
            mission_id, payload, engine_id)

    def _admission_assessment(
        self, mission_id: str, payload: dict, engine_id: str, **kwargs,
    ) -> AdmissionAssessment:
        return self._admission_controller()._admission_assessment(
            mission_id, payload, engine_id, **kwargs)

    def _repository_approved_order(self, repository: dict | str) -> list[str]:
        return self._admission_controller()._repository_approved_order(repository)

    def _admission_projection(self, mission_id: str, payload: dict,
                              row=None, *, provisional: bool = False) -> dict:
        return self._admission_controller()._admission_projection(
            mission_id, payload, row, provisional=provisional)

    def _eligible_remote(
        self, engine_id: str, running_by_host: Mapping[str, int],
        *, exclude: frozenset[tuple[str, str]] = frozenset(),
        platform_requirement: object = None, only: str | None = None,
    ) -> RemoteHost | None:
        """The placement scorer: the remote host to dispatch ``engine_id``
        to, or ``None`` when local should run it. ``only`` restricts the
        candidates to one declared host name (an explicit ``execution_host``)
        and makes local ineligible for that selection.

        Local is an implicit candidate scored by the identical running/
        declared-slots fraction (its declared capacity is the existing
        ``engine.slots`` policy default, via ``_engine_slot_cap`` — local
        has no separate declaration surface in this mission). Every
        declared remote host advertising the engine is scored the same
        way, from the immutable admission snapshot, in declared order. The
        actual selection — least-loaded-fraction wins, ties
        favor declared order, local gets a small bounded warm-affinity
        discount that a genuinely less-loaded remote host still beats —
        is ``select_least_loaded_host``, kept as a standalone function so
        it is testable without a graph or transport. Remote candidates are
        probe-gated via ``remote_transport.probe`` (never local); a probe
        failure parks that (host, engine) pair and falls through to the
        next-best remote candidate still ahead of local. ``exclude``
        removes specific (host, engine) pairs from candidacy for this
        selection only — the launch-canary gate uses it so a pair whose
        canary just failed is skipped without touching any sibling engine.
        """
        local_fraction = self._local_fraction(
            engine_id, running_by_host,
            platform_requirement=platform_requirement, only=only)

        remote_hosts, registry_identity = self._load_remote_offerings()
        if not remote_hosts:
            return None

        candidates = []
        for host in oracle_host_last(remote_hosts, engine_id):
            if engine_id not in host.engines:
                continue
            # supports(None) keeps legacy undeclared missions on SSH hosts;
            # a Fly worker takes them only for a remote-only engine.
            if not self._host_takes(host, engine_id, platform_requirement):
                continue
            if (host.name, engine_id) in exclude:
                continue
            if self._remote_pool_is_parked(
                    host.name, engine_id, registry_identity):
                continue
            slots = host.engine_slot_cap(engine_id)
            fraction = (
                running_by_host.get(host.name, 0) / slots
                if slots > 0 else 1.0)
            if fraction < 1.0:
                candidates.append((fraction, host))

        def probe(host: RemoteHost) -> bool:
            try:
                self.remote_transport.probe(host)
            except Exception as exc:
                self._remote_parking[(host.name, engine_id)] = str(
                    getattr(exc, "code", type(exc).__name__))
                return False
            self._release_transient_remote_park(
                host.name, engine_id, registry_identity)
            return True

        selected = select_least_loaded_host(
            local_fraction, candidates, probe,
            bonus=self._LOCAL_WARM_AFFINITY_BONUS)
        if selected is not None and registry_identity is not None:
            self._remote_selection_identities[id(selected)] = registry_identity
        return selected

    def _local_fraction(
        self, engine_id: str, running_by_host: Mapping[str, int], *,
        platform_requirement: object, only: str | None,
    ) -> float:
        """Local's load fraction, or infinity when local is ineligible."""
        if only is not None or not self._runs_locally(
                engine_id, platform_requirement):
            return float("inf")
        local_cap = self._engine_slot_cap(engine_id)
        return (running_by_host.get("local", 0) / local_cap
                if local_cap > 0 else 1.0)

    def _runs_locally(self, engine_id: str, requirement: object) -> bool:
        """Local may run it: a local CLI exists and the platform fits."""
        return (not is_remote_only(self.engines.get(engine_id))
                and self.local_platform.supports(requirement))

    def _host_takes(self, host: RemoteHost, engine_id: str,
                    requirement: object) -> bool:
        """A declared host fits the mission. A Fly host also takes an
        undeclared mission for an engine with no local CLI, because it is
        the only place that engine can run. The local OS never matters."""
        if host.kind == "fly" and HostLease.held(self.state_root, host.name):
            return False  # its one sandbox identity is taken; a run placed there is lost
        return host.supports(requirement) or (
            requirement is None and host.kind == "fly"
            and is_remote_only(self.engines.get(engine_id)))

    def _load_remote_offerings(
        self,
    ) -> tuple[tuple[RemoteHost, ...], str | None]:
        """Strict live registry snapshot for ONE new placement decision.

        The initial ``remote_hosts`` tuple is retained solely for historical
        in-flight Runs which predate embedded host facts. It is never an
        offering cache. A malformed live file is local-only for this decision
        and invalidates health state tied to the last normalized registry.
        """
        try:
            hosts = load_hosts(self.state_root)
        except HostConfigError:
            self._activate_remote_registry(None)
            return (), None
        identity = hosts_registry_identity(hosts)
        self._activate_remote_registry(identity)
        return hosts, identity

    def _activate_remote_registry(self, identity: str | None) -> None:
        from .remote_pool_health import activate
        activate(self.graph, identity)
        if self._remote_registry_identity == identity:
            return
        self._remote_registry_identity = identity
        # A host's destination, repository, capacity, or offerings may have
        # changed even when its display name did not. No health/canary fact
        # from the old normalized registry is authority for the new one.
        self._remote_parking.clear()
        self._remote_canary_bindings.clear()

    def _remote_pool_is_parked(
        self, host: str, engine: str, registry_identity: str | None,
    ) -> str | None:
        """The durable park reason for the pair, or None when not parked."""
        from .remote_pool_health import park_reason
        return park_reason(self.graph, host, engine, registry_identity)

    def requalify_remote_pool(self, host: str, engine: str) -> dict:
        """Explicitly release one (host, engine) park under the current
        hosts.json identity so the next placement runs a canary again."""
        hosts, identity = self._load_remote_offerings()
        declared = next((item for item in hosts if item.name == host), None)
        if declared is None:
            raise ServiceError("remote.host_unknown", host)
        if engine not in declared.engines:
            raise ServiceError("remote.engine_unknown", f"{host}/{engine}")
        from .remote_pool_health import release
        released = release(self.graph, host, engine, identity)
        self._remote_parking.pop((host, engine), None)
        self._remote_canary_bindings.pop((host, engine, identity or ""), None)
        return {"host": host, "engine": engine, "registry_identity": identity,
                "released": released}

    def _release_transient_remote_park(
        self, host: str, engine: str, registry_identity: str | None,
    ) -> None:
        """A successful SSH probe clears only transient probe parks.

        Durable canary parks in ``remote_pool_health`` stay until the
        hosts.json identity changes or ``requalify_remote_pool``. A placement
        must not rediscover a dead pair just because SSH still answers.
        """
        if self._remote_pool_is_parked(host, engine, registry_identity):
            return
        self._remote_parking.pop((host, engine), None)

    @staticmethod
    def _remote_provider_failed_reason(
        host_name: str, outcome: Mapping[str, object],
        local_dir: Path | None = None,
    ) -> str:
        """Remote provider_failed blocked_reason from the synced engine
        stdio; the shared composition lives in ``runner.remote``."""
        return provider_failed_reason(
            outcome, host_name=host_name,
            stdio_dir=(local_dir / "engine") if local_dir is not None else None)

    @staticmethod
    def _local_provider_failed_reason(
        outcome: Mapping[str, object], run_dir: Path | str | None,
    ) -> str:
        """Local provider_failed blocked_reason from the run directory's
        persisted stdout/stderr (quota and auth deaths become readable)."""
        return provider_failed_reason(
            outcome, stdio_dir=Path(run_dir) if run_dir else None)

    @staticmethod
    def _is_auth_shaped_remote_failure(exc: Exception) -> bool:
        failure = getattr(exc, "failure", None)
        parts = (
            getattr(exc, "code", ""),
            getattr(exc, "detail", ""),
            getattr(exc, "stderr_tail", ""),
            getattr(exc, "provider_frame", ""),
            getattr(failure, "provider_frame", "") if failure is not None else "",
            getattr(failure, "detail", "") if failure is not None else "",
            getattr(failure, "code", "") if failure is not None else "",
        )
        return is_authentication_failure_frame(
            " ".join(str(part or "") for part in parts))

    def _durable_park_canary_failure(
        self, pair: tuple[str, str], reason: str,
        registry_identity: str | None, *, force: bool, signature: str | None = None,
    ) -> bool:
        """Count (or with ``force`` park at once) one pair's canary failure
        only when its selection registry is still current."""
        _hosts, current_identity = self._load_remote_offerings()
        if (current_identity is None or registry_identity != current_identity
                or not hasattr(self, "state_root")):
            return False
        host, engine = pair
        from .remote_pool_health import observe
        return observe(self.graph, host, engine, current_identity, force=force,
                       reason=redact_secret_material(reason)[:300], limit=self._REMOTE_PROVIDER_FAILURE_LIMIT,
                       canary_signature=signature)

    @staticmethod
    def _remote_failure_reason(outcome: Mapping[str, object]) -> str:
        raw = outcome.get("reason") or outcome.get("error")
        if not raw:
            reasons = outcome.get("reasons")
            if isinstance(reasons, (list, tuple)):
                raw = "; ".join(str(value) for value in reasons[:3])
        if not raw:
            raw = "provider_failed"
            if outcome.get("provider_exit_code") is not None:
                raw += f" exit_code={outcome['provider_exit_code']}"
        return redact_secret_material(" ".join(str(raw).split()))[:300]

    def _record_remote_pool_outcome(self, run: Node, outcome: dict) -> None:
        """Update the current registry's bounded provider-failure streak."""
        host = str(run.payload.get("execution_host") or "")
        engine = str(run.payload.get("engine") or "")
        if not host or host == "local" or not engine:
            return
        _hosts, current_identity = self._load_remote_offerings()
        run_identity = str(run.payload.get("remote_registry_identity") or "")
        if current_identity is None or run_identity != current_identity:
            # Completion of work launched under an earlier registry cannot
            # poison or heal the replacement registry's pools.
            return
        status = str(outcome.get("status") or "")
        now = time.time()
        started = parse_timestamp(str(
            outcome.get("started_at") or run.payload.get("started_at") or ""))
        observed = parse_timestamp(str(outcome.get("observed_at") or ""))
        elapsed = ((observed.timestamp() if observed is not None else now)
                   - (started.timestamp() if started is not None else now))
        if status == "succeeded":
            from .remote_pool_health import observe
            observe(self.graph, host, engine, current_identity, success=True,
                    reason='', limit=self._REMOTE_PROVIDER_FAILURE_LIMIT)
            return
        if (status != "provider_failed" or elapsed < 0
                or elapsed > self._REMOTE_FAST_FAILURE_SECONDS):
            return
        reason = self._remote_failure_reason(outcome)
        from .remote_pool_health import observe
        became_parked = observe(self.graph, host, engine, current_identity,
                               reason=reason, limit=self._REMOTE_PROVIDER_FAILURE_LIMIT)
        if became_parked:
            self._remote_parking[(host, engine)] = reason
            self._event(run.id, "remote.pool_parked", {
                "host": host, "engine": engine,
                "failure_count": self._REMOTE_PROVIDER_FAILURE_LIMIT,
                "reason": reason,
                "registry_identity": current_identity,
            })

    def _remote_launch_canary(
        self, host: RemoteHost, engine_id: str, payload: dict,
    ):
        """One exact-path disposable canary for a candidate (host, engine)
        pair, run before placement commits to it. See
        ``runner.remote.run_launch_canary`` for the leg contract."""
        return run_launch_canary(
            self.remote_transport, host, engine_id,
            base_commit=str(payload["repository"]["base_commit"]),
            network=bool(payload.get("network")))

    def _park_remote_canary_failure(
        self, mission_id: str, pair: tuple[str, str], exc: Exception,
        registry_identity: str | None,
    ) -> None:
        """Park ONE (host, engine) pair on a canary failure and record the
        durable, redacted, leg-attributed evidence on the mission.

        Every failure lands in ``remote_pool_health`` for the current
        hosts.json identity: the same redacted signature twice in a row or
        an authentication-shaped failure parks the pair at once, others
        count toward the provider-failure limit. Sibling engines on the
        same host stay selectable. A successful SSH probe does not unpark
        a durable park; a registry identity change or
        ``requalify_remote_pool`` does.
        """
        failure = getattr(exc, "failure", None)
        self._remote_parking[pair] = reason = str(getattr(exc, "code", type(exc).__name__))
        evidence = (dict(failure.to_evidence())
                    if failure is not None else {
                        "host": pair[0], "engine": pair[1],
                        "error": type(exc).__name__})
        signature = canary_failure_signature(failure, code=reason)
        evidence["failure_signature"] = signature
        frame = evidence.get("provider_frame") or evidence.get("detail") or ""
        evidence["parked_for_registry"] = reason not in TRANSIENT_CANARY_CODES and self._durable_park_canary_failure(
            pair, f"canary {reason} [{evidence.get('leg', 'unknown')}]: {frame}",
            registry_identity,
            force=self._is_auth_shaped_remote_failure(exc), signature=signature["digest"])
        self._event(mission_id, "remote.canary_failed", evidence)

    def _select_remote_with_canary(
        self, mission_id: str, engine_id: str, payload: dict,
        running_by_host: Mapping[str, int], only: str | None = None,
        exclude: frozenset[tuple[str, str]] = frozenset(),
    ) -> RemoteHost | None:
        """Placement with the launch-canary gate: score candidates, then
        prove the exact launch path for the winning (host, engine) pair
        before committing to it.

        A canary failure parks ONLY that (host, engine) pair — sibling
        engines on the same host stay selectable — records durable redacted
        leg-attributed evidence on the mission, and re-selects with the
        failed pair excluded, falling back to local when no remote
        candidate remains. A successful canary's grant digest is bound so
        the real launch must reproduce it.
        """
        platform_requirement = payload.get("platform_requirement")
        excluded: set[tuple[str, str]] = set(exclude)
        remote_host = self._eligible_remote(
            engine_id, running_by_host, exclude=frozenset(excluded),
            platform_requirement=platform_requirement, only=only)
        while remote_host is not None:
            pair = (remote_host.name, engine_id)
            registry_identity = self._remote_selection_identities.get(
                id(remote_host))
            binding_key = (pair[0], pair[1], registry_identity or "")
            if pair in excluded:
                return None
            if binding_key in self._remote_canary_bindings:
                return remote_host
            try:
                canary = self._remote_launch_canary(
                    remote_host, engine_id, payload)
            except Exception as exc:
                self._park_remote_canary_failure(
                    mission_id, pair, exc, registry_identity)
                excluded.add(pair)
                remote_host = self._eligible_remote(
                    engine_id, running_by_host, exclude=frozenset(excluded),
                    platform_requirement=platform_requirement, only=only)
                continue
            self._remote_canary_bindings[binding_key] = canary.profile_binding
            from .remote_pool_health import observe
            observe(self.graph, *pair, registry_identity, reason='',
                    limit=self._REMOTE_PROVIDER_FAILURE_LIMIT, success=True)
            self._event(mission_id, "remote.canary_passed",
                        canary.to_evidence())
            return remote_host
        return None

    def _engine_health_reason(
        self, engine_id: str, *, capability: dict | None = None,
    ) -> str | None:
        """Admission reason from the single capability derivation."""
        row = capability or self.engine_capabilities().get(engine_id)
        if row is None or row["state"] in {"disabled", "unavailable"}:
            return f"queued: engine {engine_id} disabled or unavailable"
        if row["state"] == "available":
            return None
        if row["state"] == "unhealthy":
            canary = row["canary"]
            error = str(canary.get("error") or UNHEALTHY_DETAIL.get(row["reason_code"], "canary failed"))
            return f"queued: engine {engine_id} unhealthy ({error})"
        if row["state"] == "cooldown":
            until = row["quota"].get("cooldown_until")
            return (
                f"queued: engine {engine_id} unhealthy "
                f"(quota cooldown until {until:g})")
        detail = (
            "canary observation is stale"
            if row["reason_code"] == "canary_stale"
            else "canary has no observation")
        return f"queued: engine {engine_id} unhealthy ({detail})"

    def run_startup_canaries(self, **kwargs) -> dict[str, dict]:
        """Blocking concurrent canary gate for serve startup.

        Completes (and records) one canary per configured canary-eligible
        engine before reconcile or queued-mission dispatch. Unexpected
        infrastructure exceptions become recorded failures so the barrier
        always reaches a terminal result without silently admitting engines.
        """
        engines = local_engines(self.engines)
        try:
            results = run_canary_cycle(engines, self.graph, **kwargs)
        except Exception as exc:
            results = {}
            observed_at = time.time()
            detail = sanitize_canary_error(f"canary infrastructure failed: {exc}")
            for engine_id in configured_canary_engines(self.engines):
                _, public = record_canary_event(self.graph, {
                    "engine": engine_id,
                    "passed": False,
                    "latency_ms": 0,
                    "observed_at": observed_at,
                    "failure_kind": "spawn",
                    "error": detail,
                })
                results[engine_id] = public
        if not results and engines:
            # Adapters are configured (engines is non-empty) but none
            # are canary-eligible, so run_canary_cycle returned {} without
            # recording anything — a vacuous "success" that would open the
            # barrier having observed nothing. Record one degraded
            # observation per configured engine instead.
            observed_at = time.time()
            detail = sanitize_canary_error("no canary-eligible engine configured")
            for engine_id in sorted(engines):
                _, public = record_canary_event(self.graph, {
                    "engine": engine_id,
                    "passed": False,
                    "latency_ms": 0,
                    "observed_at": observed_at,
                    "failure_kind": "spawn",
                    "error": detail,
                })
                results[engine_id] = public
        # Fresh canary results must beat any TTL-cached health verdict.
        cache = getattr(self, "_engine_health_cache", None)
        if cache is not None:
            for engine_id in results:
                cache.pop(engine_id, None)
        self._engine_quota_observations = self._newest_quota_rows(
            cached_quota_table(self.graph),
            getattr(self, "_engine_quota_injected", {}),
        )
        # Terminal results (pass or bounded failure) open the barrier;
        # vacuous only when nothing at all is configured to canary.
        self.startup_canaries_ready = bool(results) or not engines
        self._page_unhealthy_engines()
        return results

    def maybe_schedule_canary_refresh(self, **kwargs) -> list[str]:
        """Non-blocking daily canary refresh for engines whose latest is ≥24h old."""
        return schedule_stale_canary_refresh(self.engines, self.graph, **kwargs)

    def invalidate_engine_health_cache(self, engine_id: str | None = None) -> None:
        cache = getattr(self, "_engine_health_cache", None)
        if cache is None:
            return
        if engine_id is None:
            cache.clear()
        else:
            cache.pop(engine_id, None)

    @staticmethod
    def _canary_auth_shaped(canary: dict) -> bool:
        detail = " ".join((
            str(canary.get("failure_kind") or ""),
            str(canary.get("error") or ""),
        )).lower()
        return any(marker in detail for marker in (
            "auth", "credential", "login", "logged in", "oauth",
            "permission denied", "unauthorized", "forbidden",
        ))

    @staticmethod
    def _engine_remediation(engine_id: str) -> str:
        if engine_id == "claude":
            return "Run `claude /login` in the `agents` tmux window."
        commands = {
            "codex": "Run `codex login` in the `agents` tmux window.",
            "grok": "Re-authenticate Grok in the `agents` tmux window.",
            "kimi": "Re-authenticate Kimi in the `agents` tmux window.",
            "opencode": (
                "Authenticate the OpenCode provider in the `agents` tmux window."
            ),
        }
        return commands.get(
            engine_id,
            f"Re-authenticate {engine_id} in the `agents` tmux window.",
        )

    def _canary_alert_episode(self, engine_id: str) -> tuple[str, dict] | None:
        """Return the first failure in the current page-worthy health episode."""
        from .storage.health_alerts import current
        return current(self, engine_id)

    def _page_unhealthy_engines(self) -> None:
        engines = configured_canary_engines(self.engines)
        # One snapshot for every engine, not one transaction each.
        from .storage.health_alerts import current_all
        episodes = current_all(self, engines)
        for engine_id in engines:
            episode = episodes[engine_id]
            if episode is not None:
                self._notify_engine_unhealthy(engine_id, *episode)

    def _notify_engine_unhealthy(
        self, engine_id: str, episode: str, canary: dict,
    ) -> None:
        # Immediate attention path, with one graph-stable alert per episode.
        from .storage.database import skip_when_busy
        from .storage.health_alerts import notify
        # Only background ticks page; a busy lock retries next tick.
        with skip_when_busy():
            notify(self, engine_id, episode)

    @staticmethod
    def _age_seconds(value: str | None, now: float) -> int:
        parsed = parse_timestamp(value) if value else None
        return max(0, int(now - parsed.timestamp())) if parsed else 0

    @staticmethod
    def _age_label(seconds: int) -> str:
        seconds = max(0, int(seconds))
        if seconds < 60:
            return f"{seconds}s"
        if seconds < 3600:
            return f"{seconds // 60}m"
        hours, remainder = divmod(seconds, 3600)
        return f"{hours}h {remainder // 60}m" if remainder >= 60 else f"{hours}h"

    def _warn_once(self, anchor: Node, *, state: str, transition: str,
                   title: str, body: str, event_class: str) -> None:
        from .storage.database import skip_when_busy
        from .storage.notification_warnings import notify
        # Only background ticks warn; a busy lock retries next tick.
        with skip_when_busy():
            notify(self.notifier, anchor, {"state": state, "transition": transition,
                "title": title, "body": body, "event_class": event_class})

    def _schedule_planning_schema_recovery(
        self, *, now: float, capabilities: dict[str, dict],
    ) -> list[str]:
        """Launch due throwaway probes for learned-ineligible planners."""
        return self._native_schema_recovery(self, now=now, capabilities=capabilities)

    def watchdog(self, *, now: int | float | None = None) -> None:
        """Recurring, restart-safe overdue warnings and auth recovery."""
        clock = time.time() if now is None else float(now)
        from .storage.watchdog import observations
        rows, decisions = observations(self, clock)
        enabled = set(self.engines) | set(self.transports)
        refresh_stale_async(self.graph, engine_ids=enabled)
        self._page_unhealthy_engines()
        # Refresh the read model only. A watchdog observation never dispatches
        # queued work, even when it notices recovered engine capacity.
        capabilities = self.engine_capabilities(now=clock)
        self._schedule_planning_schema_recovery(
            now=clock, capabilities=capabilities)
        nodes, warnings = self._watchdog_nodes(rows), []
        for row in rows:
            mission = nodes.get(row["mission_id"])
            if mission is None:
                continue
            state = row["state"]
            age = 0
            threshold = None
            transition = state
            if state == "APPROVED":
                queued = self.graph.queue_entry(mission.id)
                if queued and queued["entered_at"]:
                    age = self._age_seconds(queued["entered_at"], clock)
                    threshold = 30 * 60
                    transition = f"APPROVED:{queued['interval']}"
            elif state in ("VERIFYING", "REVIEWING", "WAITING"):
                age = self._age_seconds(row.get("updated_at"), clock)
                threshold = 2 * 3600 if state == "WAITING" else 30 * 60
                transition = f"{state}:{row.get('run_id') or row.get('updated_at')}"
            elif state == "RUNNING" and row.get("run_id"):
                run = nodes.get(row["run_id"])
                if run:
                    age = self._age_seconds(run.payload.get("started_at"), clock)
                    timeout = float((mission.payload.get("limits") or {}).get(
                        "timeout_seconds", 3600))
                    threshold = 0.8 * timeout
                    transition = f"RUNNING:{run.id}"
            if threshold is not None and age >= threshold:
                warnings.append((mission, {
                    "state": f"OVERDUE_{state}", "transition": transition,
                    "event_class": "mission_overdue",
                    "title": f"Mission {state.lower()} longer than expected",
                    "body": f"{mission.payload.get('goal') or mission.id} · {self._age_label(age)}",
                }))
        warnings += self._decision_warnings(decisions)
        self._warn_all(warnings)
        rows.finish()
        decisions.finish()

    def _watchdog_nodes(self, rows) -> dict:
        """Every Mission and running Run the watchdog reads, in one batch."""
        runs = [row["run_id"] for row in rows if row["state"] == "RUNNING" and row.get("run_id")]
        return nodes_by_id(self.graph, [row["mission_id"] for row in rows] + runs)

    def _decision_warnings(self, decisions) -> list:
        overdue = [decision for decision in decisions if decision["age_seconds"] >= 2 * 3600]
        nodes = nodes_by_id(self.graph, [decision["decision_id"] for decision in overdue])
        return [(nodes[decision["decision_id"]], {
            "state": "DECISION_UNANSWERED",
            "transition": f"decision:{decision['decision_id']}", "event_class": "decision_reminder",
            "title": "Decision awaiting your answer",
            "body": f"{decision.get('title') or decision['decision_id']} · {decision['age_label']}",
        }) for decision in overdue if decision["decision_id"] in nodes]

    def _warn_all(self, warnings) -> None:
        if warnings:
            # Nearly every overdue item was warned on an earlier tick: decide
            # that in one snapshot instead of one transaction per item.
            from .storage.notification_warnings import owed
            warnings = owed(self.notifier, warnings)
        for anchor, note in warnings:
            self._warn_once(anchor, **note)

    def dispatch_queued(self) -> list[str]:
        """Settle exact stopped claims, then start every eligible APPROVED mission, oldest first.

        One broken mission must not strand the remainder of the pass. Races
        lost to another admission pass are expected no-ops, not diagnostics."""
        # Refuse a read-only dispatcher before attempting any candidates.
        with self.graph.transaction():
            pass
        self._settle_stopped_claims()
        candidates = [{"mission_id": identity} for identity in self.graph.approved_mission_ids()]
        repositories = {}
        for candidate in candidates:
            node = self.graph.get(candidate["mission_id"])
            if node:
                repository = node.payload.get("repository") or {}
                authority = self._repository_dispatch_identity(repository)
                repositories.setdefault(authority, repository)
        rows = [{"mission_id": mid} for authority in sorted(repositories)
                for mid in self._repository_approved_order(
                    repositories[authority])]
        started = []
        for row in rows:
            try:
                view = self.start_run(mission_id=row["mission_id"])
                if view.get("state") == "RUNNING":
                    started.append(row["mission_id"])
            except WorkflowRejected as exc:
                if getattr(exc, "code", None) not in STALE_CODES:
                    self._record_dispatch_failure(row["mission_id"], exc)
            except ServiceError as exc:
                if exc.code != "run.state_invalid":
                    self._record_dispatch_failure(row["mission_id"], exc)
            except Exception as exc:
                self._record_dispatch_failure(row["mission_id"], exc)
        return started

    def _settle_stopped_claims(self) -> None:
        # Only exact recorded stopped Runs settle; one refusal never strands the pass.
        if self._native_reconcile is not None:
            from .storage import launch_recovery
            try:
                launch_recovery.settle_stopped(self._native_reconcile.__self__)
            except launch_recovery.StorageError:
                pass

    def _record_dispatch_failure(self, mission_id: str, exc: Exception) -> bool | None:
        from .storage.service_observations import dispatch_failure_code
        code = dispatch_failure_code(exc)
        reason = f"dispatch failed: {code}; inspect server logs and retry"[:400]
        from .storage.service_observations import record_dispatch_failure
        return record_dispatch_failure(self.graph, mission_id, code, reason)

    def start_run(self, *, mission_id: str) -> dict:
        # A few narrow adapters construct a service-shaped object without
        # invoking __init__; retain that established test/integration pattern.
        lock = getattr(self, "_admission_lock", None)
        if lock is None:
            lock = self._admission_lock = threading.RLock()
        # A start's own transition drives workflow effects, and a driven
        # dispatch effect starts runs: take the effect drive lock first on
        # both paths. In the other order the Driver's dispatch pass and a
        # pipeline thread's dispatch effect each held one lock for an hour
        # (2026-10-31).
        queue = self._workflow_effect_queue
        with queue._drive_lock if queue is not None else nullcontext(), lock:
            return self._start_run_admitted(mission_id=mission_id)

    def _reserve_mission_launch(
        self, mission_id: str, workflow_version: int,
    ) -> tuple[dict, bool]:
        """Persist the one run identity every local launcher must reuse."""
        return self._admission_controller()._reserve_mission_launch(
            mission_id, workflow_version, owner=self._workflow_effect_owner)

    def _resolve_mission_launch(
        self, reservation_id: str, run_id: str,
        *, expected_run_id: str | None = None,
    ) -> None:
        self._admission_controller()._resolve_mission_launch(
            reservation_id, run_id, expected_run_id=expected_run_id)

    def _claim_launch_slot(
        self, *, mission_id: str, engine_id: str, execution_host: str,
        engine_cap: int, repository: dict | str, payload: dict,
        assessment_fingerprint=None, run_or_attempt_id=None,
    ) -> tuple[dict | None, str | None]:
        """AR-9 cross-process admission hardening: the durable claim that
        closes the race two MissionService processes sharing this graph can
        hit between one process's admission assessment and its RUNNING
        transition. A staged seam alongside `_reserve_mission_launch`
        (above), not a replacement for it."""
        controller = self._admission_controller()
        claim, blocker = controller._claim_launch_slot(
            mission_id=mission_id, owner=self._workflow_effect_owner,
            engine_id=engine_id,
            execution_host=execution_host, engine_cap=engine_cap,
            repository=repository, payload=payload,
        )
        if claim is not None:
            record_kwargs = {}
            if assessment_fingerprint is not None:
                record_kwargs["assessment_fingerprint"] = assessment_fingerprint
            if run_or_attempt_id is not None:
                record_kwargs["run_or_attempt_id"] = run_or_attempt_id
            controller._record_launch_claim(claim, **record_kwargs)
        return claim, blocker

    def _resolve_launch_claim(self, mission_id: str, run_id: str) -> None:
        self._admission_controller()._resolve_launch_claim(mission_id, run_id)

    def _release_launch_claim(self, mission_id: str) -> None:
        self._admission_controller()._release_launch_claim(mission_id)

    def _release_resolved_launch_claim(
        self, mission_id: str, run_id: str,
    ) -> None:
        self._admission_controller()._release_resolved_launch_claim(
            mission_id, run_id)

    def _launch_recovery(
        self, mission_id: str, cursor: WorkflowCursor, reason: str,
    ) -> dict:
        self._release_launch_claim(mission_id)
        try:
            self._observe(
                mission_id, "RECOVERY_REQUIRED", trigger="launch_failed",
                cursor=cursor,
                blocked=f"launch failed: {reason}"[:400],
            )
        except WorkflowRejected as exc:
            if getattr(exc, "code", None) not in STALE_CODES:
                raise
        return self.show(mission_id)

    def _adopt_local_supervisor(
        self, *, mission_id: str, payload: dict, cursor: WorkflowCursor,
        reservation: dict, attachment: SupervisorAttachment,
    ) -> dict:
        run_id = str(reservation["run_id"])
        handle = attachment.handle
        run_payload = dict(attachment.run_payload)
        expected_dir = (self.state_root / "runs" / run_id).resolve().as_posix()
        if (
            attachment.mission_id != mission_id
            or attachment.reservation_id != reservation["reservation_id"]
            or attachment.run_node_id != run_id
            or handle.run_node_id != run_id
            or handle.paths.run_dir.resolve().as_posix() != expected_dir
            or run_payload.get("run_dir") != expected_dir
            or run_payload.get("supervisor_pid") != handle.supervisor_pid
            or run_payload.get("engine") != str(payload.get("engine") or "codex")
            or not isinstance(run_payload.get("allocation"), dict)
        ):
            return self._launch_recovery(
                mission_id, cursor,
                "launch attachment identity mismatched its reservation",
            )
        existing_handle = self.registry.get(run_id)
        if existing_handle is not None and (
            existing_handle.supervisor_pid != handle.supervisor_pid
            or existing_handle.paths.run_dir.resolve()
                != handle.paths.run_dir.resolve()
        ):
            return self._launch_recovery(
                mission_id, cursor,
                "ambiguous local launch; process registration conflicts with "
                f"reservation {reservation['reservation_id']}",
            )
        run = self.graph.get(run_id)
        if run is None:
            run = self.graph.put_node(
                "Run", run_payload,
                {"creator": "agentos", "mission": mission_id},
                node_id=run_id,
            )
        if (
            run.type != "Run"
            or run.provenance.get("mission") != mission_id
            or dict(run.payload) != run_payload
        ):
            return self._launch_recovery(
                mission_id, cursor,
                "launch attachment conflicts with the recorded run identity",
            )
        linked = {
            node.id for _, node in self.graph.neighbors(
                mission_id, edge_type="executed_as", direction="out")
        }
        if run.id not in linked:
            self.graph.put_edge(mission_id, run.id, "executed_as")
        self.registry.record(handle)
        try:
            self._observe(
                mission_id, "RUNNING", trigger="launch", cursor=cursor,
                run_id=run.id,
            )
        except WorkflowRejected as exc:
            if getattr(exc, "code", None) not in STALE_CODES:
                raise
        self._resolve_mission_launch(
            str(reservation["reservation_id"]), run.id)
        self._resolve_launch_claim(mission_id, run.id)
        return self.show(mission_id)

    def _converge_mission_launch(
        self, *, mission_id: str, payload: dict, cursor: WorkflowCursor,
        reservation: dict,
    ) -> dict:
        run_id = str(reservation.get("run_id") or "")
        if not run_id:
            return self._launch_recovery(
                mission_id, cursor,
                "launch reservation has no reusable run identity",
            )
        run_dir = self.state_root / "runs" / run_id
        while True:
            current = self._mission_row(mission_id)
            if current["state"] != "APPROVED":
                return self.show(mission_id)
            matches = self.executor.matching_supervisors(
                run_dir=run_dir, mission_id=mission_id,
                reservation_id=str(reservation["reservation_id"]),
                run_node_id=run_id,
            )
            if len(matches) == 1:
                fresh_cursor = self._cursor_for(mission_id, current)
                return self._adopt_local_supervisor(
                    mission_id=mission_id, payload=payload,
                    cursor=fresh_cursor, reservation=reservation,
                    attachment=matches[0],
                )
            if len(matches) > 1:
                return self._launch_recovery(
                    mission_id, self._cursor_for(mission_id, current),
                    "ambiguous local launch; multiple live supervisors match "
                    f"reservation {reservation['reservation_id']}",
                )
            reservation_id = str(reservation["reservation_id"])
            with _ACTIVE_LAUNCH_RESERVATIONS_LOCK:
                active_here = reservation_id in _ACTIVE_LAUNCH_RESERVATIONS
            try:
                owner_pid = int(str(reservation.get("owner") or "").split(":", 1)[0])
            except ValueError:
                owner_pid = -1
            owner_alive = active_here
            if not owner_alive and owner_pid > 0 and owner_pid != os.getpid():
                try:
                    os.kill(owner_pid, 0)
                    owner_alive = True
                except ProcessLookupError:
                    pass
                except PermissionError:
                    owner_alive = True
            if not owner_alive:
                return self._launch_recovery(
                    mission_id, self._cursor_for(mission_id, current),
                    "launch effort ended; no valid local supervisor is "
                    f"observable for reservation {reservation['reservation_id']}",
                )
            time.sleep(_LAUNCH_CONVERGENCE_POLL_SECONDS)

    def _withdraw_engine_reroute_decisions(
        self, mission_id: str, *, reason: str,
    ) -> None:
        """Close only unanswered engine-reroute cards for a recovered episode."""
        for _, decision in self.graph.neighbors(
                mission_id, edge_type="decides", direction="in"):
            if (decision.type != "Decision"
                    or decision.payload.get("kind") != "engine_reroute"
                    or self.graph.neighbors(
                        decision.id, edge_type="answers", direction="in")):
                continue
            answer = self.graph.put_node(
                "Answer", {
                    "choice": "withdrawn", "reason": reason,
                    "approver": "agentos",
                    "reroute_episode": decision.payload.get("reroute_episode"),
                }, {"creator": "agentos"},
            )
            self.graph.put_edge(answer.id, decision.id, "answers")

    def _reroute_decision_records(self, transaction, mission_id):
        from .storage.engine_reroute import decision_records
        return decision_records(transaction, mission_id)

    def _maybe_offer_engine_reroute(
        self, mission_id: str, payload: dict, row: dict, *,
        blocker: str, capabilities: dict[str, dict], now: float | None = None,
    ) -> Node | None:
        """Open one owner-only reroute offer after a full health window."""
        window = policy_mod.get_int("routing.reroute_decision_after_seconds")
        if window == 0:
            return None
        blocked_engine = str(payload.get("engine") or "codex")
        allowed, withheld = self._reroute_candidates(
            payload, blocked_engine, capabilities=capabilities)
        if not allowed and not withheld:
            return None
        offered, paid = reroute_offer(allowed, withheld, paid=self._paid_switch_limit() > 0)
        episode = f"{mission_id}:{blocked_engine}:{row.get('updated_at')}"
        clock = time.time() if now is None else float(now)
        anchor = parse_timestamp(str(row.get("updated_at") or ""))
        anchor_time = anchor.timestamp() if anchor else clock
        created = None
        with self.graph.transaction() as tx:
            from .storage.engine_reroute import episode_matches
            if not episode_matches(tx, mission_id, row):
                return None
            records = self._reroute_decision_records(tx, mission_id)
            current_open = False
            for record in records:
                decision_payload = json.loads(record["payload"])
                if decision_payload.get("kind") != "engine_reroute":
                    continue
                answer_payload = (
                    json.loads(record["answer_payload"])
                    if record["answer_payload"] else None
                )
                same_episode = (
                    decision_payload.get("reroute_episode") == episode)
                if answer_payload is None:
                    if same_episode:
                        current_open = True
                    else:
                        withdrawal = tx.put_node(
                            "Answer", {
                                "choice": "withdrawn",
                                "reason": "withdrawn: engine health episode changed",
                                "approver": "agentos",
                                "reroute_episode": decision_payload.get(
                                    "reroute_episode"),
                            }, {"creator": "agentos"},
                        )
                        tx.put_edge(withdrawal.id, record["id"], "answers")
                elif (same_episode
                      and answer_payload.get("choice") == "keep_waiting"):
                    answered_at = parse_timestamp(
                        str(record["answer_created_at"] or ""))
                    if answered_at:
                        anchor_time = max(anchor_time, answered_at.timestamp())
            if current_open or clock - anchor_time < window:
                return None
            if offered is not None:
                created = tx.put_node(
                    "Decision", self._reroute_decision_payload(
                        payload, episode, blocked_engine, offered,
                        blocker, window, capabilities.get(blocked_engine), paid),
                    {"creator": "agentos", "mission": mission_id},
                )
                tx.put_edge(created.id, mission_id, "decides")
        if created is None:
            self._record_reroute_withheld(
                mission_id, episode, blocked_engine, withheld)
        else:
            self._deliver_reroute_offer(
                created, mission_id, payload,
                capabilities.get(blocked_engine), withheld)
        return created

    def _reroute_decision_payload(
        self, payload, episode, blocked_engine, offered, blocker, window, capability, paid=None,
    ) -> dict:
        capability = capability or {}
        remediation = (
            self._engine_remediation(blocked_engine)
            if capability.get("reason_code") in {"canary_failed", "remote_canary_failed"}
            and self._canary_auth_shaped(capability.get("canary") or {}) else None)
        card = {
            "kind": "engine_reroute",
            "limit_recovery": limit_recovery(blocked_engine, capability, remediation),
            "reroute_episode": episode,
            "blocked_engine": blocked_engine,
            "offered_engine": offered,
            "blocked_reason": blocker,
            "title": f"Re-route this Build to {offered}?",
            "question": (
                f"Keep waiting for {blocked_engine}, or re-route the "
                f"unchanged work to {offered}?"
            ),
            "why_now": (
                f"The approved Build has waited a complete {window}s "
                f"window because {blocked_engine} is not healthy."
            ),
            "options": ["reroute", "keep_waiting"],
            "option_labels": {
                "reroute": f"Re-route to {offered}",
                "keep_waiting": "Keep waiting",
            },
            "option_effects": {
                "reroute": (
                    f"Creates a fresh approved successor on {offered}; "
                    "repository, base, scope, limits, checks, and role "
                    "stay unchanged."
                ),
                "keep_waiting": (
                    f"Keeps the original approval and {blocked_engine} "
                    f"binding; another offer waits at least {window}s."
                ),
            },
            "default": "none — the original Build keeps waiting",
            "consequence_if_ignored": (
                f"The Build remains approved on {blocked_engine}; "
                "Agent OS never re-routes it automatically."
            ),
            "mission_goal": payload.get("goal"),
            "original_mission_digest": mission_digest(payload),
        }
        return card if not paid else {**card, **paid_offer_card(
            offered, blocked_engine, paid, self._paid_switch_limit(), card["option_effects"]["keep_waiting"])}

    def _record_reroute_withheld(
        self, mission_id, episode, blocked_engine, withheld, decision_id=None,
    ) -> None:
        """Name the engines a reroute left out, once per reroute episode."""
        if not withheld:
            return
        kind = "engine_reroute.withheld"
        with self.graph.transaction() as tx:
            if any(event.payload.get("reroute_episode") == episode
                   for event in tx.produced_events(mission_id, kind=kind)):
                return
            event = tx.put_node("Event", {
                "kind": kind, "at": utc_now(), "reroute_episode": episode,
                "blocked_engine": blocked_engine, "decision_id": decision_id,
                "withheld": [dict(entry) for entry in withheld],
            }, {"creator": "agentos"})
            tx.put_edge(mission_id, event.id, "produced")

    def _deliver_reroute_offer(self, decision, mission_id, payload, capability, withheld=()):
        """Send the offer to the owner, or take it when the engine choice was ours.

        A Build that routing placed on its engine itself (engine mix
        execution_mode auto or auto_fallback), whose engine now has no healthy host,
        moves to the offered engine with no card: the system re-makes only a
        choice it made. A successor is explicit, so it never moves again. An
        engine the owner chose, or one that is only cooling down, keeps the
        owner card, and so does an offered engine whose route needs consent.
        Engines the offer left out are named once per reroute episode.
        """
        self._record_reroute_withheld(
            mission_id, decision.payload.get("reroute_episode"),
            decision.payload.get("blocked_engine"), withheld, decision.id)
        if (mission_engine_mix(payload).get("execution_mode") == "explicit" or not no_healthy_host(capability)
                or route_needs_consent(decision.payload.get("offered_engine"))):
            self.notifier.notify(decision)
            return
        from .storage.database import StorageError
        try:
            result = self._answer_engine_reroute(
                decision=decision, mission_id=mission_id, choice="reroute", approver="agentos")
        except (ServiceError, StorageError) as error:
            self._event(mission_id, "engine_reroute.automatic_failed",
                        {"decision_id": decision.id, "error": str(error)[:300]})
            self.notifier.notify(decision)
            return
        self._event(mission_id, "engine_reroute.automatic", {
            "decision_id": decision.id, "successor_mission": result.get("mission_id"),
            "blocked_engine": decision.payload.get("blocked_engine"),
            "offered_engine": decision.payload.get("offered_engine"),
            "reason": (capability or {}).get("reason_code")})

    def _settled_admission_assessment(
        self, mission_id: str, payload: dict, engine_id: str,
        cursor: WorkflowCursor,
    ) -> AdmissionAssessment:
        """Assess admission; a capacity blocker sweeps settled claims once and re-assesses once.

        Capacity a cancelled, finished run still held used to wait for the next
        dispatch pass or an operator's reconcile_stopped call (idea 01M5Z7PK0Z).
        Any other blocker, a legacy store, or a sweep that frees nothing keeps
        the first assessment.
        """
        from .storage import launch_recovery

        def assess() -> AdmissionAssessment:
            return self._admission_assessment(
                mission_id, payload, engine_id,
                run_or_attempt_id=f"{mission_id}:{cursor.version}")
        assessment = assess()
        if (self._native_reconcile is None
                or not launch_recovery.capacity_blocker(assessment.blocker)
                or not launch_recovery.settle_for_dispatch(self._native_reconcile.__self__)):
            return assessment
        return assess()

    def _start_run_admitted(self, *, mission_id: str) -> dict:
        row = self._mission_row(mission_id)
        if row["state"] != "APPROVED":
            raise ServiceError("run.state_invalid", row["state"])
        payload = dict(self.graph.require(mission_id).payload)
        approval_binding.require_launch(self.graph, mission_id, payload, find=self._delivery_approval)
        engine_id = str(payload.get("engine") or "codex")
        cursor = self._cursor_for(mission_id, row)
        assessment = self._settled_admission_assessment(
            mission_id, payload, engine_id, cursor)
        blocker = assessment.blocker
        if (self._native_start_run is not None
                and blocker == "queued: native launch claim already held"):
            return self.show(mission_id)
        capabilities = self.engine_capabilities()
        health_reason = self._engine_health_reason(
            engine_id, capability=capabilities.get(engine_id))
        if blocker:
            health_blocked = blocker == health_reason
            if not health_blocked:
                self._withdraw_engine_reroute_decisions(
                    mission_id,
                    reason="withdrawn: original engine is eligible again",
                )
            if row.get("blocked_reason") != blocker:
                self._observe(
                    mission_id, "APPROVED", trigger="admission",
                    cursor=cursor, blocked=blocker,
                )
                self._enter_queue(
                    mission_id, payload,
                    notify=" disabled or unavailable" not in blocker,
                )
            if health_blocked:
                self._maybe_offer_engine_reroute(
                    mission_id, payload, self._mission_row(mission_id),
                    blocker=blocker, capabilities=capabilities,
                )
            return self.show(mission_id)
        self._withdraw_engine_reroute_decisions(
            mission_id,
            reason="withdrawn: original engine is eligible again",
        )
        if self._native_start_run is not None:
            return self._native_start_run(self, mission_id=mission_id, payload=payload,
                                          cursor=cursor, assessment=assessment)
        adapter = self.engines[engine_id]
        reservation, created = self._reserve_mission_launch(
            mission_id, cursor.version)
        if not created:
            return self._converge_mission_launch(
                mission_id=mission_id, payload=payload, cursor=cursor,
                reservation=reservation,
            )
        reservation_id = str(reservation["reservation_id"])
        with _ACTIVE_LAUNCH_RESERVATIONS_LOCK:
            _ACTIVE_LAUNCH_RESERVATIONS.add(reservation_id)
        self._leave_queue(mission_id)
        repository = payload["repository"]
        run_id = str(reservation["run_id"])
        branch = f"agentos/{run_id[:16]}"
        try:
            # The placement scorer weighs local against every declared
            # remote host by load fraction, then the launch-canary gate
            # proves the exact launch path for the winning (host, engine)
            # pair before this dispatch commits to it; None means local won
            # (or every remote candidate's canary failed and parked its pair).
            lane = MissionService._recorded_lane(self, mission_id, payload=payload)
            workflow_profile = workflow_profiles_mod.lane_profile(lane)
            remote_host = (
                self._select_remote_with_canary(
                    mission_id, engine_id, payload,
                    assessment.running_by_host)
                if workflow_profile.allows_remote_execution else None)
            if remote_host is None and not self._runs_locally(
                    engine_id, payload.get("platform_requirement")):
                blocker = unplaced_reason(
                    engine_id, payload.get("platform_requirement"),
                    remote_only=is_remote_only(adapter))
                self._observe(
                    mission_id, "APPROVED", trigger="admission",
                    cursor=cursor, blocked=blocker,
                )
                self._enter_queue(mission_id, payload, notify=True)
                return self.show(mission_id)
            if remote_host is not None:
                prompt, prompt_ref = self._executor_prompt_with_ref(
                    payload, branch)
                run = self._launch_remote_engine(
                    mission_id=mission_id, payload=payload, host=remote_host,
                    branch=branch, prompt=prompt, prompt_ref=prompt_ref,
                    cursor=cursor)
                self._resolve_mission_launch(
                    reservation["reservation_id"], run.id,
                    expected_run_id=run_id,
                )
                self._resolve_launch_claim(mission_id, run.id)
                return pipeline_recovery.respond(self, mission_id, "start", record=lambda: self._event(
                    run.id, "run.started", {"branch": branch, "engine": engine_id, "host": remote_host.name}))
            manager = self._worktree_manager(repository["root"])
            allocation = manager.allocate(
                run_id=run_id, base_commit=repository["base_commit"],
                branch_name=branch,
            )
            prompt, prompt_ref = self._executor_prompt_with_ref(
                payload, branch)
            run = self._launch_engine(
                mission_id=mission_id, payload=payload,
                allocation=allocation,
                prompt=prompt, trigger="launch", cursor=cursor,
                run_id=run_id,
                reservation_id=str(reservation["reservation_id"]),
                run_extra={"prompt_ref": prompt_ref},
            )
            self._resolve_mission_launch(
                reservation["reservation_id"], run.id)
            self._resolve_launch_claim(mission_id, run.id)
        except WorkflowRejected:
            # The launch lost a race: the mission already moved on. That
            # rejection is the truth; never overwrite the winner with a
            # second, softer transition.
            raise
        except Exception as exc:
            # The launch machinery itself failed — allocation, prompt, argv,
            # sandbox, or spawn. A mission left APPROVED here would be silently
            # re-dispatched forever, so the failure is a lifecycle fact:
            # record it causally, then let the caller see the cause. Only a
            # Fly host lease race queues the Build again instead.
            return self._launch_failed(mission_id, payload, cursor, engine_id, exc)
        finally:
            with _ACTIVE_LAUNCH_RESERVATIONS_LOCK:
                _ACTIVE_LAUNCH_RESERVATIONS.discard(reservation_id)
        return pipeline_recovery.respond(self, mission_id, "start", record=lambda: self._event(
            run.id, "run.started", {"branch": branch, "engine": engine_id, "host": "local"}))

    def _launch_failed(self, mission_id: str, payload: dict, cursor: WorkflowCursor,
                       engine_id: str, exc: Exception) -> dict:
        """Record a failed launch; only a transient host_busy refusal returns."""
        # The claim this attempt won is released so it stops blocking a
        # competing process or a later retry. A Fly host whose lease another
        # holder won after placement is capacity: the Build queues again
        # under the leased reason. The third such refusal in a row, and every
        # other failure, requires recovery naming the code (else the
        # exception type) and re-raises.
        code, host = getattr(exc, "code", None), getattr(exc, "host", "")
        refusals = self._host_busy_refusals(mission_id) + 1 if code == _HOST_BUSY_REFUSAL else 0
        evidence = {"launch_refusal": code, "host": host, "consecutive_refusals": refusals} if refusals else None
        self._release_launch_claim(mission_id)
        if 0 < refusals < _HOST_BUSY_RECOVERY_REFUSALS:
            self._observe(mission_id, "APPROVED", trigger="admission", cursor=cursor,
                          blocked=leased_reason(engine_id, host), detail=evidence)
            self._enter_queue(mission_id, payload, notify=True)
            return self.show(mission_id)
        cause = code if isinstance(code, str) and code else type(exc).__name__
        if refusals:
            cause += f" ({refusals} consecutive refusals on {host})"
        self._observe(mission_id, "RECOVERY_REQUIRED", trigger="launch_failed", cursor=cursor,
                      blocked=f"launch failed: {cause}"[:400], detail=evidence)
        raise exc

    def _host_busy_refusals(self, mission_id: str) -> int:
        """Consecutive host_busy launch refusals this Build has recorded."""
        # Read from the recorded transitions, so the count survives a
        # restart; any transition out of APPROVED (a launch, a recovery)
        # ends the streak.
        streak = 0
        for transition in transition_events(self.graph, mission_id):
            if transition.get("state") != "APPROVED":
                streak = 0
            elif (transition.get("detail") or {}).get("launch_refusal") == _HOST_BUSY_REFUSAL:
                streak += 1
        return streak

    def _enter_queue(
        self, mission_id: str, payload: dict, *, notify: bool = True,
    ) -> None:
        interval = queue_history.enter(self.graph, mission_id, utc_now())
        if interval is None or not notify:
            return
        mission = self.graph.require(mission_id)
        admission = self._admission_projection(mission_id, payload, self._mission_row(mission_id))
        holder = admission.get("holder_ref")
        notification = {"title": f"Queued: {payload.get('goal') or mission_id}",
            "body": f"{payload.get('goal') or mission_id}\nPosition {admission.get('position')} · {admission.get('reason')}" +
                    (f"\nBehind: {holder['label']}" if holder else ""),
            "mission": mission_id, "state": "QUEUED", "transition": interval}
        from .storage.notification_warnings import notify
        notify(self.notifier, mission, {**notification, "event_class": "mission_queued"})

    def _leave_queue(self, mission_id: str) -> None:
        try:
            queue_history.leave(self.graph, mission_id)
        except (AttributeError, TypeError):
            return
    def _assert_canary_profile_binding(
        self, host: RemoteHost, engine_id: str, location: dict,
    ) -> None:
        """A successful launch canary bound this pair's grant digest; the
        real launch must reproduce it. A mismatch is a hard failure, never
        a silent pass."""
        binding = getattr(self, "_remote_canary_bindings", {}).get(
            (host.name, engine_id, self._remote_selection_identities.get(
                id(host), self._remote_registry_identity)))
        observed = (location.get("profile_binding")
                    if isinstance(location, dict) else None)
        if binding is not None and observed != binding:
            raise RemoteError(TransportFailure.refused(
                code="remote.profile_binding_mismatch", host=host.name,
                leg="containment_establishment", engine=engine_id,
                detail="real launch profile grants diverge from the "
                       "canary-bound digest"))

    def _launch_remote_engine(self, *, mission_id: str, payload: dict,
                              host: RemoteHost, branch: str, prompt: str,
                              start_commit: str | None = None,
                              prompt_ref: dict | None = None,
                              cursor: WorkflowCursor | None = None,
                              run_id: str | None = None,
                              run_extra: Mapping[str, object] = _NO_RUN_EXTRA,
                              register: Callable[[Node], None] = _no_register,
                              ) -> Node:
        """Prepare the exact approved base and start the remote supervisor.

        The request is an allowlisted capability packet. Adapters and login
        state are resolved by the remote Agent OS installation, never copied.
        ``register`` observes the recorded Run (the native registry) before
        the mission is observed RUNNING.
        """
        repository = payload["repository"]
        configuration_sources = _remote_launch_configuration(repository, start_commit)
        run_id = _run_identity(run_id)
        remote_state = f"{host.repository_path}/.agentos-remote"
        worktree = f"{remote_state}/worktrees/{run_id}"
        run_dir = f"{remote_state}/runs/{run_id}"
        origin_result = subprocess.run(["/usr/bin/git", "-C", repository["root"],
            "remote", "get-url", "origin"], capture_output=True, text=True, check=False)
        if origin_result.returncode:
            raise RemoteError(TransportFailure.refused(
                code="remote.local_origin_missing", host=host.name,
                leg="transfer", engine=str(payload.get("engine") or "codex")))
        origin = origin_result.stdout.strip()
        prep = ["/bin/sh", "-lc",
            "set -eu; "
            "cd \"$1\"; "
            "test \"$(git remote get-url origin)\" = \"$2\"; "
            "git fetch --no-tags origin \"$3\"; "
            "git cat-file -e \"$4^{commit}\"; "
            "mkdir -p \"$6\" \"$7\"; "
            "git worktree add -b \"$5\" \"$8\" \"$4\"; "
            "test \"$(git -C \"$8\" rev-parse HEAD)\" = \"$4\"", "--",
            host.repository_path, origin, str(repository["base_branch"]),
            str(repository["base_commit"]), branch,
            remote_state + "/worktrees", remote_state + "/runs", worktree]
        prepare_remote_checkout(self, host, prep, origin=origin, repository=repository,
                                branch=branch, worktree=worktree, remote_state=remote_state, mission=payload,
                                start_commit=start_commit)
        allocation = WorktreeAllocation(
            run_id=run_id, repository_root=host.repository_path,
            base_commit=str(repository["base_commit"]), branch_name=branch,
            worktree_path=worktree, created_at=utc_now())
        obligation_block = self._active_obligation_block(
            mission_id=mission_id, payload=payload, allocation=allocation,
            candidate_head=str(repository["base_commit"]))
        if obligation_block is not None:
            prompt = inject_active_obligation_block(prompt, obligation_block)
        from .runner.remote import execution_effort_request, execution_effort_run_fields, start_commit_request
        request = {
            "run_id": run_id, "run_dir": run_dir,
            "repository_path": host.repository_path, "worktree_path": worktree,
            "branch": branch, "base_branch": repository["base_branch"],
            "base_commit": repository["base_commit"], "origin": origin,
            "engine": str(payload.get("engine") or "codex"),
            "model": payload.get("model"), "network": bool(payload.get("network")),
            **execution_effort_request(payload),
            "prompt": prompt, "writable_paths": list(payload.get("writable_paths") or []),
            "dependency_projects": list(dependency_mod.requested_projects(mission_contract(payload).verification_commands)),
            "limits": dict(payload.get("limits") or {}),
            "timeout_seconds": float((payload.get("limits") or {}).get("timeout_seconds", 3600)),
            "configuration_snapshot": configuration_sources, **start_commit_request(start_commit),
        }
        validate_launch_request(request)
        effort_fields = execution_effort_run_fields(request)
        from .runner.remote import launch_remote_mission
        location, claude_fields = launch_remote_mission(self, host, request, mission_id)
        self._assert_canary_profile_binding(
            host, str(request["engine"]), location)
        local_run_dir = self.state_root / "runs" / run_id
        registry_identity = self._remote_selection_identities.pop(
            id(host), self._remote_registry_identity)
        run = self.graph.put_node("Run", {
            "engine": request["engine"], "execution_host": host.name,
            "remote_host": host.to_dict(),
            "remote_registry_identity": registry_identity,
            "verification_receipt_schema": VERIFICATION_RECEIPT_SCHEMA,
            "allocation": allocation.to_dict(), "run_dir": local_run_dir.as_posix(),
            "dependency_runtime_version": dependency_mod.VERSION,
            "remote_location": dict(location), "remote_run_dir": run_dir,
            "configuration_snapshot_sources": configuration_sources,
            **_effective_model_stamp(self.engines.get(request["engine"]), request["model"]),
            **effort_fields, **claude_fields,
            "started_at": utc_now(), "prompt": prompt,
            **({"active_obligation_block": obligation_block}
               if obligation_block is not None else {}),
            "prompt_ref": prompt_ref if prompt_ref is not None else assembled_ref(
                EXECUTOR_PROMPT_TEMPLATE, prompt),
            **run_extra,
        }, {"creator": "agentos", "mission": mission_id}, node_id=run_id)
        self.graph.put_edge(mission_id, run.id, "executed_as")
        register(run)
        self._remote_parking.pop((host.name, request["engine"]), None)
        self._observe(mission_id, "RUNNING", trigger="launch", cursor=cursor,
                      run_id=run.id)
        return run

    def _launch_engine(
        self, *, mission_id: str, payload: dict,
        allocation: WorktreeAllocation, prompt: str,
        trigger: str = "launch", cursor: WorkflowCursor | None = None,
        run_extra: dict | None = None,
        run_id: str | None = None, reservation_id: str | None = None,
        codex_force_fresh_reason: str | None = None,
    ) -> Node:
        """Launch one supervised engine process in `allocation`'s worktree
        with a fresh run_dir; record the Run node + registry row; RUNNING."""
        run_id = run_id or ulid().lower()
        handle, run_payload, codex_execution = self._spawn_local_candidate(
            mission_id=mission_id, payload=payload, allocation=allocation,
            prompt=prompt, run_id=run_id, run_extra=run_extra,
            reservation_id=reservation_id,
            codex_force_fresh_reason=codex_force_fresh_reason,
        )
        return self._register_local_run(
            mission_id=mission_id, run_id=run_id, handle=handle,
            run_payload=run_payload, codex_execution=codex_execution,
            trigger=trigger, cursor=cursor,
        )

    @staticmethod
    def _obligation_binding_digests(
        payload: Mapping[str, object],
    ) -> tuple[str, str | None]:
        """Return the independent goal/dependency bindings for checkpoints."""
        goal_digest = content_digest(payload.get("goal", ""))
        dependency_digest = None
        for key in ("dependency_digest", "dependency_evidence_digest"):
            value = payload.get(key)
            if value is not None:
                dependency_digest = str(value)
                break
        if dependency_digest is None and "dependencies" in payload:
            dependency_digest = content_digest(payload.get("dependencies"))
        return goal_digest, dependency_digest

    @staticmethod
    def _statuses_in_payload(
        payload: Mapping[str, object], *, model_assertion: bool,
    ) -> list[ObligationStatus]:
        """Decode checkpoint records without treating Run prose as mechanics."""
        raw_records: list[object] = []
        if payload.get("schema_version") == ObligationStatus.SCHEMA:
            raw_records.append(payload)
        for key in ("obligation_status", "obligation_statuses"):
            value = payload.get(key)
            if isinstance(value, Mapping):
                raw_records.append(value)
            elif isinstance(value, list):
                raw_records.extend(value)
        checkpoint = payload.get("obligation_checkpoint")
        if isinstance(checkpoint, Mapping):
            values = checkpoint.get("statuses")
            if isinstance(values, list):
                raw_records.extend(values)

        decoded: list[ObligationStatus] = []
        for raw in raw_records:
            if not isinstance(raw, Mapping):
                continue
            try:
                status = ObligationStatus.from_dict(raw)
            except ProtocolError:
                continue
            if model_assertion and status.mechanical:
                # A model-authored Run payload cannot promote its own claim to
                # mechanical evidence merely by setting a boolean.
                status = ObligationStatus.create(
                    obligation_digest=status.obligation_digest,
                    status=status.status, mechanical=False,
                    candidate_head=status.candidate_head,
                    base_commit=status.base_commit,
                    goal_digest=status.goal_digest,
                    dependency_digest=status.dependency_digest,
                    evidence_id=status.evidence_id,
                )
            decoded.append(status)
        return decoded

    def _obligation_statuses(self, mission_id: str) -> list[ObligationStatus]:
        """Read restart-stable checkpoint status from existing graph records."""
        runs = sorted((
            node for _, node in self.graph.neighbors(
                mission_id, edge_type="executed_as", direction="out")
            if node.type == "Run"
        ), key=lambda node: (node.created_at, node.id))
        statuses: list[ObligationStatus] = []
        seen_records: set[str] = set()
        for run in runs:
            statuses.extend(self._statuses_in_payload(
                run.payload, model_assertion=True))
            records = [
                node for _, node in self.graph.neighbors(
                    run.id, edge_type="produced", direction="out")
                if node.type in ("Evidence", "Receipt")
            ]
            records.extend(
                node for _, node in self.graph.neighbors(
                    run.id, edge_type="receipt_of", direction="in")
                if node.type == "Receipt")
            for record in sorted(records,
                                 key=lambda node: (node.created_at, node.id)):
                if record.id in seen_records:
                    continue
                seen_records.add(record.id)
                statuses.extend(self._statuses_in_payload(
                    record.payload, model_assertion=False))
        return statuses

    def _active_obligation_block(
        self, *, mission_id: str, payload: Mapping[str, object],
        allocation: WorktreeAllocation, candidate_head: str | None = None,
    ) -> dict[str, object] | None:
        """Refresh the one execution projection against the live worktree."""
        approved = payload.get("obligation_contract")
        if approved is None:
            # Historical Missions predate mission-obligations.v1. Preserve
            # their launch behavior; current approval rejects this shape.
            return None
        if not isinstance(approved, Mapping):
            raise ProtocolError("mission-obligations.invalid_contract")
        goal_digest, dependency_digest = self._obligation_binding_digests(payload)
        contract = execution_obligation_contract(
            approved, goal_digest=goal_digest,
            dependency_digest=dependency_digest)
        if candidate_head is None:
            candidate_head = self._worktree_manager(
                allocation.repository_root).observe_head(allocation)
        return build_active_obligation_block(
            contract, self._obligation_statuses(mission_id),
            scope="execution", candidate_head=candidate_head,
            base_commit=str(allocation.base_commit), goal_digest=goal_digest,
            dependency_digest=dependency_digest,
        )

    def record_obligation_checkpoint(
        self, run_id: str, statuses: Sequence[Mapping[str, object]],
        *, record_type: str = "Evidence",
    ) -> Node:
        """Append checkpoint facts without changing any lifecycle state."""
        if record_type not in ("Evidence", "Receipt"):
            raise ServiceError("obligation_checkpoint.invalid_record_type",
                               record_type)
        run = self.graph.require(run_id)
        if run.type != "Run":
            raise ServiceError("obligation_checkpoint.run_required", run_id)
        decoded = [ObligationStatus.from_dict(item).to_dict()
                   for item in statuses]
        mission_id = self._mission_for_run(run_id)
        provenance = {"creator": "agentos"}
        if mission_id is not None:
            provenance["mission"] = mission_id
        record = self.graph.put_node(record_type, {
            "effect": "execution_obligation_checkpoint", "run": run_id,
            "obligation_statuses": decoded,
        }, provenance)
        if record_type == "Receipt":
            self.graph.put_edge(record.id, run_id, "receipt_of")
        else:
            self.graph.put_edge(run_id, record.id, "produced")
        return record

    def _spawn_local_candidate(
        self, *, mission_id: str, payload: dict,
        allocation: WorktreeAllocation, prompt: str, run_id: str,
        run_extra: dict | None = None, reservation_id: str | None = None,
        codex_force_fresh_reason: str | None = None,
    ) -> tuple[ProcessHandle, dict, dict[str, object]]:
        """Spawn a supervised candidate; return its handle, Run payload and codex facts."""
        engine_id = str(payload.get("engine") or "codex")
        adapter = self.engines.get(engine_id)
        if adapter is None:
            raise ServiceError("run.unknown_engine", engine_id)
        lane = MissionService._recorded_lane(self, mission_id, payload=payload)
        workflow_profile = workflow_profiles_mod.lane_profile(lane)
        high_error = workflow_profiles_mod.local_adapter_error(lane, engine_id, adapter)
        if high_error is not None:
            raise ServiceError(high_error, engine_id)
        limits = payload.get("limits") or {}
        run_dir = (self.state_root / "runs" / run_id).resolve()
        from .runner.process import RunPaths
        # Engines embedding prompts in argv need the real file before preparation.
        paths = RunPaths(run_dir)
        run_dir.mkdir(parents=True, exist_ok=False)
        paths.prompt.write_text(prompt, encoding="utf-8")
        obligation_block = self._active_obligation_block(
            mission_id=mission_id, payload=payload, allocation=allocation)
        codex_execution: dict[str, object] = {}
        codex_tools = (LocalCodexTools(self.graph, self.state_root, mission_id, run_id, adapter)
                       if engine_id == "codex" else None)
        if engine_id == "codex":
            codex_execution = self._codex_execution_plan(
                mission_id=mission_id, payload=payload, allocation=allocation,
                run_dir=run_dir, prior_ref=dict(run_extra or {}),
                adapter=adapter, force_fresh_reason=("tool_interrupt_enforce"
                    if codex_tools.mode == "enforce" else codex_force_fresh_reason),
            )
        explicit_model = str(payload["model"]) if payload.get("model") else None
        claude_tools = (LocalClaudeTools(self.graph, self.state_root, mission_id, run_id, adapter)
                        if engine_id == "claude" else None)
        local_tools = codex_tools or claude_tools
        prepare = local_tools.prepare if local_tools is not None else adapter.prepare_run
        egress_policy = _execution_egress(payload, workflow_profile)
        try:
            prepared, configuration = _prepared_launch(allocation.worktree_path, lambda: prepare(RunContext(
                worktree=Path(allocation.worktree_path),
                run_dir=run_dir,
                prompt_path=paths.prompt,
                model=explicit_model,
                network=bool(payload.get("network")),
                effort=payload.get("execution_effort"),
                execution_mode=(str(codex_execution["execution_mode"])
                                if codex_execution else None),
                session_id=(str(codex_execution["resume_session_id"])
                            if codex_execution.get("resume_session_id")
                            else None),
                codex_session_home=(
                    Path(str(codex_execution["codex_session_home"]))
                    if codex_execution else None),
                egress=egress_policy,
                dependency_projects=dependency_mod.requested_projects(mission_contract(payload).verification_commands),
            )))
        except AdapterError as exc:
            raise ServiceError(exc.code, exc.detail) from exc
        from .runner.sandbox import high_assurance_launch_refusal
        refusal = (high_assurance_launch_refusal(prepared.argv)
                   if workflow_profile.name == workflow_profiles_mod.HIGH_ASSURANCE else None)
        if refusal is not None:
            raise ServiceError("run.high_assurance_sandbox_missing", f"{engine_id}: {refusal}")
        argv = list(prepared.argv)
        environment = dict(prepared.environment)
        credential_environment_keys = _credential_environment_keys(adapter, environment)
        execution_admission = inspect_launch(
            mission_id=mission_id, payload=payload,
            workflow_mode=str(lane["workflow_mode"]),
            workflow_profile=dict(lane["workflow_profile"]),
            run_id=run_id, engine=engine_id, run_dir=run_dir,
            worktree=Path(allocation.worktree_path), argv=argv,
            environment=environment,
            engine_hosts=tuple(getattr(adapter, "egress_hosts", ())),
            egress_policy=egress_policy, limits=dict(limits),
            credential_environment_keys=credential_environment_keys,
        )
        admission_evidence = self.graph.put_node("Evidence", {
            "kind": "execution_admission",
            **execution_admission,
        }, {"creator": "agentos", "mission": mission_id})
        self.graph.put_edge(mission_id, admission_evidence.id, "produced")
        if not execution_admission["decision"]["admitted"]:
            raise ServiceError(
                "run.high_assurance_admission_refused",
                canonical_json(execution_admission["decision"]["refusals"]),
            )
        started_at = utc_now()
        run_payload = {
            "engine": engine_id,
            "verification_receipt_schema": VERIFICATION_RECEIPT_SCHEMA,
            "dependency_runtime_version": dependency_mod.VERSION,
            "allocation": allocation.to_dict(),
            "run_dir": run_dir.as_posix(),
            "started_at": started_at,
            "workflow_profile": dict(lane["workflow_profile"]),
            "execution_admission": execution_admission,
            "configuration_snapshot": configuration,
            "spawn_gate_wait_seconds": 0.0,
            # durable copy — the supervisor deletes the prompt file at
            # run end; replay/audit needs what the engine was actually told
            "prompt": prompt,
            **_effective_model_stamp(adapter, explicit_model),
            **(run_extra or {}),
            **(local_tools.run_fields() if local_tools is not None else {}),
            "effective_execution_effort": prepared.effective_execution_effort,
            **({"active_obligation_block": obligation_block}
               if obligation_block is not None else {}),
        }
        def spawn() -> ProcessHandle:
            _launch_configuration(lambda: verify_prepared_configuration(configuration, allocation.worktree_path, prepared))
            launch_kwargs = {
                "run_node_id": run_id, "run_dir": run_dir,
                "argv": argv,
                "cwd": Path(allocation.worktree_path), "prompt": prompt,
                "environment": environment,
                "timeout_seconds": float(limits.get("timeout_seconds", 3600)),
                "stdin_mode": prepared.stdin_mode,
                "setup_artifacts": prepared.setup_artifacts,
                "resource_limits": execution_admission["requested_resource_limits"],
                "credential_environment_keys": credential_environment_keys,
            }
            if obligation_block is not None:
                launch_kwargs["obligation_block"] = obligation_block
            if local_tools is not None:
                launch_kwargs.update(local_tools.launch_options(run_payload))
            if reservation_id is not None:
                launch_kwargs["attachment"] = {
                    "mission_id": mission_id,
                    "reservation_id": reservation_id,
                    "run_node_id": run_id,
                    "run_payload": run_payload,
                }
            return self.executor.launch(**launch_kwargs)

        spawn_stagger = prepared.spawn_gap_seconds
        if spawn_stagger > 0:
            handle, spawn_gate_wait_seconds = gated_spawn(
                state_root=self.state_root, engine_id=engine_id,
                gap_seconds=spawn_stagger, spawn=spawn,
            )
        else:
            handle = spawn()
            spawn_gate_wait_seconds = 0.0
        run_payload["supervisor_pid"] = handle.supervisor_pid
        run_payload["spawn_gate_wait_seconds"] = spawn_gate_wait_seconds
        return handle, run_payload, codex_execution

    def _register_local_run(
        self, *, mission_id: str, run_id: str, handle: ProcessHandle,
        run_payload: dict, codex_execution: dict[str, object],
        trigger: str = "launch", cursor: WorkflowCursor | None = None,
    ) -> Node:
        """Register a spawned candidate (or cohort winner) and transition to RUNNING.
        The next poll observes even an already-finished candidate's outcome."""
        run = self.graph.put_node("Run",
            {
                # Preserve attachment identity and codex resumption facts.
                **run_payload,
                **({key: codex_execution.get(key) for key in (
                    "execution_mode", "resume_fallback_reason",
                    "resume_session_id",
                )} if codex_execution else {}),
            },
            {"creator": "agentos", "mission": mission_id},
            node_id=run_id,
        )
        self.graph.put_edge(mission_id, run.id, "executed_as")
        handle = ProcessHandle(
            run_node_id=run.id, supervisor_pid=handle.supervisor_pid,
            paths=handle.paths,
        )
        self.registry.record(handle)
        # `launch` from APPROVED, `fix_run` from VERIFYING/REVIEWING — the same
        # spawn machinery, two genuinely different causes.
        self._observe(mission_id, "RUNNING", trigger=trigger, cursor=cursor,
                      run_id=run.id)
        return run

    @staticmethod
    def _codex_binding(
        mission_id: str, payload: dict, allocation: WorktreeAllocation,
        adapter,
    ) -> dict[str, object]:
        return {
            "mission_id": mission_id,
            "approved_digest": mission_digest(payload),
            "repository_root": str(allocation.repository_root),
            "worktree_path": str(allocation.worktree_path),
            "branch_name": str(allocation.branch_name),
            "base_commit": str(allocation.base_commit),
            "provider": str(getattr(adapter, "provider_id", "codex")),
            "model": adapter.effective_model(
                str(payload["model"]) if payload.get("model") else None),
            "effective_effort": adapter.effective_effort(
                str(payload["execution_effort"])
                if payload.get("execution_effort") else None),
        }

    def _codex_execution_plan(
        self, *, mission_id: str, payload: dict,
        allocation: WorktreeAllocation, run_dir: Path, prior_ref: dict,
        adapter, force_fresh_reason: str | None = None,
    ) -> dict[str, object]:
        """Derive a restart-stable fresh/resume decision from durable state."""
        binding = self._codex_binding(mission_id, payload, allocation, adapter)
        prior_ids = [str(prior_ref.get(key) or "")
                     for key in ("fix_of", "continuation_of")
                     if prior_ref.get(key)]
        reason = force_fresh_reason
        prior_run = None
        if reason is None:
            if len(prior_ids) != 1:
                reason = ("not_corrective" if not prior_ids
                          else "corrective_lineage_ambiguous")
            else:
                prior_run = self.graph.get(prior_ids[0])
                if prior_run is None or prior_run.type != "Run":
                    reason = "prior_run_missing"
        manifest = None
        if reason is None and prior_run is not None:
            if prior_run.provenance.get("mission") != mission_id:
                reason = "mission_id_mismatch"
        if reason is None and prior_run is not None:
            try:
                previous_allocation = WorktreeAllocation.from_dict(
                    dict(prior_run.payload["allocation"]))
            except Exception:
                reason = "prior_allocation_malformed"
            else:
                comparisons = (
                    (previous_allocation.repository_root,
                     binding["repository_root"], "repository_root_mismatch"),
                    (previous_allocation.worktree_path,
                     binding["worktree_path"], "worktree_mismatch"),
                    (previous_allocation.branch_name,
                     binding["branch_name"], "branch_mismatch"),
                    (previous_allocation.base_commit,
                     binding["base_commit"], "base_commit_mismatch"),
                )
                for observed, current, mismatch in comparisons:
                    if observed != current:
                        reason = mismatch
                        break
        if reason is None and prior_run is not None:
            try:
                prior_dir = Path(str(
                    prior_run.payload.get("run_dir") or "")).resolve(strict=True)
                prior_dir.relative_to(
                    (self.state_root / "runs").resolve(strict=True))
                if Path(str(prior_run.payload.get("run_dir") or "")).is_symlink():
                    raise ValueError("symlink")
                manifest_path = prior_dir / "codex-session.json"
                if manifest_path.is_symlink():
                    raise ValueError("symlink")
                if manifest_path.stat().st_size > 64 * 1024:
                    reason = "session_manifest_malformed"
                    raw_manifest = ""
                else:
                    raw_manifest = manifest_path.read_text(encoding="utf-8")
            except (RuntimeError, ValueError):
                reason = "session_path_escaped"
            except OSError:
                reason = "session_manifest_missing"
            if reason is None:
                try:
                    loaded = json.loads(raw_manifest)
                    manifest = loaded if isinstance(loaded, dict) else None
                except json.JSONDecodeError:
                    reason = "session_manifest_malformed"
            if reason is None and manifest is None:
                reason = "session_manifest_malformed"
            if reason is None and manifest.get("schema_version") != 1:
                reason = "session_manifest_malformed"
            if reason is None and manifest.get("status") != "active":
                reason = "session_superseded"
        if reason is None and manifest is not None:
            previous_binding = manifest.get("binding")
            if not isinstance(previous_binding, dict):
                reason = "session_binding_mismatch"
            else:
                expected = {
                    "mission_id": "mission_id_mismatch",
                    "repository_root": "repository_root_mismatch",
                    "worktree_path": "worktree_mismatch",
                    "branch_name": "branch_mismatch",
                    "base_commit": "base_commit_mismatch",
                    "provider": "provider_mismatch",
                    "model": "model_mismatch",
                    "effective_effort": "effort_mismatch",
                    # Model and effort are digest-bound. Compare their explicit
                    # identities first so unrelated content drift lands here.
                    "approved_digest": "approved_digest_mismatch",
                }
                for field, mismatch in expected.items():
                    if previous_binding.get(field) != binding[field]:
                        reason = mismatch
                        break
        session_home = run_dir / "codex-home"
        session_id = None
        if reason is None and manifest is not None:
            session_id = manifest.get("session_id")
            if not adapter.valid_session_id(session_id):
                reason = ("session_id_missing" if session_id is None
                          else "session_id_malformed")
            raw_home = manifest.get("session_home")
            if reason is None and not isinstance(raw_home, str):
                reason = "session_home_missing"
            if reason is None:
                try:
                    candidate = Path(raw_home).resolve(strict=True)
                    runs_root = (self.state_root / "runs").resolve(strict=True)
                    candidate.relative_to(runs_root)
                    if Path(raw_home).is_symlink():
                        raise ValueError("symlink")
                    session_home = candidate
                except (OSError, RuntimeError, ValueError):
                    reason = "session_home_escaped"
            if reason is None:
                material_reason, relative = adapter.validate_session_material(
                    session_home, str(session_id))
                if material_reason:
                    reason = material_reason
                elif manifest.get("session_path") != relative:
                    reason = "session_material_malformed"
        mode = "resumed" if reason is None else "fresh"
        if mode == "fresh":
            session_home = run_dir / "codex-home"
            session_id = None
        return {
            "execution_mode": mode,
            "resume_fallback_reason": reason,
            "resume_session_id": session_id,
            "codex_session_home": session_home.as_posix(),
        }

    def poll(self, *, mission_id: str) -> dict:
        """Drive the tail of the pipeline from observed facts. Polling never
        advances state by itself — only completed commands and observations do.

        A poll that loses its compare-and-swap is a NO-OP, not an error: the
        mission moved on under it, the newer truth stands, and the next poll
        reads fresh state. The rejection itself is the reducer's, and it wrote
        nothing and emitted no effects before returning here.
        """
        row = self._mission_row(mission_id)
        if row["state"] == "RUNNING":
            try:
                self._poll_running(row)
            except WorkflowError as exc:
                if exc.code not in STALE_CODES:
                    raise
        return self.show(mission_id)

    @staticmethod
    def _bounded_run_tail(path: Path, limit: int) -> str:
        try:
            with path.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                size = stream.tell()
                stream.seek(max(0, size - limit))
                return stream.read(limit).decode("utf-8", errors="replace")
        except OSError:
            return ""

    def _record_executor_decision_ledger(
        self, mission_id: str, run: Node, final_message: str, *, changed: bool,
    ) -> Node:
        """Append canonical harness framing for a successful Run once."""
        parsed = canonical_executor_protocol(final_message, changed=changed)
        prompt_ref = run.payload.get("prompt_ref")
        payload = {
            "schema": EXECUTOR_DECISION_LEDGER_SCHEMA,
            "run": run.id,
            **parsed,
            "source_final_message_digest": (
                "sha256:" + hashlib.sha256(final_message.encode("utf-8")).hexdigest()),
            "executor_prompt_ref": (
                copy.deepcopy(dict(prompt_ref)) if isinstance(prompt_ref, Mapping) else None),
        }
        from .storage.service_observations import record_executor_ledger
        return record_executor_ledger(self.graph, mission_id, run.id, payload)

    def _record_choices_audit(
        self, mission: Node, run: Node, allocation: WorktreeAllocation,
        ledger: Node, *, base_commit: str, head_commit: str,
        manifest_digest: str, manifest_payload: dict,
        binding_review: Node | None = None,
    ) -> Node:
        return choices_auditor_mod.record_choices_audit(
            graph=self.graph, mission=mission, run=run,
            worktree_path=allocation.worktree_path, ledger=ledger,
            base_commit=base_commit, head_commit=head_commit,
            manifest_digest=manifest_digest,
            manifest_payload=manifest_payload,
            transports=list(self.transports.values()),
            stream_dir=(Path(str(run.payload.get("run_dir") or ""))
                        / "choices-audit"),
            binding_review=binding_review,
        )

    def _prior_choices_audit(self, run: Node) -> dict | None:
        """The newest completed choices audit already recorded for this run.

        Present only when this run is reviewed again (the first pass records
        its audit after the binding review), so the reviewer starts from the
        recorded pushback instead of excavating it across rounds. None — the
        common first-pass case — leaves the review packet byte-identical.
        """
        audit = choices_audit([
            node for _, node in self.graph.neighbors(
                run.id, edge_type="produced", direction="out")
            if node.type == "Evidence"
        ])
        if audit is None or audit.payload.get("status") != "completed":
            return None
        return dict(audit.payload)

    def _review_capture_arguments(self, run_id: str) -> dict:
        return {"prompt_capture": self._prompt_capture_factory(run_id)}

    def _prior_finding_frontier(self, mission_id: str) -> dict | None:
        """The newest finding frontier any binding review of this mission recorded.

        Repair rounds arrive as fresh Runs on the same Mission, so the
        lineage is read across the Mission's runs rather than one run's own
        reviews. None — the first round — leaves the review packet and the
        recorded verdict byte-identical to today's.
        """
        recorded = [
            review
            for _, run in self.graph.neighbors(
                mission_id, edge_type="executed_as", direction="out")
            if run.type == "Run"
            for _, review in self.graph.neighbors(
                run.id, edge_type="reviewed_by", direction="out")
            if (review.type == "Review" and is_binding_review(review.payload)
                and isinstance(review.payload.get("finding_frontier"), Mapping)
                and review.payload["finding_frontier"].get("schema")
                == FRONTIER_SCHEMA)
        ]
        newest = max(
            recorded, key=lambda node: (node.created_at, node.id), default=None)
        return dict(newest.payload["finding_frontier"]) if newest else None

    def _attempt_choices_audit(self, *args, **kwargs) -> Node | None:
        """Audit disclosed choices only; faults never control workflow."""
        if len(args) >= 4:
            ledger = args[3]
            if ledger is None:
                return None
            payload = getattr(ledger, "payload", {})
            if payload.get("no_decisions") is True or not payload.get("entries"):
                return None
        try:
            return MissionService._record_choices_audit(
                self, *args, **kwargs)
        except Exception:
            return None

    def _no_changes_sentinel(self, run: Node) -> str | None:
        """Read an optional legacy no-change reason from executor output.

        Reads the run's stdout tail the same way
        `_record_terminal_engine_quota` reads it for quota classification:
        the adapter's `parse_stream` first, with the raw tail as a fallback
        for adapters that never populate `final_message`.

        The sole caller has already observed an empty diff. This prose never
        controls classification and never overrides a real diff.
        """
        engine = str(run.payload.get("engine") or "")
        run_dir = Path(str(run.payload.get("run_dir") or ""))
        stdout_tail = self._bounded_run_tail(
            run_dir / "stdout", QUOTA_TEXT_TAIL_CHARS)
        text = stdout_tail
        adapter = self.engines.get(engine)
        if adapter is not None:
            try:
                final_message = adapter.parse_stream(stdout_tail).final_message
            except Exception:
                final_message = None
            if final_message:
                text = final_message
        matches = _NO_CHANGES_SENTINEL.findall(text)
        if not matches:
            return None
        return matches[-1].strip()[:400]

    def _settle_already_satisfied_claim(
        self, mission_id: str, run: Node, allocation: WorktreeAllocation,
        payload: dict, reason: str, *, cursor: WorkflowCursor | None,
    ) -> None:
        """Mechanically verify an empty successful candidate before settling.

        This replays the mission's own `verification_commands` against the
        worktree, already sitting at `base_commit` since the diff is empty.
        All-pass records
        an Evidence node and settles ALREADY_SATISFIED; any failing
        observation, or a mission that declared no verification_commands at
        all, refuses the settlement and lands FAILED instead — an unverified
        claim is not a pass. A check cell that cannot run the replay parks
        the Build RECOVERY_REQUIRED instead of judging the claim.
        """
        base_commit = allocation.base_commit
        changed_manifest = manifest_mod.generate_manifest(
            allocation.worktree_path, base_commit, base_commit)
        manifest_payload = changed_manifest.to_dict()
        verification_commands = payload.get("verification_commands") or []
        observations: list[dict] = []
        all_ok = bool(verification_commands)
        try:
            # The same runner as CandidatePipeline._contained_verification: a
            # host without its own boundary replays on a Fly check cell.
            runner = fly_verify_mod.verification_runner(
                output_root=Path(str(run.payload["run_dir"])) / "verification",
                worktree=allocation.worktree_path,
                repository_root=getattr(allocation, "repository_root", None),
                operation_factory=partial(VerificationOperation, self, run.id),
            )
            completed = False
            try:
                for argv in verification_commands:
                    observation = runner.run(
                        argv=list(argv), cwd=Path(allocation.worktree_path),
                        base_commit=changed_manifest.base_commit,
                        head_commit=changed_manifest.head_commit,
                        manifest_digest=changed_manifest.digest,
                        manifest=manifest_payload,
                        network=bool(payload.get("network")),
                    )
                    observations.append(observation.to_dict())
                    all_ok = all_ok and observation.ok
                completed = True
            finally:
                close = getattr(runner, "close", None)
                if close is not None:
                    close(completed=completed)
        except (fly_verify_mod.CheckCellError, RemoteError) as exc:
            # Infrastructure, not the claim, failed: park it named, never
            # reject the claim on a cell that could not run its commands.
            reason_code = candidate_pipeline_mod.VERIFICATION_UNAVAILABLE
            self._event(run.id, "verification.infrastructure_unavailable", {
                "reason": reason_code, "error": str(exc)[:400],
                "head_commit": changed_manifest.head_commit})
            code = str(getattr(exc, "code", None) or exc)[:200]
            self._observe(mission_id, "RECOVERY_REQUIRED",
                          trigger="inspection_failed", cursor=cursor,
                          blocked=f"{reason_code}: {code}")
            return
        if all_ok:
            evidence = self.graph.put_node(
                "Evidence",
                MissionService._evidence_payload(
                    self, run, allocation,
                    base_commit=changed_manifest.base_commit,
                    head_commit=changed_manifest.head_commit,
                    manifest_digest=changed_manifest.digest,
                    manifest_payload=manifest_payload,
                    manifest_summary=changed_manifest.summary,
                    observations=observations,
                    passed=True,
                    criteria_coverage=payload.get("criteria_coverage"),
                    already_satisfied_claim={
                        "reason": reason,
                        "verified_by": (
                            "replayed verification_commands against "
                            "base_commit"
                        ),
                    },
                ),
                {"creator": "agentos", "mission": mission_id},
            )
            self.graph.put_edge(run.id, evidence.id, "produced")
            self._observe(mission_id, "ALREADY_SATISFIED",
                          trigger="already_satisfied", cursor=cursor,
                          blocked=reason)
            return
        if not verification_commands:
            detail = "mission declares no verification_commands to replay"
        else:
            detail = verification_failure_text(observations)
        self._observe(
            mission_id, "FAILED", trigger="already_satisfied_claim_rejected",
            cursor=cursor,
            blocked=(
                f"already-satisfied claim rejected (claimed: {reason[:200]}): "
                + detail
            )[:2000],
        )

    def _record_quota_observation(
        self, observation: dict, *, run_id: str | None = None,
        once_per_execution: bool = False,
    ) -> tuple[Node, dict] | None:
        """Append one already-classified capacity fact and refresh the
        resident newest-per-engine table.

        Shared by every quota source — execution outcomes, reviewer turns,
        planning turns — so each records through exactly one lineage and
        doctor/admission see one consistent picture regardless of which
        pipeline stage observed the signal.
        """
        recorded = record_quota_event(self.graph, observation, run_id=run_id,
                                      once_per_execution=once_per_execution)
        if recorded is None:
            return None
        self._engine_quota_observations = self._newest_quota_rows(
            getattr(self, "_engine_quota_observations", {}),
            {str(observation["engine"]): recorded[1]},
            getattr(self, "_engine_quota_injected", {}),
        )
        return recorded

    def _record_terminal_engine_quota(
        self, run: Node, outcome: dict,
    ) -> tuple[Node, dict] | None:
        """Classify and append at most one capacity fact for a local Run."""
        if any(
            str(event.payload.get("source") or "").startswith("execution.")
            for event in self.graph.produced_events(run.id, kind="engine.quota")
        ):
            return None
        engine = str(run.payload.get("engine") or "")
        if not engine:
            return None
        observed_at = time.time()
        parsed = parse_timestamp(str(outcome.get("observed_at") or ""))
        if parsed is not None:
            observed_at = parsed.timestamp()
        succeeded = outcome.get("status") == "succeeded"
        stderr = ""
        errors: tuple[object, ...] = ()
        if not succeeded:
            run_dir = Path(str(run.payload.get("run_dir") or ""))
            stderr = self._bounded_run_tail(
                run_dir / "stderr", QUOTA_TEXT_TAIL_CHARS)
            adapter = self.engines.get(engine)
            if adapter is not None:
                stdout = self._bounded_run_tail(
                    run_dir / "stdout", QUOTA_TEXT_TAIL_CHARS)
                try:
                    summary = adapter.parse_stream(stdout)
                    errors = tuple(
                        (getattr(summary, "errors", ()) or ())[
                            :QUOTA_MAX_ERROR_FIELDS]
                    )
                except Exception:
                    errors = ()
        observation = classify_engine_quota(
            engine, succeeded=succeeded,
            exit_code=outcome.get("provider_exit_code"),
            stderr_tail=stderr,
            error_fields=tuple(
                str(value)[-QUOTA_ERROR_FIELD_CHARS:] for value in errors),
            observed_at=observed_at, source="execution",
        )
        if observation is None:
            return None
        return self._record_quota_observation(
            observation, run_id=run.id, once_per_execution=True)

    def _poll_running(self, row: dict) -> None:
        mission_id = row["mission_id"]
        # The version this poll OBSERVED. Everything the poll concludes is
        # compare-and-swapped against it, so a poll that started before a
        # cancellation cannot land its conclusion after one.
        cursor = self._cursor_for(mission_id, row)
        # A Build that ended meanwhile still records how its run ended; every
        # conclusion is compare-and-swapped against this stale cursor and
        # refused (tools/postgres_run_observation_checks.py, terminal-stale).
        current = self._maybe_mission_row(mission_id)
        if (current and current["state"] in FINAL_STATES
                or self._owns_running_build(mission_id, row["run_id"], cursor)):
            self._advance_running(mission_id, row, cursor)

    def _advance_running(self, mission_id: str, row: dict, cursor: WorkflowCursor) -> None:
        # Only the run's load may repeat; everything after it may have effects.
        run = retry_advance_preparation(
            self, mission_id, lambda: self.graph.require(row["run_id"]),
            lambda: self._owns_running_build(mission_id, row["run_id"], cursor))
        if run is None:
            return
        observe_local_claude(self.graph, mission_id, run.id, run.payload)
        if run.payload.get("execution_host", "local") != "local":
            self._poll_remote_running(row, run, cursor)
            return
        allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
        manager = self._worktree_manager(allocation.repository_root)
        if run.payload.get("prepared_candidate"):
            self._resume_prepared_candidate(
                mission_id, run, allocation, manager, cursor)
            return
        handle = self.registry.get(run.id)
        if handle is None:
            self._record_run_usage(run)
            self._observe(mission_id, "RECOVERY_REQUIRED",
                          trigger="supervisor_lost", cursor=cursor,
                          blocked="process record missing")
            return
        outcome = handle.outcome()
        if outcome is None:
            if not self.executor.supervisor_alive(handle):
                self._record_run_usage(run)
                self._observe(mission_id, "RECOVERY_REQUIRED",
                              trigger="supervisor_lost", cursor=cursor,
                              blocked="supervisor died without outcome")
                self.registry.mark(run.id, "lost")
                return
            # A bare PID check cannot tell a live supervisor from a PID the
            # OS recycled for an unrelated process after a worker restart.
            # Cross-check the run's own recorded exec-stable identity
            # (pid+pgid+sid+started_at) before trusting continuity; no
            # recorded identity (older/attachment-less runs) falls back to
            # the PID-only signal above.
            recorded_identity = load_recorded_identity(
                handle.paths.run_dir, run_node_id=run.id,
                pid=handle.supervisor_pid)
            if (recorded_identity is not None
                    and not identity_still_matches(
                        handle.supervisor_pid, recorded_identity)):
                self._record_run_usage(run)
                self._observe(mission_id, "RECOVERY_REQUIRED",
                              trigger="supervisor_lost", cursor=cursor,
                              blocked="supervisor pid identity no longer "
                                      "matches recorded attachment")
                self.registry.mark(run.id, "lost")
                return
            self._midrun_checkpoint(mission_id, run, allocation, manager, handle,
                                    cursor)
            return
        self.registry.mark(run.id, "finished")
        self._record_terminal_engine_quota(run, outcome)
        self._record_run_usage(run)
        self._event(run.id, "run.finished", _run_finished_event(
            outcome, run.payload.get("execution_admission")))
        status = outcome.get("status")
        if status != "succeeded":
            if (run.payload.get("execution_mode") == "resumed"
                    and self._codex_resume_rejected(run)):
                try:
                    self._start_codex_resume_fallback(
                        mission_id, run, allocation, cursor)
                except Exception as exc:
                    self._event(run.id, "session.resume_fallback_failed", {
                        "reason": "provider_rejected",
                        "failure": str(getattr(
                            exc, "code", type(exc).__name__))[:120],
                    })
                    self._observe(
                        mission_id, "RECOVERY_REQUIRED",
                        trigger="supervisor_lost", cursor=cursor,
                        blocked="fresh fallback after rejected resume failed")
                return
            if status == "cancelled":
                # Observed, not commanded: the supervisor reports the run was
                # cancelled out of band; `cancel` is the operator's verb.
                self._observe(mission_id, "CANCELLED", trigger="run_cancelled",
                              cursor=cursor, blocked=f"run.{status}")
            else:
                self._observe(
                    mission_id, "FAILED", trigger="provider_failed",
                    cursor=cursor,
                    blocked=self._local_provider_failed_reason(
                        outcome, handle.paths.run_dir))
            return
        self._finalize_succeeded_run(mission_id, run, allocation, manager,
                                     cursor=cursor)

    def _finalize_succeeded_run(self, mission_id, run, allocation, manager, *,
                                cursor) -> None:
        """Shape the candidate head, then hand the SAME allocation to the
        identity bind. This is the one place a succeeded local run enters
        verification, so the shaping-before-bind ordering is structural."""
        from .upstream_integration import advance
        if not self._owns_running_build(mission_id, run.id, cursor):
            return
        if advance(self, mission_id, run, allocation, manager, cursor):
            return
        if not self._ensure_head_subject_compliant(
            mission_id, run, allocation, manager, cursor=cursor
        ):
            return
        self._verify_and_review(mission_id, run, allocation, manager,
                                cursor=cursor)

    def _codex_resume_rejected(self, run: Node) -> bool:
        adapter = self.engines.get(str(run.payload.get("engine") or ""))
        detector = getattr(adapter, "resume_rejected", None)
        if detector is None:
            return False
        run_dir = Path(str(run.payload.get("run_dir") or ""))
        try:
            stdout = (run_dir / "stdout").read_text(
                encoding="utf-8", errors="replace")
            stderr = (run_dir / "stderr").read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            return False
        return bool(detector(stdout, stderr))

    def _start_codex_resume_fallback(
        self, mission_id: str, rejected_run: Node,
        allocation: WorktreeAllocation, cursor: WorkflowCursor,
    ) -> None:
        """Replace one provider-rejected resume with one contained fresh run."""
        mission = self.graph.require(mission_id)
        payload = dict(mission.payload)
        ancestry = {
            key: rejected_run.payload[key]
            for key in (
                "fix_of", "fix_attempt", "fix_cause", "continuation_of",
                "continuation_attempt", "continuation_cause",
            ) if key in rejected_run.payload
        }
        ancestry["resume_fallback_of"] = rejected_run.id
        fallback = self._launch_engine(
            mission_id=mission_id, payload=payload, allocation=allocation,
            prompt=str(rejected_run.payload.get("prompt") or ""),
            trigger="reconcile", cursor=cursor, run_extra=ancestry,
            codex_force_fresh_reason="provider_rejected",
        )
        self.graph.put_edge(fallback.id, rejected_run.id, "derived_from")
        self._event(rejected_run.id, "session.resume_rejected", {
            "fallback_run_id": fallback.id,
            "reason": "provider_rejected",
        })

    def _ensure_head_subject_compliant(
        self,
        mission_id: str,
        run: Node,
        allocation: WorktreeAllocation,
        manager: WorktreeManager,
        cursor: WorkflowCursor | None = None,
    ) -> bool:
        """Harness seam: shape locally finalized candidate heads before binding.

        - Skips entirely when HEAD equals allocation.base_commit (approved base
          is never amended, even if its own subject is over the limit).
        - Uses fallback order delivery.title -> goal -> mission id.
        - Records harness.shaped_subject on amend.
        - On any exception records harness.shape_subject_failed, fails the run
          with blocked reason run.subject_shaping_failed, and never lets an
          unshaped head reach the identity bind.
        """
        try:
            head = manager.observe_head(allocation)
            if head == allocation.base_commit:
                return True
            mission = self.graph.require(mission_id)
            payload = dict(mission.payload)
            delivery = payload.get("delivery")
            delivery_title = None
            if isinstance(delivery, dict):
                delivery_title = delivery.get("title")
            fallback = delivery_title or payload.get("goal") or mission_id
            fallback_str = str(fallback) if fallback is not None else mission_id
            old_head = head
            new_head = manager.ensure_head_subject_compliant(allocation, fallback_str)
            if new_head != old_head:
                self._event(run.id, "harness.shaped_subject", {
                    "old_head": old_head,
                    "new_head": new_head,
                    "fallback": fallback_str,
                })
            return True
        except Exception as exc:
            try:
                self._event(run.id, "harness.shape_subject_failed", {
                    "error": str(exc)[:400],
                    "code": getattr(exc, "code", type(exc).__name__),
                })
            except Exception:
                pass
            try:
                c = cursor if cursor is not None else self._cursor(mission_id)
            except Exception:
                c = None
            self._observe(
                mission_id, "FAILED", trigger="provider_failed", cursor=c,
                blocked="run.subject_shaping_failed",
            )
            return False

    # Alias for test import flexibility
    ensure_head_subject_compliant = _ensure_head_subject_compliant
    ensure_local_head_subject_compliant = _ensure_head_subject_compliant

    def _remote_host(self, name: str) -> RemoteHost:
        for host in self.remote_hosts:
            if host.name == name: return host
        raise RemoteError(TransportFailure.refused(
            code="remote.host_removed", host=name, leg="transfer"))

    def _remote_host_for_run(self, run: Node) -> RemoteHost:
        """Resolve immutable launch connection data for in-flight work."""
        embedded = run.payload.get("remote_host")
        if embedded is not None:
            return RemoteHost.from_dict(embedded)
        # Historical in-flight Runs used the service-start registry tuple.
        return self._remote_host(str(run.payload["execution_host"]))

    def _mark_remote_supervisor(self, run: Node, status: str | None) -> None:
        """Mirror an observed remote outcome onto the run's registry row."""
        if status in (None, "running") or run.payload.get(
                "execution_host", "local") == "local":
            return
        self.registry.mark(run.id, {"cancelled": "stopped",
                                    "lost": "lost"}.get(status, "finished"))

    def _owns_running_build(self, mission_id: str, run_id: str, cursor: WorkflowCursor) -> bool:
        """Whether an advance still owns the RUNNING Build it observed.

        A remote adoption reconciles the Build onto a new Run and rereads it;
        by then the current run's advance may already have committed
        verify_begin. Acting on that reread asked VERIFYING -> VERIFYING via
        verify_begin (transition.wrong_trigger) after touching the candidate
        under verification (2026-11-08), so an advance that lost its Run,
        state or version stands down before it touches anything.
        """
        row = self._maybe_mission_row(mission_id)
        return bool(row and row["state"] == "RUNNING" and row.get("run_id") == run_id
                    and row.get("workflow_version", 0) == cursor.version)

    def _poll_remote_running(self, row: dict, run: Node, cursor: WorkflowCursor | None) -> None:
        from .remote_poll import poll
        from .runner.remote import poll_remote_claude
        poll_remote_claude(self, run)
        poll(self, row, run, cursor)

    def _midrun_checkpoint(
        self, mission_id: str, run: Node, allocation: WorktreeAllocation,
        manager: WorktreeManager, handle: ProcessHandle,
        cursor: WorkflowCursor | None = None,
    ) -> None:
        # Liveness, not judgment: independent of every mechanical/model check
        # below (and of fast_path, which skips those) — a wedged executor is
        # equally real on a fast-path mission.
        self._check_wedged_idle(mission_id, run, handle)
        mission = self.graph.require(mission_id)
        payload = dict(mission.payload)
        try:
            stats = manager.observe_candidate_stats(allocation)
        except GitInspectionError as exc:
            # The live envelope cannot be judged from a partial observation.
            # Record it and skip this poll: the checkpoint is advisory and by
            # design never cancels a run, and nothing downstream consumes these
            # stats, so no reviewer or delivery effect can follow from them.
            self._record_inspection_failure(
                run.id, exc, stage="midrun_checkpoint", once=True)
            return
        # --- Mechanical checks first. Writable-path and 2x runaway violations
        #     stop; sub-2x overages are recorded and keep running. ---
        threshold_stats = MissionService._checkpoint_threshold_stats(
            payload, allocation.worktree_path, stats)
        live = overseer_mod.check_live(mission=payload, stats=threshold_stats)
        lane = MissionService._recorded_lane(
            self, mission_id, payload=payload)
        fast_path = lane["workflow_mode"] == "fast"
        path_reasons = [
            reason for reason in live.reasons
            if reason.startswith("writable_paths.violation")
        ]
        blocking_reasons = (
            path_reasons if fast_path
            else list(live.reasons) if live.hard_violation else []
        )
        if blocking_reasons:
            self._event(run.id, "overseer.hard_violation", {
                "reasons": blocking_reasons})
            try:
                self.executor.cancel(handle)
            except Exception:
                self.executor.cancel(handle, force=True)
            self.registry.mark(run.id, "stopped")
            self._record_run_usage(run)
            wrote_outside = bool(path_reasons)
            self._observe(
                mission_id, "RECOVERY_REQUIRED",
                trigger="path_violation" if wrote_outside else "hard_violation",
                cursor=cursor,
                blocked=("writable-path violation: " if wrote_outside
                         else "hard size violation: ")
                + ";".join(blocking_reasons)[:300],
            )
            return
        if fast_path:
            return
        if not live.ok:
            self._event(run.id, "overseer.envelope_observed", {"reasons": live.reasons})
        # --- Model judgment checkpoint (independent of the mechanical checks;
        #     never stops the run — off-track only raises a Decision). ---
        self._checkpoint_review(mission_id, run, allocation, manager, payload)

    @staticmethod
    def _observe_candidate_stats(manager: WorktreeManager, allocation: WorktreeAllocation) -> dict:
        return manager.observe_candidate_stats(allocation)

    @staticmethod
    def _checkpoint_threshold_delta(
        payload: dict, worktree_path: str, raw_delta: int,
    ) -> int:
        """The number a checkpoint size threshold compares against: an
        admitted move-only mission measures novel lines, not the real delta."""
        if payload.get("deliverable_class") != MOVE_ONLY_DELIVERABLE_CLASS:
            return raw_delta
        move_map = payload.get("move_map")
        if not isinstance(move_map, dict):
            return raw_delta
        return count_novel_lines(move_map, worktree_path)

    @staticmethod
    def _checkpoint_threshold_stats(
        payload: dict, worktree_path: str, stats: dict,
    ) -> dict:
        """`stats`, or a threshold-only substitute: `stats` itself is never
        mutated, so the real delta still lands in evidence unchanged."""
        raw_delta = int(stats.get("lines_added", 0)) + int(stats.get("lines_removed", 0))
        threshold_delta = MissionService._checkpoint_threshold_delta(
            payload, worktree_path, raw_delta)
        if threshold_delta == raw_delta:
            return stats
        return {**stats, "lines_added": threshold_delta, "lines_removed": 0}

    def _record_size_advisory(
        self, mission_id: str, run: Node,
        envelope: overseer_mod.EnvelopeAssessment, stats: dict,
    ) -> None:
        """Append one run-linked fact for each distinct sub-2× overage."""
        payload = {
            "schema": "size-overage-advisory.v1",
            "classification": "advisory",
            "mission_id": mission_id,
            "run_id": run.id,
            "observed": {
                "files": envelope.observed_files,
                "diff_lines": envelope.observed_diff_lines,
            },
            "approved": {
                "files": envelope.max_files,
                "diff_lines": envelope.max_diff_lines,
            },
            "exceeded": list(envelope.exceeded),
            "stats": copy.deepcopy(stats),
            "envelope": envelope.to_dict(),
        }
        if any(
            node.type == "Evidence"
            and node.payload.get("schema") == payload["schema"]
            and node.payload.get("envelope") == payload["envelope"]
            for _, node in self.graph.neighbors(
                run.id, edge_type="produced", direction="out")
        ):
            return
        evidence = self.graph.put_node(
            "Evidence", payload, {"creator": "overseer", "mission": mission_id})
        self.graph.put_edge(run.id, evidence.id, "produced")

    def _checkpoint_review(
        self, mission_id: str, run: Node, allocation: WorktreeAllocation,
        manager: WorktreeManager, payload: dict,
    ) -> None:
        """Judge the live in-progress diff at the 40% and 75% diff-budget
        thresholds. Fires at most twice per run, idempotent across polls, and
        NEVER cancels the run — an off-track verdict raises a Decision only."""
        max_diff = int((payload.get("limits") or {}).get("max_diff_lines", 0) or 0)
        if not max_diff:
            return
        completed = self._completed_checkpoints(run.id)
        if len(completed) >= 2:
            return
        try:
            if manager.observe_head(allocation) != allocation.base_commit:
                return
        except GitInspectionError as exc:
            self._record_inspection_failure(
                run.id, exc, stage="checkpoint_review", once=True)
            return
        # Real, untruncated line delta — the ONLY value the thresholds compare
        # against. Truncation lives inside diff_text, never in line_delta.
        try:
            live_diff = manager.observe_live_diff(allocation)
        except GitInspectionError as exc:
            # No checkpoint reviewer is invoked from an incomplete live
            # observation: an unreadable worktree must never be presented as a
            # small, on-track diff. Recorded once per (stage, code) so a
            # persistent failure is visible without flooding the poll loop.
            self._record_inspection_failure(
                run.id, exc, stage="checkpoint_review", once=True)
            return
        # Threshold comparisons measure this value; the Event/Review/Decision
        # payloads below still record live_diff.line_delta/stats() unchanged,
        # so the real delta always lands in evidence for the record.
        threshold_delta = MissionService._checkpoint_threshold_delta(
            payload, allocation.worktree_path, live_diff.line_delta)
        threshold = None
        for ratio_pct, ratio in ((40, overseer_mod.CHECKPOINT_FLOOR_RATIO),
                                 (75, overseer_mod.CHECKPOINT_SECOND_RATIO)):
            if ratio_pct not in completed and threshold_delta >= ratio * max_diff:
                threshold = ratio_pct
                break
        if threshold is None:
            return
        # Observe-only trajectory prefix scoring: independent of the
        # mid_run_reviews policy below and of everything that follows it —
        # it never raises a Decision, never touches blocked text, and never
        # affects this checkpoint's own on/off-track Review.
        self._checkpoint_trajectory_score(
            mission_id, run, payload, threshold, live_diff)
        # Policy OFF (default): audit Event only — never a Review/Decision.
        # The Event is the idempotence key so thresholds do not re-fire each poll.
        if not policy_mod.get_bool("checkpoint.mid_run_reviews"):
            self._event(run.id, "overseer.checkpoint_observed", {
                "threshold": threshold,
                "line_delta": live_diff.line_delta,
                "enabled": False,
                "policy": "checkpoint.mid_run_reviews",
            })
            return
        preset = snapshot_role(phase="review")
        mix = mission_engine_mix(payload)
        verdict = overseer_mod.checkpoint_review(
            mission=payload, worktree_path=allocation.worktree_path,
            live_diff=live_diff.diff_text, live_stats=live_diff.stats(),
            review_transports=self._review_transports(
                str(payload.get("engine") or "codex"),
                preferred=(mix.get("review")
                           or self._preferred_review_engine()),
                allow_same_vendor=workflow_profiles_mod.lane_profile(
                    self._recorded_lane(mission_id, payload=payload)).allows_same_vendor_review),
            reviewer_preset=preset,
            stream_dir=Path(str(run.payload["run_dir"])) / "checkpoint",
            **MissionService._review_capture_arguments(self, run.id),
        )
        if verdict.outcome is overseer_mod.CheckpointOutcome.UNAVAILABLE:
            # No reviewer produced a verdict — record the failure and ignore it.
            # No Review node is written, so the threshold may be retried next
            # poll (transient transport errors deserve another attempt).
            self._event(run.id, "overseer.checkpoint_incomplete", {
                "threshold": threshold, "fallback_from": verdict.fallback_from,
            })
            return
        review = self.graph.put_node(
            "Review",
            {
                "checkpoint": True,
                "checkpoint_threshold": threshold,
                "outcome": verdict.outcome.value,
                "on_track": verdict.on_track,
                "review_prompt": getattr(verdict, "prompt_ref", None),
                "concerns": verdict.concerns,
                "notes": verdict.notes,
                "reviewer_engine": verdict.reviewer_engine,
                "requested_reviewer_engine": mix.get("review"),
                "requested_reviewer_mode": mix.get("review_mode"),
                "reviewer_preset_id": verdict.reviewer_preset_id,
                "reviewer_preset_version": verdict.reviewer_preset_version,
                "reviewer_preset_digest": verdict.reviewer_preset_digest,
                "fallback_from": verdict.fallback_from,
                "stats": live_diff.stats(),
            },
            {"creator": "overseer", "model": verdict.reviewer_engine},
        )
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        self._event(run.id, "overseer.checkpoint_reviewed", {
            "threshold": threshold, "on_track": verdict.on_track,
            "reviewer_engine": verdict.reviewer_engine,
        })
        if verdict.on_track:
            return
        # Off-track: set blocked text and raise a Decision — but leave the run
        # RUNNING and alive. An already-open cancel_run-style Decision
        # suppresses ONLY the duplicate Decision; the blocked text still names
        # this checkpoint's concerns.
        concerns_text = "; ".join(verdict.concerns)
        if not self._set_blocked(
            mission_id, ("checkpoint off-track: " + concerns_text)[:200], run_id=run.id,
        ):
            return
        if self._open_drift_decision(mission_id):
            return
        decision = self.graph.put_node(
            "Decision",
            {
                "title": f"Mid-run checkpoint flagged this run off-mission ({threshold}%)",
                "why_now": concerns_text,
                "options": ["cancel_run", "let_finish"],
                "default": "let_finish (a judgment checkpoint never cancels a run)",
                "consequence_if_ignored": "run continues to its budget",
                "stats": live_diff.stats(),
            },
            {"creator": "overseer", "mission": mission_id},
        )
        self.graph.put_edge(decision.id, mission_id, "decides")
        self.notifier.notify(decision)

    #: Idempotence-only marker (never a judgment) for a threshold whose one
    #: allowed trajectory-scoring attempt produced no usable score: absent
    #: scorer, scorer exception, or a non-finite/out-of-type result.
    CHECKPOINT_TRAJECTORY_UNAVAILABLE_EVENT = "overseer.checkpoint_trajectory_unavailable"
    #: Credential-free Evidence schema for one successful attempt.
    CHECKPOINT_TRAJECTORY_SCORE_SCHEMA = "agentos-checkpoint-trajectory-score.v1"

    def _checkpoint_trajectory_score(
        self, mission_id: str, run: Node, payload: dict, threshold: int,
        live_diff,
    ) -> None:
        """At most one aggregate GradeScorer attempt per (run, threshold),
        reusing the Best-of-N context-first prompt pattern and the
        configured continuous `self.review_scorer`. Purely observational:
        never raises a Decision or notification, never changes mission
        state, blocked text, or the checkpoint Review recorded alongside
        it. A degraded attempt (no scorer configured, a scorer exception,
        or an invalid result) is recorded once as an idempotence marker so
        this threshold is never retried."""
        if threshold in self._completed_trajectory_scores(run.id):
            return
        mission_context = (
            f"Mission goal: {payload.get('goal', '')}\n"
            f"Mission outcome: {payload.get('outcome', '')}\n"
            f"Included scope: {list(payload.get('included_scope') or [])}\n"
            f"Excluded scope: {list(payload.get('excluded_scope') or [])}\n"
        )
        prompt = best_of_n_mod.build_checkpoint_trajectory_prompt(
            mission_context=mission_context,
            success_criteria=list(payload.get("success_criteria") or []),
            executor_output=live_diff.diff_text,
        )
        scorer = self.review_scorer
        score = best_of_n_mod.score_checkpoint_trajectory(scorer, prompt)
        if score is None:
            self._event(run.id, self.CHECKPOINT_TRAJECTORY_UNAVAILABLE_EVENT,
                        {"threshold": threshold})
            return
        evidence = self.graph.put_node(
            "Evidence",
            {
                "schema": self.CHECKPOINT_TRAJECTORY_SCORE_SCHEMA,
                "mission_id": mission_id,
                "run_id": run.id,
                "checkpoint_threshold": threshold,
                "expected_score": score,
                "observed_prefix_digest": content_digest(live_diff.diff_text),
                "observed_prefix_lines": live_diff.line_delta,
                "scorer_identity": {
                    "model": scorer.model,
                    "configuration_digest": content_digest({
                        "endpoint": scorer.endpoint,
                        "model": scorer.model,
                        "grade_token_ids": scorer.grade_token_ids or {},
                    }),
                },
                "prompt_digest": content_digest(prompt),
                "at": utc_now(),
                "stats": live_diff.stats(),
            },
            {"creator": "overseer", "mission": mission_id},
        )
        self.graph.put_edge(run.id, evidence.id, "produced")

    def _completed_trajectory_scores(self, run_id: str) -> set[int]:
        """Which checkpoint thresholds already made their one allowed
        trajectory-scoring attempt for this run — success (Evidence) or
        degradation (Event) both count, so a degraded attempt is never
        retried. Graph-backed, so a reconstructed service sees the same
        answer as the service that made the attempt."""
        done: set[int] = set()
        for _, node in self.graph.neighbors(
            run_id, edge_type="produced", direction="out",
        ):
            if (node.type == "Evidence"
                    and node.payload.get("schema")
                    == self.CHECKPOINT_TRAJECTORY_SCORE_SCHEMA
                    and isinstance(node.payload.get("checkpoint_threshold"), int)):
                done.add(int(node.payload["checkpoint_threshold"]))
            elif (node.type == "Event"
                    and node.payload.get("kind")
                    == self.CHECKPOINT_TRAJECTORY_UNAVAILABLE_EVENT
                    and isinstance(node.payload.get("threshold"), int)):
                done.add(int(node.payload["threshold"]))
        return done

    def _completed_checkpoints(self, run_id: str) -> set[int]:
        """Which checkpoint thresholds already produced a Review or (when
        mid-run reviews are policy-disabled) an audit Event for this run —
        the idempotence key, read from graph facts (not memory), so a
        restarted service never re-reviews the same threshold."""
        done: set[int] = set()
        for _, node in self.graph.neighbors(
            run_id, edge_type="reviewed_by", direction="out",
        ):
            if node.type == "Review" and node.payload.get("checkpoint"):
                threshold = node.payload.get("checkpoint_threshold")
                if isinstance(threshold, int):
                    done.add(threshold)
        for _, node in self.graph.neighbors(
            run_id, edge_type="produced", direction="out",
        ):
            if (node.type == "Event"
                    and node.payload.get("kind") == "overseer.checkpoint_observed"
                    and isinstance(node.payload.get("threshold"), int)):
                done.add(int(node.payload["threshold"]))
        return done

    def _open_drift_decision(self, mission_id: str) -> bool:
        for _, node in self.graph.neighbors(mission_id, edge_type="decides", direction="in"):
            if node.type != "Decision" or "cancel_run" not in (node.payload.get("options") or []):
                continue
            answered = self.graph.neighbors(node.id, edge_type="answers", direction="in")
            if not answered:
                return True
        return False

    def _check_wedged_idle(self, mission_id: str, run: Node, handle: ProcessHandle) -> None:
        """Advisory liveness check: an executor whose stdout size and
        process-group CPU time are both exactly flat across
        the configured number of consecutive samples raises a Decision —
        it NEVER cancels, kills, or fails the run. Cancellation happens only
        if a human answers the Decision with cancel_run, through the
        existing generic answer handler."""
        from .detectors import idle_sample
        observation = idle_sample(self.registry, run, handle, executor_cpu_sample)
        if observation is None:
            return
        sample, output_bytes, interval, threshold = observation
        if not sample.wedged:
            return
        if self._wedged_idle_already_raised(run.id):
            return
        windows = sample.window_deltas[-threshold:]
        idle_seconds = interval * len(windows)
        why_now = (
            f"executor produced no stdout and no process CPU time for "
            f"~{idle_seconds:.0f}s across {len(windows)} consecutive "
            f"poll samples (stdout {output_bytes if output_bytes is not None else 0} "
            f"bytes, mission {mission_id}, run {run.id})"
        )
        self._event(run.id, "overseer.wedged_idle_detected", {
            "idle_windows": len(windows),
            "stdout_bytes": output_bytes if output_bytes is not None else 0,
        })
        if not self._set_blocked(mission_id, ("wedged-idle: " + why_now)[:200], run_id=run.id):
            return
        if self._open_drift_decision(mission_id):
            return
        decision = self.graph.put_node(
            "Decision",
            {
                "kind": "wedged_idle",
                "run_id": run.id,
                "title": "Executor looks wedged-idle — no output or CPU progress",
                "why_now": why_now,
                "options": ["cancel_run", "let_finish"],
                "default": "let_finish (wedged-idle detection never cancels a run)",
                "consequence_if_ignored": "run continues to its budget",
            },
            {"creator": "overseer", "mission": mission_id},
        )
        self.graph.put_edge(decision.id, mission_id, "decides")
        self.notifier.notify(decision)

    def _wedged_idle_already_raised(self, run_id: str) -> bool:
        """Once per run, ever — including after the Decision is answered:
        a run that stays wedged after `let_finish` must not re-raise every
        repeated polls forever."""
        return bool(self.graph.produced_events(
            run_id, kind="overseer.wedged_idle_detected"))

    def _guard_amendment_candidate(self, *, decision: Node,
            mission_id: str | None) -> tuple[dict, Node, WorktreeAllocation,
                                              WorktreeManager, str, dict]:
        """Resolve and freeze the candidate facts shared by every answer path.

        This deliberately runs before interpreting the answer choice: neither
        rejection nor a future option may append an Answer for a candidate
        other than the clean, exact candidate shown to the operator.
        """
        if not mission_id:
            raise ServiceError("amendment.mission_missing")
        row = self._mission_row(mission_id)
        if row["state"] != "WAITING" or row["run_id"] != decision.payload.get("run_id"):
            raise ServiceError("amendment.run_mismatch")
        run = self.graph.require(str(decision.payload["run_id"]))
        allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
        manager = self._worktree_manager(allocation.repository_root)
        # An answer may only be recorded against the exact clean candidate the
        # operator was shown. An unobservable candidate cannot be confirmed as
        # that one, so no Answer is appended.
        try:
            head = manager.observe_head(allocation)
            stats = manager.observe_candidate_stats(allocation)
            dirty = manager.is_dirty(allocation)
        except GitInspectionError as exc:
            self._record_inspection_failure(
                run.id, exc, stage="amendment_answer")
            raise ServiceError(
                "amendment.candidate_inspection_failed", exc.code) from exc
        if (dirty or head != decision.payload.get("head_commit")
                or stats != decision.payload.get("stats")):
            raise ServiceError("amendment.worktree_changed")
        return row, run, allocation, manager, head, stats

    def _request_envelope_amendment(
        self, mission_id: str, mission: Node, run: Node,
        allocation: WorktreeAllocation, head: str, stats: dict,
        network_assessment: overseer_mod.NetworkEnvelopeAssessment,
        cursor: WorkflowCursor | None = None,
    ) -> None:
        existing = [node for _, node in self.graph.neighbors(
            mission_id, edge_type="decides", direction="in")
            if node.type == "Decision"
            and node.payload.get("kind") == "envelope_amendment"
            and node.payload.get("run_id") == run.id]
        if existing:
            self._observe(
                mission_id, "WAITING", trigger="amendment_requested",
                cursor=cursor, blocked="awaiting envelope-amendment decision")
            return
        original = copy.deepcopy(dict(mission.payload))
        original_envelope = mission_authority_envelope(original)
        denied = str(network_assessment.denied_destination)
        allowed = list(network_assessment.allowed)
        proposed_destinations = allowed + ([denied] if denied not in allowed else [])
        proposed_envelope = copy.deepcopy(original_envelope)
        proposed_envelope["network_destinations"] = (
            authority_envelope_with_destinations(
                original, proposed_destinations)["network_destinations"])
        effective = copy.deepcopy(original)
        effective["authority_envelope"] = proposed_envelope
        decision_payload = {
            "kind": "envelope_amendment",
            "title": ("Approve widened network allowlist for "
                      f"{str(original.get('goal', 'mission'))[:70]}"),
            "why_now": ("Verification needed a literal IP/loopback destination "
                        "outside the approved kernel-enforced subset."),
            "rationale": (
                f"The sandbox denied {denied}; authorize exactly that "
                "enforceable destination and no other authority."),
            "options": ["approve_amendment", "reject_amendment"],
            "default": "verification and delivery remain blocked",
            "consequence_if_ignored": "the exact run waits without expansion",
            "dimension": "network_destinations",
            "denied_destination": denied,
            "original_envelope": original_envelope,
            "proposed_envelope": proposed_envelope,
            "original_digest": mission_digest(original),
            "effective_digest": mission_digest(effective),
            "effective_mission": effective,
            "stats": copy.deepcopy(stats),
            "base_commit": allocation.base_commit,
            "head_commit": head,
            "mission_id": mission_id,
            "run_id": run.id,
        }
        decision_payload[approval_binding.BINDING_FIELD] = approval_binding.issue(
            approval_binding.amendment_action_digest(decision_payload))
        decision = self.graph.put_node(
            "Decision", decision_payload,
            {"creator": "agentos", "mission": mission_id})
        self.graph.put_edge(decision.id, mission_id, "decides")
        self.notifier.notify(decision)
        self._event(run.id, "overseer.envelope_amendment_requested", {
            "decision_id": decision.id,
            "effective_digest": decision_payload["effective_digest"],
            "denied_destination": denied,
        })
        evidence = self.graph.put_node("Evidence", {
            "schema": "authority-envelope-denial.v2",
            "mission_id": mission_id,
            "run_id": run.id,
            "dimension": "network_destinations",
            "denied_destination": denied,
            "declared_allowed": allowed,
            "enforced_subset": list(network_assessment.enforced_subset),
            "decision_id": decision.id,
        }, {"creator": "agentos", "mission": mission_id})
        self.graph.put_edge(run.id, evidence.id, "produced")
        self._observe(
            mission_id, "WAITING", trigger="amendment_requested",
            cursor=cursor, blocked="awaiting envelope-amendment decision")

    def _answer_envelope_amendment(
        self, *, decision: Node, mission_id: str | None,
        choice: str, approver: str,
    ) -> dict:
        row, run, allocation, manager, head, stats = (
            self._guard_amendment_candidate(
                decision=decision, mission_id=mission_id))
        assert mission_id is not None
        approval_binding.require_amendment(decision, mission_id=mission_id, run_id=run.id,
                                           base_commit=allocation.base_commit, head_commit=head, stats=stats)
        cursor = self._cursor_for(mission_id, row)
        if choice == "reject_amendment":
            answer = self.graph.put_node(
                "Answer", {"choice": choice, "approver": approver},
                {"creator": approver})
            self.graph.put_edge(answer.id, decision.id, "answers")
            self._command(
                mission_id, "FAILED", trigger="amendment_rejected",
                cursor=cursor, actor=approver,
                blocked="envelope amendment rejected")
            return self.show(mission_id)
        mission = self.graph.require(mission_id)
        original = copy.deepcopy(dict(mission.payload))
        if decision.payload.get("mission_id") != mission_id:
            raise ServiceError("amendment.mission_mismatch")
        if mission_digest(original) != decision.payload.get("original_digest"):
            raise ServiceError("amendment.original_digest_mismatch")
        if (mission_authority_envelope(original)
                != decision.payload.get("original_envelope")):
            raise ServiceError("amendment.original_envelope_mismatch")
        proposed_envelope = decision.payload.get("proposed_envelope")
        if not isinstance(proposed_envelope, dict):
            raise ServiceError("amendment.malformed")
        effective = copy.deepcopy(original)
        effective["authority_envelope"] = copy.deepcopy(proposed_envelope)
        if (effective != decision.payload.get("effective_mission")
                or mission_digest(effective)
                != decision.payload.get("effective_digest")):
            raise ServiceError("amendment.effective_digest_mismatch")
        if allocation.base_commit != decision.payload.get("base_commit"):
            raise ServiceError("amendment.base_commit_mismatch")
        changed = copy.deepcopy(original)
        changed["authority_envelope"] = copy.deepcopy(
            decision.payload.get("original_envelope"))
        if (set(proposed_envelope) != set(changed["authority_envelope"])
                or any(proposed_envelope[key] != changed["authority_envelope"][key]
                       for key in proposed_envelope
                       if key != "network_destinations")):
            raise ServiceError("amendment.authority_changed")
        amendment = {key: copy.deepcopy(decision.payload.get(key)) for key in (
            "original_digest", "effective_digest", "original_envelope",
            "proposed_envelope", "dimension", "denied_destination", "stats",
            "base_commit", "head_commit", "mission_id", "run_id")}
        amendment["decision_id"] = decision.id
        answer = self.graph.put_node("Answer", {
            "choice": choice,
            "approver": approver,
            "effective_digest": decision.payload["effective_digest"],
            "base_commit": allocation.base_commit,
            "run_id": run.id,
            "head_commit": head,
        }, {"creator": approver})
        self.graph.put_edge(answer.id, decision.id, "answers")
        self._event(run.id, "overseer.envelope_amendment_approved", amendment)
        self._verify_and_review(
            mission_id, run, allocation, manager,
            payload_override=effective, amendment=amendment,
            cursor=cursor, verify_trigger="amendment_approved",
            verify_actor=approver)
        return self.show(mission_id)

    def _verify_and_review(
        self, mission_id: str, run: Node, allocation: WorktreeAllocation,
        manager: WorktreeManager, *, payload_override: dict | None = None,
        amendment: dict | None = None, cursor: WorkflowCursor | None = None,
        verify_trigger: str = "verify_begin", verify_actor: str = "agentos",
    ) -> None:
        """Run verification and review admission, failing closed on inspection."""
        from .storage.pipeline_restart import advancing
        with advancing(run.id):
            try:
                adapter = getattr(self, "engines", {}).get(str(run.payload.get("engine") or ""))
                stdout_path = (
                    Path(str(run.payload.get("run_dir") or "")) / "stdout")
                try:
                    stdout = stdout_path.read_text(
                        encoding="utf-8", errors="replace")
                except OSError:
                    stdout = ""
                summary = None
                try:
                    summary = adapter.parse_stream(stdout) if adapter else None
                    final_message = str(
                        getattr(summary, "final_message", None) or "")
                except Exception:
                    # Provider exit and the observed candidate are authoritative.
                    # A stream parser failure cannot discard useful work.
                    final_message = ""
                changed = (manager.observe_head(allocation)
                           != allocation.base_commit or manager.is_dirty(allocation))
                incomplete = executor_incomplete_observation(
                    final_message,
                    background_task_killed_after_final=bool(getattr(
                        summary, "background_task_killed_after_final", False)),
                )
                if incomplete is not None:
                    self._event(run.id, "run.incomplete", {  # report: failing checks for a re-plan
                        "reason": incomplete["reason"], "detail": incomplete["detail"],
                        "report": final_message[-4000:]})
                    corrective_replan_mod.record_executor_incomplete(
                        self, mission_id, blocked=incomplete["blocked"],
                        cursor=cursor)
                    return
                ledger = MissionService._record_executor_decision_ledger(
                    self, mission_id, run, final_message, changed=changed)
                # Class-qualified so lightweight pipeline test doubles can keep
                # calling this method unbound.
                with pipeline_recovery.interruption(self, mission_id, run):
                    MissionService._verify_and_review_inner(
                        self, mission_id, run, allocation, manager,
                        payload_override=payload_override, amendment=amendment,
                        cursor=cursor, verify_trigger=verify_trigger,
                        verify_actor=verify_actor, decision_ledger=ledger)
            except GitInspectionError as exc:
                MissionService._record_inspection_failure(
                    self, run.id, exc, stage="verify_and_review")
                self._observe(
                    mission_id, "RECOVERY_REQUIRED", trigger="inspection_failed",
                    cursor=cursor,
                    blocked=exc.blocking_reason("candidate inspection failed"),
                )

    def _verify_and_review_inner(
        self, mission_id: str, run: Node, allocation: WorktreeAllocation,
        manager: WorktreeManager, *, payload_override: dict | None = None,
        amendment: dict | None = None, cursor: WorkflowCursor | None = None,
        verify_trigger: str = "verify_begin", verify_actor: str = "agentos",
        decision_ledger: Node | None = None,
    ) -> None:
        """Apply the candidate pipeline's typed results, then review.

        The CandidatePipeline owns admission through verification and never
        touches the reducer; every lifecycle transition it decides comes back
        as a typed result that this consumer applies through the reducer
        verbs before continuing into review admission and delivery.
        """
        mission = self.graph.require(mission_id)
        payload = copy.deepcopy(payload_override or dict(mission.payload))
        from .candidate_pipeline_factory import for_service
        pipeline = for_service(self,MissionService,mission_id,run,allocation,manager,payload,
            amendment=amendment,verify_trigger=verify_trigger,verify_actor=verify_actor)
        admission = pipeline.admit()
        if admission.advisory is not None:
            MissionService._record_size_advisory(
                self, mission_id, run, admission.advisory.envelope,
                admission.advisory.stats)
        if admission.disposition is not None:
            route = admission.disposition
            self._observe(mission_id, route.target_state,
                          trigger=route.trigger, cursor=cursor,
                          blocked=route.blocked)
            return
        # Entering verification is an observation when the pipeline reached
        # it on its own, and a command when an operator's amendment answer or
        # pipeline resume put it here.
        enter = admission.enter_verifying
        enter_verifying = (self._command if enter.trigger in COMMAND_TRIGGERS
                           else self._observe)
        enter_verifying(mission_id, enter.target_state, trigger=enter.trigger,
                        cursor=cursor, actor=enter.actor)
        outcome = pipeline.verify()
        if outcome.kind == candidate_pipeline_mod.NO_CHANGE_SETTLE:
            MissionService._settle_already_satisfied_claim(
                self, mission_id, run, allocation, payload,
                outcome.settle_reason, cursor=cursor)
            return
        latest = {"outcome": outcome}

        def audit_candidate(binding_review: Node | None = None) -> Node | None:
            bound = latest["outcome"]
            return MissionService._attempt_choices_audit(
                self, mission, run, allocation, decision_ledger,
                base_commit=bound.changed_manifest.base_commit,
                head_commit=bound.changed_manifest.head_commit,
                manifest_digest=bound.changed_manifest.digest,
                manifest_payload=bound.manifest_payload,
                binding_review=binding_review,
            )

        def apply_route(result) -> bool:
            """Apply one typed disposition; True when the mission stopped."""
            route = result.disposition
            if route is None:
                return False
            if route.audit_first:
                audit_candidate()
            if route.cause is not None:
                self._fail_or_fix(
                    mission_id, run, allocation, payload, cause=route.cause,
                    blocked=route.blocked,
                    failure_evidence=route.failure_evidence, cursor=cursor)
                return True
            self._observe(mission_id, route.target_state,
                          trigger=route.trigger, cursor=cursor,
                          blocked=route.blocked)
            return True

        def apply_admission(result) -> bool:
            if result.advisory is not None:
                MissionService._record_size_advisory(
                    self, mission_id, run, result.advisory.envelope,
                    result.advisory.stats)
            return apply_route(result)

        if outcome.kind == candidate_pipeline_mod.FAST_PATH_ADMITTED:
            audit_candidate()
            self._observe(mission_id, "REVIEWING", trigger="review_begin",
                          cursor=cursor)
            self._deliver(
                mission_id, run, allocation, outcome.head, payload,
                cursor=cursor, fast_path=True,
            )
            return
        if outcome.kind == candidate_pipeline_mod.AMENDMENT_REQUIRED:
            self._request_envelope_amendment(
                mission_id, mission, run, allocation, outcome.head,
                outcome.stats, outcome.network_assessment, cursor)
            return
        if apply_route(outcome):
            return
        head = outcome.head
        self._observe(mission_id, "REVIEWING", trigger="review_begin",
                      cursor=cursor)
        readmission = pipeline.readmit()
        if apply_admission(readmission):
            return
        stats = readmission.stats
        if amendment is None:
            normalized = pipeline.normalize()
            if apply_admission(normalized):
                return
            head, stats = normalized.head, normalized.stats
            rebound = pipeline.reverify()
            if rebound.changed_manifest is not None:
                latest["outcome"] = rebound
            if apply_route(rebound):
                return
            head, stats = rebound.head, rebound.stats
        changed_manifest = latest["outcome"].changed_manifest
        manifest_payload = latest["outcome"].manifest_payload
        observations = list(latest["outcome"].observations)
        # Final review admission: observe the artifacts again from scratch. If
        # any identity moved since verification — a byte, a size, a mode, a
        # classification, a coverage declaration — the verification that passed
        # was about a different candidate, so no reviewer is invoked at all.
        try:
            receipt_validator = getattr(
                self, "_verification_receipts_valid", None)
            if (receipt_validator is not None
                    and not receipt_validator(
                        run, allocation, payload,
                        changed_manifest.head_commit)):
                raise ManifestError("verification.receipt_invalid")
            compare_observation(
                manifest_mod.generate_manifest(
                    allocation.worktree_path, changed_manifest.base_commit,
                    changed_manifest.head_commit,
                ),
                manifest=manifest_payload, digest=changed_manifest.digest,
            )
        except ManifestError as exc:
            audit_candidate()
            self._invalidate_artifacts(
                mission_id, run, "review_admission", str(exc),
                "changed artifacts differ from the verified candidate "
                f"({str(exc)[:200]})", changed_manifest.digest, cursor=cursor)
            return
        mix = mission_engine_mix(payload)
        review_id = ulid()
        from .criterion_browser import observe as observe_browser, blocking_findings
        browser_evidence = observe_browser(self, mission_id, run, allocation, head, payload)
        browser_blockers = blocking_findings(payload, browser_evidence)
        if browser_blockers:
            audit_candidate()
            self._fail_or_fix(mission_id, run, allocation, payload, cause="command_failed",
                blocked="verification failed: " + "; ".join(browser_blockers),
                failure_evidence=json.dumps(browser_evidence), cursor=cursor)
            return
        from .protected_acceptance import review_payload
        lane = MissionService._recorded_lane(self, mission_id, payload=payload)
        self._event(run.id, "verification.review_started", {"review_id": review_id})
        verdict = overseer_mod.gate(
            mission=review_payload(payload,pipeline.protected_summary), worktree_path=allocation.worktree_path,
            base_commit=changed_manifest.base_commit,
            head_commit=changed_manifest.head_commit, stats=stats,
            verification_observations=observations,
            browser_evidence=browser_evidence,
            manifest=manifest_payload,
            manifest_digest=changed_manifest.digest,
            review_transports=lambda: self._review_transports(
                str(payload.get("engine") or "codex"),
                preferred=(mix.get("review")
                           or self._preferred_review_engine()),
                allow_same_vendor=workflow_profiles_mod.lane_profile(
                    lane).allows_same_vendor_review),
            review_scorer=self._gate_review_scorer(),
            stream_dir=Path(str(run.payload["run_dir"])) / "review",
            amendment_evidence=amendment,
            executor_decision_ledger=_ledger_payload(decision_ledger),
            choices_audit=MissionService._prior_choices_audit(self, run),
            prior_frontier=MissionService._prior_finding_frontier(self, mission_id),
            review_id=review_id,
            drift_record=(drift_record := _review_drift_record(
                self, run, allocation, payload, changed_manifest, decision_ledger)),
            **MissionService._review_capture_arguments(self, run.id),
        )
        for item in getattr(verdict, "quota_observations", ()):
            self._record_quota_observation(item["observation"], run_id=run.id)
        if verdict.outcome is overseer_mod.GateOutcome.INSPECTION_FAILED:
            # The gate could not observe the candidate, so no reviewer was
            # invoked. Record the same linked evidence as every other
            # inspection failure; the non-approving verdict below keeps the
            # mission out of delivery and out of the executor fix path.
            failure = verdict.inspection_failure
            (getattr(self, "_record_inspection_failure", None)
             or MissionService._record_inspection_failure.__get__(self))(
                run.id,
                GitInspectionError(
                    str(failure["code"]),
                    operation=str(failure.get("operation") or "review.diff"),
                    stage=str(failure.get("stage") or "review_admission"),
                    detail=failure.get("detail") or "",
                    remediation=str(failure.get("remediation") or ""),
                ),
                stage="review_gate",
            )
            audit_candidate()
            blocked = ("overseer blocked: "
                       + ";".join(verdict.blockers))[:400]
            self._observe(
                mission_id, "FAILED", trigger="review_infra_fail",
                cursor=cursor, blocked=blocked,
            )
            return
        # gate() repeats the mechanical check defensively.  If it observes a
        # violation after our admission check, preserve its authority routing
        # instead of converting the result into an executor repair attempt.
        if verdict.outcome is overseer_mod.GateOutcome.MECHANICAL_BLOCKED:
            live = overseer_mod.check_live(mission=payload, stats=stats)
            envelope = overseer_mod.assess_envelope(mission=payload, stats=stats)
            if live.hard_violation:
                self._event(run.id, "overseer.hard_violation", {
                    "reasons": live.reasons, "completed": True,
                    "stage": "review_gate"})
                audit_candidate()
                self._observe(mission_id, "RECOVERY_REQUIRED",
                              trigger="hard_violation", cursor=cursor,
                              blocked="completed work violates hard bounds: "
                              + ";".join(live.reasons)[:300])
                return
        frontier = getattr(verdict, "finding_frontier", None)
        review = pipeline_recovery.persist_review(self, run, {
                "approve": verdict.approve, "blockers": verdict.blockers,
                "notes": verdict.notes, "drift_reasons": verdict.drift_reasons,
                "outcome": verdict.outcome.value,
                "reviewer_engine": verdict.reviewer_engine,
                "reviewed_criteria": getattr(verdict, "reviewed_criteria", []),
                "usage_observations": verdict.usage_observations,
                "analysis": getattr(verdict, "analysis", ""),
                "findings": getattr(verdict, "findings", []),
                "scoring": getattr(verdict, "scoring", None),
                # The cumulative candidate-lineage finding frontier this
                # round validated, and its round number. Recorded evidence:
                # `approve` and `blockers` above stay the verdict's own.
                "finding_frontier": frontier,
                "review_round": (frontier or {}).get("round"), "evidence": getattr(verdict, "evidence", None),
                "drift": drift_record,  # agentos/review_drift.py; advisory
                "prompt_ref": getattr(verdict, "prompt_ref", None),
                "review_prompt": getattr(verdict, "prompt_ref", None),
                # What was asked for vs. who actually answered: the fallback
                # trail below is only readable next to the request.
                "requested_reviewer_engine": mix.get("review"),
                "requested_reviewer_mode": mix.get("review_mode"),
                "reviewer_preset_id": verdict.reviewer_preset_id,
                "reviewer_preset_version": verdict.reviewer_preset_version,
                "reviewer_preset_digest": verdict.reviewer_preset_digest,
                "fallback_from": verdict.fallback_from,
                "base_commit": changed_manifest.base_commit,
                "head_commit": head,
                "manifest_digest": changed_manifest.digest,
                "manifest": manifest_payload,
                "envelope": overseer_mod.assess_envelope(
                    mission=payload, stats=stats).to_dict(),
                "effective_mission_digest": mission_digest(payload),
                "authority_envelope": mission_authority_envelope(payload),
                "authority_amendment": (
                    amendment if (amendment or {}).get("dimension") else None),
            },
            {"creator": "overseer", "model": verdict.reviewer_engine or "none"}, review_id=review_id)
        audit_candidate(review)
        if not verdict.approve:
            reasons = ";".join(verdict.drift_reasons + verdict.blockers)
            blocked = ("overseer blocked: " + (reasons or verdict.notes
                       or "reviewer did not approve"))[:400]
            if verdict.outcome is overseer_mod.GateOutcome.TRANSPORT_UNAVAILABLE:
                # infra-shaped verdict (no reviewer completed): not fixable
                # by the executor — never burn fix budget on it
                self._observe(mission_id, "FAILED", trigger="review_infra_fail",
                              cursor=cursor, blocked=blocked)
                return
            self._fail_or_fix(
                mission_id, run, allocation, payload,
                cause="overseer_blocked", blocked=blocked,
                failure_evidence=_review_block_text(verdict), cursor=cursor,
            )
            return
        if (payload.get("delivery") or {}).get("requires_human"):
            decision = self.graph.put_node(
                "Decision",
                {
                    "title": f"Deliver draft PR: {payload.get('goal', '')[:70]}",
                    "why_now": "verification passed and the overseer approved; "
                               "this mission requires your go before delivery",
                    "options": ["deliver", "abandon"],
                    "default": "nothing is delivered until you decide",
                    "consequence_if_ignored": "the reviewed branch waits",
                    "head_commit": head, "review_evidence": getattr(verdict, "evidence", None),
                    "drift": review_drift_mod.card_summary(drift_record),
                },
                {"creator": "agentos", "mission": mission_id},
            )
            self.graph.put_edge(decision.id, mission_id, "decides")
            self.notifier.notify(decision)
            self._observe(mission_id, "WAITING", trigger="deliver_wait",
                          cursor=cursor,
                          blocked="awaiting your delivery decision")
            return
        self._deliver(mission_id, run, allocation, head, payload, cursor=cursor)

    def _deliver(
        self, mission_id: str, run: Node, allocation: WorktreeAllocation,
        head: str, payload: dict, *, cursor: WorkflowCursor | None = None,
        fast_path: bool = False,
    ) -> None:
        # Everything up to the access request only reads, so one transient
        # database failure may repeat it; each write first closes the step.
        observed = {"run_id": run.id} if cursor is None else {
            "run_id": run.id, "state": cursor.state, "workflow_version": cursor.version}
        preparation = AdvancePreparation(
            self, mission_id, lambda: still_observed(self, mission_id, observed))
        while preparation.attempt():
            with preparation:
                # Everything reaching delivery — immediate, human-gated, or retried —
                # comes through here, so this is the one place the delivered artifact
                # identities have to still be true.
                if (not fast_path
                        and not self._artifacts_match_review(
                            mission_id, run, allocation, head, payload,
                            cursor=cursor)):
                    return
                repository = payload["repository"]
                slug = repository.get("slug")
                if not slug:
                    close_advance_preparation()
                    self._observe(
                        mission_id, "WAITING", trigger="delivery_blocked", cursor=cursor,
                        blocked="no GitHub origin — branch is ready locally: "
                        + allocation.branch_name,
                    )
                    MissionService._capture_ready_visual(
                        self,
                        mission_id, run, allocation, head, payload)
                    return
                existing = self._receipt_for(run.id, "pull_request")
                if existing is not None:
                    close_advance_preparation()
                    result = existing.payload.get("result")
                    if (existing.payload.get("access_status") == "success"
                            and isinstance(result, Mapping)):
                        MissionService._materialize_access_result(
                            self, mission_id, run, payload, existing, result)
                    self._observe(mission_id, "DRAFT_READY", trigger="delivered",
                                  cursor=cursor)
                    MissionService._capture_ready_visual(
                        self,
                        mission_id, run, allocation, head, payload)
                    return
                delivery = payload.get("delivery") or {}
                authority_amendment = next((node.payload.get("authority_amendment")
                    for _, node in reversed(self.graph.neighbors(
                        run.id, edge_type="reviewed_by", direction="out"))
                    if node.type == "Review" and is_binding_review(node.payload)
                    and node.payload.get("approve")
                    and node.payload.get("authority_amendment")), None)
                plan = PullRequestPlan(
                    repository=str(slug),
                    base_branch=str(delivery.get("base_branch") or repository["base_branch"]),
                    base_commit=str(repository["base_commit"]),
                    head_branch=allocation.branch_name,
                    head_commit=head,
                    title=derive_commit_subject(
                        delivery.get("title") or payload.get("goal", "Agent OS mission")),
                    body=self._pr_body(
                        mission_id, payload, run, head=head, fast_path=fast_path),
                )
                approval = MissionService._delivery_approval(self, mission_id, payload)
                if approval is None:
                    close_advance_preparation()
                    self._observe(
                        mission_id, "RECOVERY_REQUIRED", trigger="delivery_failed",
                        cursor=cursor, blocked="delivery failed: access.approval_missing",
                    )
                    return
                target = {
                    "repository": plan.repository, "base_branch": plan.base_branch,
                    "base_commit": plan.base_commit, "head_branch": plan.head_branch,
                    "head_commit": plan.head_commit, "is_draft": True,
                }
                destination = {
                    "provider": "github", "repository": plan.repository,
                    "base_branch": plan.base_branch, "head_branch": plan.head_branch,
                }
                reviewed_digest = MissionService._approved_review_digest(self, run.id)
                if reviewed_digest is None:
                    if not fast_path:
                        close_advance_preparation()
                        self._observe(mission_id, "RECOVERY_REQUIRED", trigger="delivery_failed",
                                      cursor=cursor, blocked="delivery failed: access.reviewed_candidate_missing")
                        return
                    reviewed_digest = content_digest({"head_commit": head})
                workspace = Path(allocation.repository_root).resolve().as_posix()
                binding = {
                    "workspace": workspace, "repository": plan.repository,
                    "mission_id": mission_id, "run_id": run.id,
                    "principal": "agentos", "operation": CREATE_GITHUB_DRAFT,
                    "target": target,
                    "reviewed_candidate_digest": reviewed_digest,
                    "destination": destination, "use_limit": 1,
                    "approving_answer_id": approval.id,
                }
                def fresh_grant() -> AccessGrant:
                    return AccessGrant.derive(
                        **binding,
                        expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5))
                        .isoformat().replace("+00:00", "Z"),
                    )

                grant = self.access_broker.prior_grant(binding) or fresh_grant()
                request = AccessRequest(
                    **{key: value for key, value in binding.items()
                       if key != "use_limit"})
        if preparation.stood_down:
            return
        remote = self.remote_factory(Path(allocation.repository_root))
        # A core release about to restart would cut the call off mid-way.
        if not await_core_release(self.state_root):
            self._observe(
                mission_id, "RECOVERY_REQUIRED", trigger="delivery_failed",
                cursor=cursor, blocked="delivery paused: core release is still pending",
            )
            return
        result = self.access_broker.execute(
            grant=grant, request=request,
            approval_check=lambda value: MissionService._access_approval_check(
                self, value, payload),
            mutate=lambda: remote.create_or_recover(plan),
            observe=lambda: MissionService._observe_access_target(
                remote, plan),
            renew=fresh_grant,
        )
        if result.status == "failure":
            exc = DeliveryError(result.code, result.error_detail)
            if self.delivery._defer_github(
                    mission_id, run, exc, stage="delivery",
                    cursor=cursor) is not None:
                return
            self._observe(
                mission_id, "RECOVERY_REQUIRED", trigger="delivery_failed",
                cursor=cursor, blocked=f"delivery failed: {exc}",
            )
            return corrective_replan_mod.finish_delivery_failure(self, mission_id, f"delivery failed: {exc}")
        if result.status != "success" or result.result is None:
            blocked = f"delivery {result.status if result.status in ('unresolved', 'interrupted') else 'refused'}: {result.code}"
            if result.error_detail is not None:
                blocked += f": {result.error_detail}"
            self._observe(
                mission_id, "RECOVERY_REQUIRED", trigger="delivery_failed",
                cursor=cursor, blocked=blocked,
            )
            return corrective_replan_mod.finish_delivery_failure(self, mission_id, blocked)
        receipt = self._receipt_for(run.id, "pull_request")
        if receipt is None:
            raise ServiceError("access.success_receipt_missing", result.grant_id)
        record = MissionService._materialize_access_result(
            self, mission_id, run, payload, receipt, result.result,
            authority_amendment=authority_amendment)
        self._observe(mission_id, "DRAFT_READY", trigger="delivered",
                      cursor=cursor)
        grant = self.merge_grants.automatic(slug)
        lane = MissionService._recorded_lane(self, mission_id, payload=payload)
        automatic_merge_allowed = workflow_profiles_mod.lane_profile(
            lane).allows_automatic_merge
        if grant is not None and automatic_merge_allowed:
            # Non-blocking: this is the one grant-authorized delivery attempt.
            # If a restart interrupts it before a blocker is recorded, the
            # Driver's watchdog re-drives it once (delivery_request.redrive);
            # otherwise the watchdog opens one explicit owner choice.
            self.merge_delivered(
                mission_id, wait=False,
                automatic=True,
                delegated_by=self.merge_grants.attribution(grant),
            )
        # Capture is evidence about the already-delivered result. In
        # particular, it must never delay an automatic merge request.
        MissionService._capture_ready_visual(
            self,
            mission_id, run, allocation, head, payload)

    def _delivery_approval(self, mission_id: str, payload: dict) -> Node | None:
        """Newest canonical approval Answer for the unchanged Mission."""
        answers = []
        for _, decision in self.graph.neighbors(
                mission_id, edge_type="decides", direction="in"):
            if (decision.type != "Decision"
                    or decision.payload.get("mission_digest")
                    != mission_digest(payload)):
                continue
            for _, answer in self.graph.neighbors(
                    decision.id, edge_type="answers", direction="in"):
                if (answer.type == "Answer"
                        and answer.payload.get("choice") == "approve"
                        and answer.payload.get("digest") == mission_digest(payload)
                        and answer.payload.get("base_commit")
                        == (payload.get("repository") or {}).get("base_commit")):
                    answers.append(answer)
        return max(answers, key=lambda node: (node.created_at, node.id),
                   default=None)

    def _access_approval_check(
        self, grant: AccessGrant, payload: dict,
    ) -> str | None:
        row = self._maybe_mission_row(grant.mission_id)
        if (row is None or row.get("run_id") != grant.run_id
                or row.get("state") in FINAL_STATES):
            return "access.approval_revoked"
        answer = self.graph.get(grant.approving_answer_id)
        current = MissionService._delivery_approval(
            self, grant.mission_id, payload)
        if answer is None or current is None or current.id != answer.id:
            return "access.approval_revoked"
        if (answer.payload.get("choice") != "approve"
                or answer.payload.get("digest") != mission_digest(payload)):
            return "access.approval_revoked"
        from .access_broker import grant_revoked
        if grant_revoked(self.graph, answer.id):
            return "access.approval_revoked"
        return None

    def _approved_review_digest(self, run_id: str) -> str | None:
        digests = [
            str(node.payload.get("manifest_digest"))
            for _, node in self.graph.neighbors(
                run_id, edge_type="reviewed_by", direction="out")
            if node.type == "Review" and is_binding_review(node.payload)
            and node.payload.get("approve")
            and node.payload.get("manifest_digest")
        ]
        return digests[-1] if digests else None

    @staticmethod
    def _observe_access_target(
        remote: object, plan: PullRequestPlan,
    ) -> tuple[Observation, object | None]:
        observer = getattr(remote, "observe_create_or_recover", None)
        if callable(observer):
            raw = observer(plan)
            if (isinstance(raw, tuple) and len(raw) == 2):
                return Observation(raw[0]), raw[1]
            if raw is None:
                return Observation.ABSENT, None
            return Observation.FOUND, raw
        try:
            existing = remote._prior_pull_requests(plan)
            remote_head = remote._remote_ref(
                f"refs/heads/{plan.head_branch}")
            value = remote._classify_prior_target(
                plan, existing=existing, remote_head=remote_head)
            if value is None:
                return Observation.ABSENT, None
            if (value.get("state") not in {None, "OPEN"}
                    or value.get("isDraft") is not True
                    or value.get("headRefOid") != plan.head_commit
                    or value.get("baseRefName") != plan.base_branch):
                return Observation.INCONCLUSIVE, None
            return Observation.FOUND, PullRequestRecord(
                number=int(value["number"]), url=str(value["url"]),
                repository=plan.repository, base_branch=plan.base_branch,
                head_branch=plan.head_branch, head_commit=plan.head_commit,
                is_draft=True)
        except Exception:
            return Observation.INCONCLUSIVE, None

    def _materialize_access_result(
        self, mission_id: str, run: Node, payload: dict, receipt: Node,
        result: Mapping[str, object], *, authority_amendment: object = None,
    ) -> PullRequestRecord:
        record = PullRequestRecord(
            number=int(result["number"]), url=str(result["url"]),
            repository=str(result["repository"]),
            base_branch=str(result["base_branch"]),
            head_branch=str(result["head_branch"]),
            head_commit=str(result["head_commit"]),
            is_draft=result.get("is_draft") is True,
        )
        linked = [node for _, node in self.graph.neighbors(
            receipt.id, edge_type="receipt_of", direction="out")
            if node.type == "PullRequest"]
        if not linked:
            pr = self.graph.put_node(
                "PullRequest",
                {"number": record.number, "url": record.url,
                 "repository": record.repository,
                 "head_commit": record.head_commit,
                 "head_branch": record.head_branch,
                 "is_draft": record.is_draft,
                 "effective_mission_digest": mission_digest(payload),
                 "authority_envelope": mission_authority_envelope(payload),
                 "authority_amendment": authority_amendment},
                {"creator": "agentos", "mission": mission_id},
            )
            self.graph.put_edge(run.id, pr.id, "delivered_as")
            self.graph.put_edge(receipt.id, pr.id, "receipt_of")
            self._event(run.id, "delivery.draft_pr", {"url": record.url})
        return record

    def _evidence_payload(
        self, run: Node, allocation: WorktreeAllocation, *,
        base_commit: str, head_commit: str, manifest_digest: str,
        manifest_payload: Mapping, manifest_summary: object,
        observations: list, passed: bool,
        criteria_coverage: Sequence[Sequence[str]] | None = None,
        **extra: object,
    ) -> dict:
        """Assemble an Evidence payload and attach advisory slop deltas."""
        payload: dict = {
            "base_commit": base_commit,
            "head_commit": head_commit,
            "manifest_digest": manifest_digest,
            "manifest": manifest_payload,
            "manifest_summary": manifest_summary,
            "observations": observations,
            "passed": passed,
            "verified_criteria": _verified_criteria(
                criteria_coverage, observations),
        }
        payload.update(extra)
        payload["slop_deltas"] = MissionService._record_slop_deltas(
            self, run, Path(str(allocation.worktree_path)),
            base_commit, head_commit, manifest_payload,
        )
        return payload

    def _record_slop_deltas(
        self, run: Node, worktree: Path, base_commit: str, head_commit: str,
        manifest_payload: Mapping,
    ) -> dict:
        """Compute compact slop deltas; never raise into the pipeline.

        Failure leaves a durable ``slopcheck.degraded`` Event and a degraded
        block on Evidence. Success returns the five-key advisory block.
        """
        try:
            return MissionService._compute_slop_deltas(
                worktree, base_commit, head_commit, manifest_payload)
        except Exception as exc:
            detail = str(exc)[:400]
            try:
                self._event(run.id, "slopcheck.degraded", {
                    "error": type(exc).__name__,
                    "detail": detail,
                })
            except Exception:
                traceback.print_exc()
            return {
                "degraded": True,
                "error": type(exc).__name__,
                "detail": detail[:200],
            }

    @staticmethod
    def _compute_slop_deltas(
        worktree: Path, base_commit: str, head_commit: str,
        manifest_payload: Mapping,
    ) -> dict:
        """Deterministic base→head deltas restricted to changed paths."""
        slop = _load_slopcheck()
        paths = _manifest_changed_paths(manifest_payload)
        if not paths:
            return {
                "erosion_delta": 0.0,
                "verbosity_delta": 0.0,
                "high_cc_delta": 0,
                "flags_by_rule": {},
                "slopcheck_version": slop.SLOPCHECK_VERSION,
            }
        base_report = slop.analyze(
            slop.load_revision(worktree, base_commit, paths, []))
        head_report = slop.analyze(
            slop.load_revision(worktree, head_commit, paths, []))
        base_py = base_report["python"]
        head_py = head_report["python"]
        # Head-side rule counts on the changed-file corpus — bounded by the
        # fixed ruleset, never a file list or diff.
        flags = {
            str(rule): int(count)
            for rule, count in sorted((head_report.get("rules") or {}).items())
            if isinstance(rule, str) and isinstance(count, int)
            and not isinstance(count, bool) and count > 0
        }
        return {
            "erosion_delta": round(
                float(head_py["erosion"]) - float(base_py["erosion"]), 4),
            "verbosity_delta": round(
                float(head_py["verbosity"]) - float(base_py["verbosity"]), 4),
            "high_cc_delta": int(head_py["high_cc_functions"]) - int(
                base_py["high_cc_functions"]),
            "flags_by_rule": flags,
            "slopcheck_version": str(
                head_report.get("slopcheck_version") or slop.SLOPCHECK_VERSION),
        }

    def _capture_ready_visual(
        self, mission_id: str, run: Node, allocation: WorktreeAllocation,
        head: str, payload: dict,
    ) -> None:
        """Best-effort evidence hook after the delivered result is visible."""
        try:
            from .criterion_browser import observe as observe_browser
            observe_browser(self, mission_id, run, allocation, head, payload)
            from .visual_capture import capture_build_visuals
            capture_build_visuals(
                self, mission_id=mission_id, run=run,
                allocation=allocation, head_commit=head,
                mission_payload=payload,
            )
        except Exception as exc:
            # A capture adapter can never demote or fail a delivered Build.
            self._event(run.id, "visual_capture.degraded", {
                "error": type(exc).__name__,
                "detail": str(exc)[:400],
            })

    @staticmethod
    def _normalize_github_pr_url(value: str) -> str | None:
        match = re.fullmatch(
            r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)/?",
            value.strip(),
        )
        if not match:
            return None
        return f"https://github.com/{match.group(1)}/{match.group(2)}/pull/{match.group(3)}"

    def _normalize_superseded_by(self, value: object) -> tuple[str, Node | None]:
        reference = str(value or "").strip()
        if not reference:
            raise ServiceError("supersession.reference_required")
        node = self.graph.get(reference)
        if node is not None and node.type == "Mission":
            return node.id, node
        url = self._normalize_github_pr_url(reference)
        if url:
            return url, None
        raise ServiceError("supersession.reference_invalid", reference)

    @staticmethod
    def _normalize_respin_cause(reason: object) -> tuple[str, str | None]:
        allowed = ", ".join(sorted(RESPIN_CAUSE_TAGS))
        if not isinstance(reason, Mapping):
            raise ServiceError(
                "cancel.respin_cause_required", f"allowed tags: {allowed}")
        if set(reason) - {"tag", "note"}:
            raise ServiceError(
                "cancel.respin_cause_invalid", f"allowed tags: {allowed}")
        tag = reason.get("tag")
        if not isinstance(tag, str) or tag not in RESPIN_CAUSE_TAGS:
            raise ServiceError(
                "cancel.respin_cause_invalid", f"allowed tags: {allowed}")
        raw_note = reason.get("note")
        if raw_note is not None and not isinstance(raw_note, str):
            raise ServiceError("cancel.respin_note_invalid")
        note = (raw_note if isinstance(raw_note, str) and raw_note.strip()
                else None)
        if tag == "other" and not note:
            raise ServiceError("cancel.respin_note_required")
        return tag, note or None

    @staticmethod
    def _respin_detail(
        reference: str, cause: str, note: str | None,
    ) -> dict[str, str]:
        detail = {
            "superseded_by": reference,
            "close_out": "referenced_supersession",
            "respin_cause": cause,
        }
        if note is not None:
            detail["respin_note"] = note
        return detail

    def _respin_successor(self, superseded_by, mission_id, cause):
        """The supersession reference, refused when it would respin the same work too often."""
        normalized, successor = self._normalize_superseded_by(superseded_by)
        self._refuse_descendant_successor(successor, mission_id)
        if successor is None or cause in RESPIN_BRAKE_EXEMPT:
            return normalized, successor
        if any(node.id == mission_id for _, node in self.graph.neighbors(
                successor.id, edge_type="supersedes", direction="out")):
            return normalized, successor
        chain = self._same_work_chain(_same_work(successor.payload), mission_id)
        if len(chain) >= RESPIN_CHAIN_LIMIT:
            raise ServiceError("respin.chain_limit", {
                "chain": chain, "limit": RESPIN_CHAIN_LIMIT,
                "remedy": "fix the cause before another attempt, or respin as owner_pivot"})
        return normalized, successor

    def _same_work_chain(self, title: str, mission_id: str) -> list[str]:
        """The same-work Builds reached from ``mission_id`` through supersedes edges."""
        chain, pending, seen = [], [mission_id], set()
        while pending:
            node = self.graph.get(pending.pop())
            if node is None or node.id in seen or node.type != "Mission":
                continue
            seen.add(node.id)
            if _same_work(node.payload) == title:
                chain.append(node.id)
                pending.extend(prior.id for _, prior in self.graph.neighbors(
                    node.id, edge_type="supersedes", direction="out"))
        return chain

    def _refuse_descendant_successor(self, successor: Node | None, old_id: str) -> None:
        """Refuse a successor that already descends from ``old_id`` through other
        Builds, naming the ones that replace it directly; a successor that replaces
        it directly is fine. Naming a descendant made a lineage diamond on 2026-11-03."""
        older = lambda node_id: [node.id for _, node in self.graph.neighbors(
            node_id, edge_type="supersedes", direction="out")]
        pending = older(successor.id) if successor is not None else []
        through, seen = set(), {old_id}
        while pending:
            current = pending.pop()
            if current not in seen:
                seen.add(current)
                through.update([current] if old_id in older(current) else [])
                pending.extend(older(current))
        if through:
            raise ServiceError("supersession.successor_descends", {
                "successor": successor.id, "through": sorted(through),
                "remedy": "cancel it as superseded by the Build that replaced it directly"})

    def _supersession_would_cycle(self, successor_id: str, old_id: str) -> bool:
        pending, seen = [old_id], set()
        while pending:
            current = pending.pop()
            if current == successor_id:
                return True
            if current in seen:
                continue
            seen.add(current)
            pending.extend(node.id for _, node in self.graph.neighbors(
                current, edge_type="supersedes", direction="out"))
        return False

    def _supersession_cycle_refusal(self, normalized: str, successor: Node) -> ServiceError:
        """The cycle refusal, naming a MERGED successor's delivered PR URL to cite instead."""
        row = self._maybe_mission_row(successor.id)
        if row is None or row.get("state") != "MERGED" or not row.get("run_id"):
            return ServiceError("supersession.reference_invalid", normalized)
        urls = [self._normalize_github_pr_url(str(node.payload.get("url") or ""))
                for _, node in self.graph.neighbors(
                    row["run_id"], edge_type="delivered_as", direction="out")
                if node.type == "PullRequest"]
        if not urls or not urls[-1]:
            return ServiceError("supersession.reference_invalid", normalized)
        return ServiceError("supersession.reference_invalid", {
            "reference": normalized, "pull_request_url": urls[-1],
            "remedy": "retry with the pull request URL as superseded_by"})

    def _ensure_mission_supersedes(
        self, successor: Node | None, predecessor_id: str, *, method: str,
    ) -> None:
        if successor is None:
            return
        existing = self.graph.neighbors(
            successor.id, edge_type="supersedes", direction="out")
        if not any(node.id == predecessor_id for _, node in existing):
            self.graph.put_edge(
                successor.id, predecessor_id, "supersedes", method=method)

    def close_out_stuck_mission(
        self, mission_id: str, *, reason: object,
        superseded_by: object = None,
    ) -> dict:
        """Cancel a stuck mission and synchronously retire all of its cards.

        Validation precedes every append.  On a restart after the transition
        committed, the durable transition supplies the original close-out and
        this method only repairs any missing lineage/card retirement.
        """
        normalized = None
        successor = None
        respin_cause = None
        respin_note = None
        if superseded_by is not None:
            respin_cause, respin_note = self._normalize_respin_cause(reason)
            normalized, successor = self._respin_successor(superseded_by, mission_id, respin_cause)
            if successor is not None and (
                    successor.id == mission_id
                    or self._supersession_would_cycle(successor.id, mission_id)):
                raise self._supersession_cycle_refusal(normalized, successor)
            normalized_reason = (
                respin_note.strip() if respin_note
                else f"respin: {respin_cause}")
        else:
            if not isinstance(reason, str) or not reason.strip():
                raise ServiceError("cancel.reason_required")
            normalized_reason = reason.strip()

        row = self._mission_row(mission_id)
        if row["state"] in (
                "FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED"):
            detail = {"reason": normalized_reason}
            if normalized is not None:
                detail.update(self._respin_detail(
                    normalized, respin_cause, respin_note))
            self._command(
                mission_id, "CANCELLED", trigger="cancel",
                cursor=self._cursor_for(mission_id, row),
                blocked=normalized_reason, detail=detail,
            )
        elif row["state"] in ("MERGED", "CANCELLED"):
            committed = self._stuck_close_out(mission_id)
            if committed is None:
                raise ServiceError("cancel.state_invalid", row["state"])
            committed_reason, committed_reference = committed
            if (committed_reason != normalized_reason
                    or committed_reference != normalized):
                raise ServiceError("cancel.state_invalid", row["state"])
        else:
            raise ServiceError("cancel.state_invalid", row["state"])

        if respin_cause is not None:
            self._ensure_mission_supersedes(
                successor, mission_id, method=respin_cause)
        self._withdraw_open_decisions(mission_id, reason=normalized_reason)
        return self.show(mission_id)

    def _cancel_by_landed_commit(self, mission_id, row, commit, reason):
        """Settle a delivered Build using read-only default-branch evidence."""
        mission = self.graph.require(mission_id)
        with self._repo_merge_lock(dict(mission_contract(dict(mission.payload)).repository.values)):
            try:
                run = self.graph.require(row["run_id"])
                observer, _ = self._delivery_observer(run)
                if observer is None:
                    raise ValueError("no delivered pull request")
                pr, record, remote, _ = observer
                observed = remote.observe_default_branch_commit(record, commit)
                head, branch = observed["head"], observed["default_branch"]
                if (observed["commit"] != commit or branch != record.base_branch
                        or re.fullmatch(r"[0-9a-fA-F]{40}", str(head)) is None):
                    raise ValueError("invalid default branch observation")
                ancestor = observed["ancestor"]
            except Exception as exc:
                raise ServiceError("supersession.commit_unverifiable") from exc
            if ancestor is not True:
                raise ServiceError("supersession.commit_not_on_default_branch",
                                   {"commit": commit, "default_branch": branch, "head": head})
            receipt = self._record_observed_merge(
                run, pr, record, commit, head_commit=record.head_commit,
                default_branch=branch, default_branch_head=head,
                provenance="default_branch_commit",
                **({"reason": reason.strip()} if isinstance(reason, str) else {}))
            self._finalize_merged(mission_id, receipt=receipt)
        return pipeline_recovery.respond(self, mission_id, "cancel")

    def _cancel_reference(self, mission_id, superseded_by, reason):
        """Validate Mission/PR supersession before any cancellation append."""
        if re.fullmatch(r"[0-9a-fA-F]{40}", str(superseded_by)):
            raise ServiceError("supersession.reference_invalid", superseded_by)
        cause, note = self._normalize_respin_cause(reason)
        normalized, successor = self._respin_successor(superseded_by, mission_id, cause)
        if successor is not None and (
                successor.id == mission_id
                or self._supersession_would_cycle(successor.id, mission_id)):
            raise self._supersession_cycle_refusal(normalized, successor)
        return normalized, successor, cause, note

    def _cancel_delivered(self, mission_id, row, superseded_by, reason):
        """Resolve a DRAFT_READY cancellation by commit, closure, or successor."""
        if isinstance(superseded_by, str) and re.fullmatch(r"[0-9a-fA-F]{40}", superseded_by):
            return self._cancel_by_landed_commit(mission_id, row, superseded_by, reason)
        if superseded_by is None and self._cancel_closed_delivery(mission_id, row):
            return pipeline_recovery.respond(self, mission_id, "cancel")
        self._normalize_superseded_by(superseded_by)
        normalized, successor, cause, note = self._cancel_reference(mission_id, superseded_by, reason)
        self._command(mission_id, "CANCELLED", trigger="cancel",
                      cursor=self._cursor_for(mission_id, row),
                      detail=self._respin_detail(normalized, cause, note))
        self._ensure_mission_supersedes(successor, mission_id, method=cause)
        self._withdraw_open_decisions(mission_id, reason=f"superseded by {normalized}")
        return pipeline_recovery.respond(self, mission_id, "cancel")

    def cancel(
        self, mission_id: str, *, superseded_by: object = None,
        reason: object = None,
    ) -> dict:
        # Refuse before any process signal or provider cancellation. A
        # later workflow write denial cannot undo an external stop.
        with self.graph.transaction():
            pass
        row = self._mission_row(mission_id)
        if row["state"] not in (
                "DRAFT", "PLANNING", "SPEC_READY", "APPROVED",
                "DRAFT_READY", "RUNNING", "REVIEWING", "FAILED", "RECOVERY_REQUIRED",
                "RECOMPOSE_BLOCKED"):
            raise ServiceError("cancel.state_invalid", row["state"])
        if row["state"] == "DRAFT_READY":
            return self._cancel_delivered(mission_id, row, superseded_by, reason)
        normalized = None
        successor = None
        respin_cause = None
        respin_note = None
        if superseded_by is not None:
            normalized, successor, respin_cause, respin_note = self._cancel_reference(
                mission_id, superseded_by, reason)
        # Pre-run states have no supervisor to stop — cancelling them just
        # retires the mission (e.g. a superseded spec approved by mistake).
        cursor = self._cursor_for(mission_id, row)
        withdrawal_reason = (
            f"cancelled: {reason.strip()}"
            if isinstance(reason, str) and reason.strip()
            else "cancelled"
        )
        if row["state"] in ("DRAFT", "PLANNING", "SPEC_READY", "APPROVED"):
            self._command(mission_id, "CANCELLED", trigger="cancel",
                          cursor=cursor,
                          detail=(self._respin_detail(
                              normalized, respin_cause, respin_note)
                              if normalized is not None else None))
            if respin_cause is not None:
                self._ensure_mission_supersedes(
                    successor, mission_id, method=respin_cause)
            self._withdraw_open_decisions(mission_id, reason=withdrawal_reason)
            return pipeline_recovery.respond(self, mission_id, "cancel")
        if row["state"] in (
                "FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED"):
            return self.close_out_stuck_mission(
                mission_id, reason=reason, superseded_by=superseded_by,
            )
        if row["state"] not in ("RUNNING", "REVIEWING"):
            raise ServiceError("cancel.state_invalid", row["state"])
        run_node = self.graph.get(row["run_id"]) if row["run_id"] else None
        if run_node and run_node.payload.get("execution_host", "local") != "local":
            host = self._remote_host_for_run(run_node)
            try:
                self.remote_transport.cancel(host, dict(run_node.payload["remote_location"]))
                self.remote_transport.sync_artifacts(
                    host, str(run_node.payload["remote_run_dir"]),
                    Path(str(run_node.payload["run_dir"])))
            except Exception as exc:
                self._remote_parking[(host.name, str(run_node.payload["engine"]))] = str(
                    getattr(exc, "code", type(exc).__name__))
            self._event(row["run_id"], "run.cancelled", {"host": host.name})
            self._mark_remote_supervisor(run_node, "cancelled")
            self._command(
                mission_id, "CANCELLED", trigger="cancel", cursor=cursor,
                detail=(self._respin_detail(
                    normalized, respin_cause, respin_note)
                    if normalized is not None else None),
            )
            if respin_cause is not None:
                self._ensure_mission_supersedes(
                    successor, mission_id, method=respin_cause)
            self._withdraw_open_decisions(mission_id, reason=withdrawal_reason)
            return pipeline_recovery.respond(self, mission_id, "cancel")
        handle = self.registry.get(row["run_id"])
        if handle is not None:
            try:
                self.executor.cancel(handle)
            except Exception:
                self.executor.cancel(handle, force=True)
            self.registry.mark(row["run_id"], "stopped")
            current_run = self.graph.require(row["run_id"])
            if not current_run.payload.get("prepared_candidate"):
                self._record_run_usage(current_run)
            self._event(row["run_id"], "run.cancelled", {})
        elif row["run_id"]:
            current_run = self.graph.require(row["run_id"])
            if not current_run.payload.get("prepared_candidate"):
                self._record_run_usage(current_run)
        self._command(
            mission_id, "CANCELLED", trigger="cancel", cursor=cursor,
            detail=(self._respin_detail(
                normalized, respin_cause, respin_note)
                if normalized is not None else None),
        )
        if respin_cause is not None:
            self._ensure_mission_supersedes(
                successor, mission_id, method=respin_cause)
        self._withdraw_open_decisions(mission_id, reason=withdrawal_reason)
        return pipeline_recovery.respond(self, mission_id, "cancel")

    # -- self-healing: bounded automatic fix runs ---------------------------
    def _answer_fix_exhausted_disposition(
        self, *, decision: Node, mission_id: str | None, choice: str,
        approver: str,
    ) -> dict:
        if not mission_id:
            raise ServiceError("fix_disposition.mission_missing")
        row = self._mission_row(mission_id)
        if row["state"] != "RECOVERY_REQUIRED":
            raise ServiceError("fix_disposition.state_invalid", row["state"])
        answer = self.graph.put_node(
            "Answer", {"choice": choice, "approver": approver,
                       "severity": decision.payload.get("severity")},
            {"creator": approver},
        )
        self.graph.put_edge(answer.id, decision.id, "answers")
        run_id = str(decision.payload.get("run_id") or row.get("run_id") or "")
        if run_id:
            self._event(run_id, "continuation.disposition", {
                "decision_id": decision.id, "choice": choice,
                "severity": decision.payload.get("severity"),
            })
        if choice == "continue":
            result = self.retry_run(mission_id)
            current = self._mission_row(mission_id)
            if current.get("run_id"):
                self._event(current["run_id"], "continuation.granted", {
                    "decision_id": decision.id, "severity": decision.payload.get("severity"),
                    "grant": "human", "prior_run_id": run_id,
                })
            return result
        disposition = "replan_requested" if choice == "replan" else "parked"
        if run_id:
            self._event(run_id, f"continuation.{disposition}", {
                "decision_id": decision.id, "severity": decision.payload.get("severity"),
            })
        self._set_blocked(
            mission_id,
            ("replan requested; create a superseding mission" if choice == "replan"
             else "parked after fix exhaustion"),
        )
        return self.show(mission_id)

    def _fail_or_fix(
        self, mission_id: str, run: Node, allocation: WorktreeAllocation,
        payload: dict, *, cause: str, blocked: str, failure_evidence: str,
        cursor: WorkflowCursor | None = None,
    ) -> None:
        corrective_replan_mod.record_verification_failure(
            self, mission_id, cause=cause, blocked=blocked,
            failure_evidence=failure_evidence, cursor=cursor)

    @staticmethod
    def _fast_path_for(payload: dict) -> bool:
        """Fast mode, unless this mission's writable paths take the guarded lane.

        workflow.guarded_paths names the surfaces where skipping review
        proved expensive (owner decision 2026-07-30): the deploy gate runs
        tests but reads no code, and fast-mode missions on these paths
        repeatedly shipped defects no test caught. A path matches on the
        pattern itself or anywhere below a directory pattern's prefix.
        """
        if mission_contract(payload).delivery.values.get("integrate_upstream") is True:
            return False
        if (payload.get('protected_acceptance') or not policy_mod.fast_path_enabled()
                or policy_mod.governance_review_required(mission_contract(payload).writable_paths)):
            return False
        patterns = (*policy_mod.GOVERNANCE_GUARDED_PATHS,
                    *policy_mod.get_globs("workflow.guarded_paths"))
        import fnmatch
        for raw in payload.get("writable_paths") or []:
            path = str(raw)
            for pattern in patterns:
                if fnmatch.fnmatch(path, pattern):
                    return False
                prefix = pattern[:-1] if pattern.endswith("*") else pattern
                if prefix.endswith("/") and path.startswith(prefix):
                    return False
        return True

    def _recorded_lane(
        self, mission_id: str, *, payload: dict | None = None,
    ) -> dict:
        """Resolve the mission lane pinned by its approval Answer.

        Approval is immutable authority for every attempt under the same
        digest, including retry runs and pipeline resumes.  Legacy approvals
        predate ``workflow_mode``; only those missions consult current policy,
        and the result says explicitly that it is a live-policy fallback.
        """
        mission = self.graph.require(mission_id)
        effective_payload = dict(mission.payload) if payload is None else payload
        mandatory_review = policy_mod.governance_review_required(
            mission_contract(effective_payload).writable_paths)
        approvals = []
        neighbors = getattr(self.graph, "neighbors", None)
        if callable(neighbors):
            for _, decision in neighbors(
                mission_id, edge_type="decides", direction="in",
            ):
                if getattr(decision, "type", None) != "Decision":
                    continue
                for _, answer in neighbors(
                    decision.id, edge_type="answers", direction="in",
                ):
                    if (getattr(answer, "type", None) == "Answer"
                            and answer.payload.get("choice") == "approve"):
                        approvals.append(answer)
        approval = max(
            approvals,
            key=lambda answer: (
                str(getattr(answer, "created_at", "")),
                str(getattr(answer, "id", "")),
            ),
            default=None,
        )
        if approval is not None:
            workflow_mode = approval.payload.get("workflow_mode")
            if workflow_mode in workflow_profiles_mod.WORKFLOW_MODES:
                try:
                    workflow_profile = workflow_profiles_mod.recorded_binding(
                        workflow_mode,
                        approval.payload.get("workflow_profile"))
                except ValueError as exc:
                    raise ServiceError(
                        "workflow.profile_binding_invalid",
                        str(workflow_mode)) from exc
                if mandatory_review and workflow_mode == workflow_profiles_mod.FAST:
                    return workflow_profiles_mod.lane(
                        workflow_profiles_mod.GUARDED,
                        source="mandatory_governance_review", answer_id=approval.id)
                lane = workflow_profiles_mod.lane(
                    workflow_mode, source="approval_answer",
                    answer_id=approval.id)
                lane["workflow_profile"] = workflow_profile
                return lane
        if mandatory_review:
            return workflow_profiles_mod.lane(
                workflow_profiles_mod.GUARDED, source="mandatory_governance_review")
        if effective_payload.get('protected_acceptance'):
            return workflow_profiles_mod.lane(
                workflow_profiles_mod.GUARDED,
                source="owner_protected_acceptance")
        if mission_contract(effective_payload).delivery.values.get(
                "integrate_upstream") is True:
            return workflow_profiles_mod.lane(
                workflow_profiles_mod.GUARDED,
                source="approved_upstream_integration")
        fast_path = MissionService._fast_path_for(effective_payload)
        # Legacy approvals predate profile binding.  They may follow the
        # historical Fast/Guarded fallback, but live policy must never upgrade
        # old authority into High assurance.
        fallback_mode = (
            workflow_profiles_mod.FAST
            if fast_path else workflow_profiles_mod.GUARDED)
        lane = workflow_profiles_mod.lane(
            fallback_mode, source="live_policy_fallback")
        lane["provenance"]["reason"] = "approval_answer_missing_workflow_mode"
        return lane

    def retry_run(self, mission_id: str) -> dict:
        """Re-run a still-approved mission after an infra-shaped failure
        (cancelled/lost/empty run). The approval digest is unchanged — the
        mission content it bound is exactly what runs again. Never reruns a
        mission whose run produced deliverable work (use retry_pipeline)."""
        from .storage.run_retry import retry
        return retry(self, mission_id)

    def retry_pipeline(self, mission_id: str, *, _expected_row: dict | None = None) -> dict:
        """First-class recovery: resume verification→review→delivery from a
        surviving worktree after a harness-side failure. Requires the run's
        supervisor outcome to be `succeeded` — never resurrects failed runs."""
        row = self._mission_row(mission_id)
        if _expected_row is None:
            from .storage.failed_pipeline import retry
            return retry(self, row)
        from .storage.pipeline_restart import require_candidate
        require_candidate(self, row, _expected_row)
        if row["state"] in ("FAILED", "RECOVERY_REQUIRED"):
            gate = remote_poll_mod.resume_collected(self, mission_id, row)
            if gate is not None:
                return gate
            MissionService._require_recovery_eligibility(
                MissionService._recovery_eligibility(self, mission_id, row=row), "retry_pipeline")
        if row["state"] == "RECOMPOSE_BLOCKED":
            return self._retry_recompose_blocked(mission_id, row)
        if row["state"] not in ("FAILED", "RECOVERY_REQUIRED", "VERIFYING", "REVIEWING"):
            # VERIFYING/REVIEWING are resumable: a service restart orphans
            # missions mid-pipeline (the stage thread dies with the server).
            raise ServiceError("retry.state_invalid", row["state"])
        if not row["run_id"]:
            raise ServiceError("retry.no_run")
        run = self.graph.require(row["run_id"])
        outcome = self._run_outcome(run)
        if not outcome or outcome.get("status") != "succeeded":
            raise ServiceError("retry.run_not_successful",
                               (outcome or {}).get("status"))
        allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
        if not Path(allocation.worktree_path).is_dir():
            raise ServiceError("retry.worktree_missing")
        manager = self._worktree_manager(allocation.repository_root)
        pipeline_recovery.record_resume(self, run.id)
        # This plain resume bypasses _set_state entirely (no state change
        # yet), so the episode-advance check that normally rides along with
        # every transition must be called directly here too.
        self._withdraw_advanced_pipeline_recovery_decisions(mission_id)
        self._verify_and_review(mission_id, run, allocation, manager,
                                payload_override=None, amendment=None,
                                cursor=self._cursor_for(mission_id, row),
                                verify_trigger="retry_pipeline")
        return pipeline_recovery.respond(self, mission_id, "pipeline_resume")

    def _retry_recompose_blocked(self, mission_id: str, row: dict) -> dict:
        return recompose_recovery.retry_blocked(self, mission_id, row)

    def _retry_native_composition(self, row: dict, delegated_by: str) -> dict:
        return recompose_recovery.retry_native_composition(self, row, delegated_by)

    def retry_delivery(self, mission_id: str) -> dict:
        """Idempotent: the Receipt check and remote recovery prevent duplicates.
        Delivery is bound to the EXACT reviewed head — if the worktree moved
        after review, an unreviewed head must never ship."""
        row = self._mission_row(mission_id)
        # Captured from the flow's initial observed row, before any fallible
        # inspection or overseer work below -- so a concurrent cancellation
        # committed after this point wins the compare-and-swap instead of
        # being silently overwritten by an inspection-failure or
        # artifact-invalidation transition still holding the earlier state.
        cursor = self._cursor_for(mission_id, row)
        if row["state"] in ("FAILED", "RECOVERY_REQUIRED"):
            MissionService._require_recovery_eligibility(
                MissionService._recovery_eligibility(
                    self, mission_id, row=row), "retry_delivery")
        if row["state"] not in ("FAILED", "RECOVERY_REQUIRED", "WAITING"):
            raise ServiceError("retry.state_invalid", row["state"])
        run = self.graph.require(row["run_id"])
        allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
        manager = self._worktree_manager(allocation.repository_root)
        try:
            head = manager.observe_head(allocation)
            dirty = manager.is_dirty(allocation)
        except GitInspectionError as exc:
            self._record_inspection_failure(
                run.id, exc, stage="delivery_retry")
            self._observe(
                mission_id, "RECOVERY_REQUIRED", trigger="inspection_failed",
                cursor=cursor,
                blocked=exc.blocking_reason("delivery inspection failed"),
            )
            return self.show(mission_id)
        reviewed_head = self._approved_review_head(run.id)
        if reviewed_head is None:
            raise ServiceError("retry.no_approved_review")
        if dirty or head != reviewed_head:
            self._observe(
                mission_id, "RECOVERY_REQUIRED", trigger="candidate_changed",
                cursor=cursor,
                blocked=("worktree dirty since review; a new run/review is required"
                         if dirty else
                         f"head changed since review ({reviewed_head[:12]} → "
                         f"{head[:12]}); a new run/review is required"),
            )
            return self.show(mission_id)
        payload = dict(self.graph.require(mission_id).payload)
        reviews = [node for _, node in self.graph.neighbors(
            run.id, edge_type="reviewed_by", direction="out")
            if node.type == "Review" and is_binding_review(node.payload)
            and node.payload.get("approve")]
        review = reviews[-1]
        try:
            stats = manager.observe_candidate_stats(allocation)
            live = overseer_mod.check_live(mission=payload, stats=stats)
            envelope = overseer_mod.assess_envelope(mission=payload, stats=stats)
        except GitInspectionError as exc:
            self._record_inspection_failure(run.id, exc, stage="delivery_retry")
            self._observe(
                mission_id, "RECOVERY_REQUIRED", trigger="inspection_failed",
                cursor=cursor,
                blocked=exc.blocking_reason("delivery inspection failed"))
            return self.show(mission_id)
        if (live.hard_violation
                or envelope.to_dict() != review.payload.get("envelope")):
            self._observe(
                mission_id, "RECOVERY_REQUIRED", trigger="candidate_changed",
                cursor=cursor,
                blocked="candidate bounds changed since review; a new review is required",
            )
            return self.show(mission_id)
        self._deliver(mission_id, run, allocation, head, payload, cursor=cursor)
        return self.show(mission_id)

    def _invalidate_artifacts(
        self, mission_id: str, run: Node, stage: str, error: str,
        blocked: str, digest: str | None = None,
        cursor: WorkflowCursor | None = None,
    ) -> None:
        """Record an artifact-identity invalidation and demand a fresh cycle."""
        close_advance_preparation()
        detail: dict = {"stage": stage, "error": error[:400]}
        if digest:
            detail["manifest_digest"] = digest
        self._event(run.id, "manifest.invalidated", detail)
        self._observe(
            mission_id, "RECOVERY_REQUIRED", trigger="candidate_changed",
            cursor=cursor, run_id=run.id, blocked=(
                f"{blocked}; a new verification and review cycle is required"))

    def _artifacts_match_review(
        self, mission_id: str, run: Node, allocation: WorktreeAllocation,
        head: str, payload: dict | None = None,
        cursor: WorkflowCursor | None = None,
    ) -> bool:
        """Re-observe the candidate immediately before delivery and require it
        to be byte-identical to what the approved review actually read."""
        review = next((node for _, node in reversed(self.graph.neighbors(
            run.id, edge_type="reviewed_by", direction="out"))
            if node.type == "Review" and is_binding_review(node.payload)
            and node.payload.get("approve")
            and node.payload.get("manifest_digest")), None)
        if review is None:
            self._invalidate_artifacts(
                mission_id, run, "delivery", "manifest.no_reviewed_manifest",
                "no approved review binds this candidate's artifact identities",
                cursor=cursor)
            return False
        manifest = review.payload.get("manifest")
        digest = str(review.payload.get("manifest_digest"))
        base = str(review.payload.get("base_commit"))
        try:
            if (not isinstance(manifest, dict)
                    or review.payload.get("head_commit") != head):
                raise ManifestError("manifest.review_binding_mismatch")
            effective_payload = (payload if payload is not None else
                                 dict(self.graph.require(mission_id).payload))
            receipt_validator = getattr(
                self, "_verification_receipts_valid", None)
            if (receipt_validator is not None
                    and not receipt_validator(
                        run, allocation, effective_payload, head)):
                raise ManifestError("verification.receipt_invalid")
            compare_observation(
                manifest_mod.generate_manifest(allocation.worktree_path, base, head),
                manifest=manifest, digest=digest,
            )
        except ManifestError as exc:
            self._invalidate_artifacts(
                mission_id, run, "delivery", str(exc),
                "changed artifacts differ from the reviewed candidate "
                f"({str(exc)[:200]})", digest, cursor=cursor)
            return False
        return True

    @staticmethod
    def _network_destinations_for(payload: dict) -> list[str] | None:
        """Return the declared kernel subset without relabeling legacy runs."""
        return enforced_network_destinations(payload)

    def _narrowed_verification_commands(self, allocation, head, commands):
        """Test-impact narrowing to what this host verified (a Mac shard is advisory on Linux); None when the manifest or plan fails."""
        try:
            manifest = manifest_mod.generate_manifest(allocation.worktree_path, allocation.base_commit, head)
            impact_plan = plan_test_impact(allocation.worktree_path, manifest.base_commit,
                                           manifest.head_commit, manifest.entries, commands)
        except (ManifestError, TestImpactError):
            return None
        return [list(command) for command in impact_plan.commands_on(_verification_platform())]

    def _verification_receipts_valid(
        self, run: Node, allocation: WorktreeAllocation,
        mission_payload: dict, head: str, *, narrower=None,
    ) -> bool:
        """Durable proof for this exact worktree; ``narrower`` defaults to test-impact narrowing (hints pass ``_keep_commands``, 2026-10-13)."""
        from .protected_acceptance import proof_valid
        if not proof_valid(self,mission_payload,run,allocation,head):return False
        commands = [list(command) for command in mission_payload.get("verification_commands") or []]
        if not commands:
            return True
        commands = _unique_commands((narrower or self._narrowed_verification_commands)(allocation, head, commands))
        if commands is None:
            return False
        receipts = [node for _, node in self.graph.neighbors(run.id, edge_type="receipt_of", direction="in")
                    if node.type == "Receipt" and node.payload.get("effect") == "verification"
                    and node.payload.get("schema") in VERIFICATION_RECEIPT_SCHEMAS]
        if not receipts:
            return False
        root = Path(str(run.payload["run_dir"])) / "verification"
        cwd = Path(allocation.worktree_path)
        network = bool(mission_payload.get("network"))
        destinations = MissionService._network_destinations_for(mission_payload)
        unused = list(receipts)
        used_output_paths: set[str] = set()
        for argv in commands:
            match = next((
                receipt for receipt in reversed(unused)
                if (receipt.payload.get("binding") or {}).get("argv") == argv
                and (receipt.payload.get("binding") or {}).get(
                    "head_commit") == head
                and validate_verification_receipt(
                    {
                        key: value for key, value in receipt.payload.items()
                        if key not in ("effect", "run")
                    },
                    cwd=cwd, argv=argv,
                    base_commit=str(allocation.base_commit), head_commit=head,
                    evidence_root=root, network=network, destinations=destinations,
                    timeout_seconds=receipt_timeout_seconds(receipt.payload, mission_payload),
                )
            ), None)
            if match is None:
                return False
            output = match.payload.get("output") or {}
            paths = {
                str((output.get(stream) or {}).get("path") or "")
                for stream in ("stdout", "stderr")
            }
            if (len(paths) != 2 or "" in paths
                    or paths & used_output_paths):
                return False
            used_output_paths.update(paths)
            unused.remove(match)
        return True

    def _persist_verification_receipts(
        self, mission_id: str, run: Node, observations: list[dict],
    ) -> None:
        for observation in observations:
            receipt_payload = observation.get("receipt")
            if not isinstance(receipt_payload, dict):
                continue
            receipt = self.graph.put_node(
                "Receipt",
                {**receipt_payload, "effect": "verification", "run": run.id},
                {"creator": "agentos", "mission": mission_id},
            )
            self.graph.put_edge(receipt.id, run.id, "receipt_of")

    def _approved_review_head(self, run_id: str) -> str | None:
        heads = [
            str(node.payload.get("head_commit"))
            for _, node in self.graph.neighbors(
                run_id, edge_type="reviewed_by", direction="out",
            )
            if node.type == "Review" and is_binding_review(node.payload)
            and node.payload.get("approve")
        ]
        return heads[-1] if heads else None

    def reconcile(self) -> list[dict]:
        """Startup: recorded runs vs live processes vs outcomes.

        Refuses while the startup canary barrier is closed so reconciliation
        (which can complete a run and dispatch via transition effects) never
        runs against engines that still lack a terminal canary result.
        """
        if not self.startup_canaries_ready:
            raise ServiceError(
                "startup_canaries_not_ready",
                "reconcile blocked until startup canaries complete",
            )
        # Idea settlement runs after the barrier, in the worker's
        # background recovery (agentos/worker.py _pipeline_watchdog).
        return list(self._native_reconcile(self))

    def _reconcile_launch_reservations(self) -> list[dict]:
        """Adopt supervisors that crossed the worker restart boundary.

        A launch reservation is durable before spawn.  Looking for its exact
        attachment before the ordinary RUNNING registry pass prevents startup
        from converting an observable launch into infrastructure loss.
        """
        return self._native_launch_reconcile(self)

    def _reconcile_orphaned_cohorts(self) -> list[dict]:
        """Clean a cohort only after its exact owner process has died."""
        launched = self.graph.events_matching(
            kind="best_of_n.cohort_launched", limit=1000)
        if not launched:
            return []
        resolved_run_ids = {
            str(event.payload.get("run_id"))
            for event in self.graph.events_matching(
                kind="best_of_n.cohort_resolved", limit=1000)
        }
        findings: list[dict] = []
        for event in launched:
            run_id = str(event.payload.get("run_id") or "")
            if not run_id or run_id in resolved_run_ids:
                continue
            if owner_finding := best_of_n_mod.live_cohort_owner_finding(
                    event.payload, identity_still_matches):
                findings.append(owner_finding)
                continue
            mission_id = str(event.payload.get("mission_id") or "")
            cleaned: list[str] = []
            for candidate in event.payload.get("candidates") or []:
                try:
                    manager = self._worktree_manager(
                        str(candidate["repository_root"]))
                    allocation = WorktreeAllocation(
                        run_id=str(candidate["run_dir_name"]),
                        repository_root=str(candidate["repository_root"]),
                        base_commit="", branch_name=str(candidate["branch_name"]),
                        worktree_path=str(
                            (manager.allocation_root
                             / str(candidate["run_dir_name"])).resolve()),
                        created_at=utc_now(),
                    )
                    if Path(allocation.worktree_path).exists():
                        manager.cleanup(allocation, force=True)
                    cleaned.append(str(candidate["ordinal"]))
                except Exception:
                    pass
                if mission_id:
                    self._release_launch_claim(
                        (mission_id if int(candidate["ordinal"]) == 1 else
                         candidate_claim_id(
                             mission_id, int(candidate["ordinal"]))))
            resolved_provenance = {"creator": "agentos"}
            if mission_id:
                resolved_provenance["mission"] = mission_id
            self.graph.put_node(
                "Event",
                {"kind": "best_of_n.cohort_resolved", "at": utc_now(),
                 "mission_id": mission_id, "run_id": run_id,
                 "selected_ordinal": None, "reason": "crash_recovered"},
                resolved_provenance,
            )
            findings.append({
                "run": run_id, "mission": mission_id,
                "action": "best_of_n_cohort_crash_recovered",
                "cleaned": cleaned,
            })
        return findings

    def observe_orphaned_pipelines(self) -> list[dict]:
        """Resume a restart-bound unchanged pipeline once, else ask Brian."""
        return self._native_reconcile(self, pipelines_only=True)

    def _restart_window(self) -> tuple[float, float, dict] | None:
        started = getattr(self, "worker_started_at", None)
        if (not isinstance(started, (int, float))
                or isinstance(started, bool)):
            return None
        previous = getattr(self, "previous_worker_heartbeat", None)
        lower = float(started)
        if isinstance(previous, dict):
            prior_at = previous.get("at")
            prior_start = previous.get("worker_started_at")
            if (isinstance(prior_at, (int, float))
                    and not isinstance(prior_at, bool)
                    and float(prior_at) <= float(started) + 1.0
                    and (not isinstance(prior_start, (int, float))
                         or float(prior_start) < float(started))):
                lower = float(prior_at)
        return lower, time.time(), previous if isinstance(previous, dict) else {}

    def _restart_correlates(
        self, *, mission_id: str, failure_at: float,
        require_prior_pipeline: bool = False,
    ) -> bool:
        window = self._restart_window()
        if window is None:
            return False
        lower, upper, previous = window
        if require_prior_pipeline and mission_id not in (
                previous.get("verifying_reviewing") or []):
            # The beat lists pipelines once per tick; one that began after
            # the last beat still belongs to the worker that stopped.
            from .storage.pipeline_restart import began_after_beat
            if not began_after_beat(self, mission_id, previous):
                return False
        return lower - 1.0 <= failure_at <= upper + 1.0

    def _pipeline_candidate_matches(self, row: dict) -> bool:
        run_id = str(row.get("run_id") or "")
        run = self.graph.get(run_id) if run_id else None
        if run is None:
            return False
        outcome = self._run_outcome(run)
        if not outcome or outcome.get("status") != "succeeded":
            return False
        try:
            allocation = WorktreeAllocation.from_dict(
                dict(run.payload["allocation"]))
            if not Path(allocation.worktree_path).is_dir():
                return False
            manager = self._recovery_worktree_observer(allocation)
            if manager.is_dirty(allocation):
                return False
            head = manager.observe_head(allocation)
        except (KeyError, TypeError, ValueError, OSError, WorktreeError):
            return False
        bindings = []
        for _, node in self.graph.neighbors(
                run_id, edge_type="produced", direction="out"):
            if (node.type == "Evidence" and node.payload.get("passed") is True
                    and isinstance(node.payload.get("manifest"), dict)):
                bindings.append(dict(node.payload))
            elif (node.type == "Event"
                  and node.payload.get("kind") == "manifest.observed"
                  and isinstance(node.payload.get("manifest"), dict)):
                bindings.append(dict(node.payload))
        if row.get("state") == "REVIEWING":
            bindings = [binding for binding in bindings
                        if binding.get("passed") is True]
        for binding in reversed(bindings):
            if binding.get("head_commit") != head:
                continue
            try:
                observed = manifest_mod.generate_manifest(
                    allocation.worktree_path,
                    str(binding["base_commit"]), head)
                compare_observation(
                    observed, manifest=binding["manifest"],
                    digest=str(binding["manifest_digest"]))
            except (KeyError, ManifestError):
                continue
            if (binding.get("passed") is True
                    and not self._verification_receipts_valid(
                        run, allocation,
                        dict(self.graph.require(str(row["mission_id"])).payload),
                        head)):
                continue
            return True
        return False

    def _claim_restart_recovery(
        self, *, row: dict, action: str, failure_at: float,
    ) -> Node | None:
        from .storage.pipeline_restart import claim
        return claim(self, row=row, action=action, failure_at=failure_at)

    def _automatic_pipeline_restart(self, row: dict) -> dict | None:
        mission_id = str(row["mission_id"])
        started = getattr(self, "worker_started_at", None)
        if (not isinstance(started, (int, float))
                or not self._restart_correlates(
                    mission_id=mission_id, failure_at=float(started),
                    require_prior_pipeline=True)
                or not self._pipeline_candidate_matches(row)):
            return None
        receipt = self._claim_restart_recovery(
            row=row, action="retry_pipeline", failure_at=float(started))
        if receipt is None:
            return {"mission": mission_id,
                    "action": "automatic_recovery_already_recorded"}
        self.retry_pipeline(mission_id, _expected_row=row)
        return {"mission": mission_id, "run": row.get("run_id"),
                "action": "retry_pipeline", "receipt_id": receipt.id}

    def recover_restart_failures(self) -> list[dict]:
        """Use one recorded budget-free recovery hint in this restart window."""
        from .storage.failed_recovery import recover
        return recover(self)

    # -- projections -------------------------------------------------------
    def retry_refusal(self, mission_id: str, action: str) -> dict | None:
        """Why retry_run, retry_pipeline or retry_delivery would be refused for
        the Build's current state; None when it may run. The Brain asks this
        before it asks the owner: on 2026-11-05 the owner authorized two
        retry_delivery asks for DRAFT_READY Builds and a retry_run that
        recovery policy ruled out, and all three failed when they ran."""
        row = self._mission_row(mission_id)
        if row["state"] in _RESUMABLE_RETRY_STATES.get(action, ()):
            return None
        if retry_admitted(MissionService._recovery_eligibility(self, mission_id, row=row), row, action,
                          lambda candidate: self._pipeline_candidate_matches(candidate)):
            from .brain_recovery import lapsed_retry_refusal
            return lapsed_retry_refusal(self, mission_id, row, action)
        return {"mission_id": mission_id, "state": row["state"], "requested_action": action,
                "recovery_hint": self.recovery_hint(mission_id, row=row)}

    def recovery_hint(self, mission_id: str, *, row: dict | None = None) -> dict[str, str | None]:
        """Thin public projection of the shared recovery eligibility result."""
        row = row if row is not None else self._mission_row(mission_id)
        from .brain_recovery import lapsed_retry_hint, launch_approval_hint
        if hint := launch_approval_hint(self, mission_id, row):
            return hint
        if row["state"] == "DRAFT_READY" and row["run_id"]:
            if hint := delivery_cards.gate_blocked_hint(row.get("blocked_reason")):
                return hint
            observation = self.delivery._latest_pull_request_readiness(row["run_id"])
            readiness = (
                observation.payload.get("readiness")
                if observation is not None else None
            )
            readiness_reasons = {
                "conflicting": (
                        "GitHub reports that the delivered draft pull request "
                        "conflicts with its base branch. The reviewed head must "
                        "not be edited in place; create a superseding Build "
                        "from the current base."
                    ),
                "head_changed": (
                        "GitHub reports that the delivered draft pull request "
                        "head changed after review. The recorded review no "
                        "longer covers the live head; create a superseding "
                        "Build from the current base."
                    ),
            }
            if readiness in readiness_reasons:
                return {"recommended_action": None, "reason": readiness_reasons[readiness]}
        result = self._recovery_eligibility(mission_id, row=row, receipt_validator=_hint_receipt_validator(self))
        failure_cause = (
            self._recovery_failure_cause(mission_id)
            if row["state"] in ("FAILED", "RECOVERY_REQUIRED") else None
        )
        reason = result.reason
        if failure_cause:
            reason += f" Failure cause: {failure_cause}."
        return pipeline_recovery.interruption_hint(self, row, default=lapsed_retry_hint(self, mission_id, row, resumable_hint({
            "recommended_action": result.recommended_action, "reason": recompose_recovery.hint_reason(row, reason)},
            row, result, lambda candidate: self._pipeline_candidate_matches(candidate))))

    def _recovery_failure_cause(self, mission_id: str) -> str | None:
        causes = [
            str(node.payload.get("failure_cause") or "")
            for _, node in self.graph.neighbors(
                mission_id, edge_type="decides", direction="in")
            if (getattr(node, "type", None) == "Decision"
                and node.payload.get("kind") == "fix_exhausted_disposition"
                and node.payload.get("failure_cause"))
        ]
        return causes[-1] if causes else None

    def _recovery_eligibility(
        self, mission_id: str, *, row: dict | None = None, receipt_validator=None,
    ) -> RecoveryEligibility:
        """Observe and normalize facts, then delegate every decision to policy."""
        row = row or self._mission_row(mission_id)
        state = row["state"]
        if state in ("MERGED", "CANCELLED") or state not in (
                "FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED"):
            return recovery_eligibility(
                (state, False, state in ("MERGED", "CANCELLED")),
                (False, None, False, False), (False, False))
        successor = MissionService._known_recovery_successor(self, mission_id)
        disposition_action, parked = MissionService._recovery_disposition(
            self, mission_id, row=row)
        if parked and state != "RECOMPOSE_BLOCKED":
            return recovery_eligibility((state, False, False), (False, None, False, False),
                                        (False, False), (disposition_action, parked, successor))
        if not row["run_id"]:
            dispatch_failed = str(row.get("blocked_reason") or "").startswith(
                _DISPATCH_FAILURE_BLOCKED_PREFIXES)
            return recovery_eligibility(
                (state, False, False), (False, None, False, False),
                (False, False), (disposition_action, parked, successor),
                dispatch_failed=dispatch_failed)
        run = getattr(self.graph, "get", self.graph.require)(row["run_id"])
        if run is None:
            return recovery_eligibility(
                (state, False, False), (False, None, False, False),
                (False, False), (disposition_action, parked, successor))
        mission = self.graph.require(mission_id)
        try:
            allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
            worktree_exists = Path(allocation.worktree_path).is_dir()
        except (KeyError, TypeError, ValueError):
            allocation = None
            worktree_exists = False
        binding_reviews = [node for _, node in self.graph.neighbors(
            run.id, edge_type="reviewed_by", direction="out")
            if node.type == "Review" and is_binding_review(node.payload)]
        reviews, review_blocked, review_infra_failed = _binding_review_facts(binding_reviews)
        inspection_certain = True
        reviewed_head = None
        observed_head = None
        candidate_dirty = None
        if reviews and worktree_exists and allocation is not None:
            # The receipt-validity half of this inspection regenerates the
            # change manifest and impact plan (~0.5s of git subprocesses
            # per candidate); the Builds LIST calls this for every failed
            # mission, which grew to 283 subprocesses and a 34s response
            # as failures accumulated (profiled live 2026-08-11; the iOS
            # app timed out entirely). Receipts are append-only and the
            # manifest reads only the committed tree at the reviewed head,
            # so that half memoizes per (run, reviewed head). Cleanliness
            # and the observed HEAD are re-observed on every call: editing
            # a tracked file moves no git metadata a stat could watch, so
            # no cheap marker can invalidate a cached observation.
            try:
                observer = getattr(
                    self, "_recovery_worktree_observer",
                    MissionService._recovery_worktree_observer)
                manager = observer(allocation)
                review_head = getattr(
                    self, "_approved_review_head",
                    lambda run_id: MissionService._approved_review_head(
                        self, run_id))
                reviewed_head = review_head(run.id)
                candidate_dirty = manager.is_dirty(allocation)
                if not candidate_dirty:
                    observed_head = manager.observe_head(allocation)
                # Git intactness alone is not candidate intactness: the
                # same delivery-time receipt-validity authority
                # (`_verification_receipts_valid`) has to agree the exact
                # reviewed head still holds durable verification proof, or
                # retry_delivery would be offered against a candidate the
                # delivery validator immediately rejects again.
                if receipt_validator is None:
                    receipt_validator = getattr(
                        self, "_verification_receipts_valid", None)
                if (reviewed_head and not candidate_dirty
                        and observed_head == reviewed_head):
                    if receipt_validator is None:
                        review_intact = True
                    else:
                        cache = getattr(
                            self, "_recovery_inspection_cache", None)
                        if cache is None:
                            cache = self._recovery_inspection_cache = {}
                        validator_identity = id(getattr(
                            receipt_validator, "__func__",
                            receipt_validator))
                        cache_key = (
                            run.id, reviewed_head, validator_identity)
                        receipts_ok = (None if state == "RECOMPOSE_BLOCKED"
                                       else cache.get(cache_key))
                        if receipts_ok is None:
                            receipts_ok = bool(receipt_validator(
                                run, allocation, dict(mission.payload),
                                reviewed_head))
                            # An exception above bypasses this store, so an
                            # uncertain validation is never frozen — it
                            # retries on the next call.
                            cache[cache_key] = receipts_ok
                        if receipts_ok:
                            review_intact = True
            except (OSError, WorktreeError):
                inspection_certain = False
        else:
            review_intact = False
        review_intact = locals().get("review_intact", False)
        registry = getattr(self, "registry", None)
        outcome = (PreparedCandidateMixin._run_outcome(self, run)
                   if registry is not None else None)
        # Lightweight delivery-inspection test seams do not own a live run
        # registry. Preserve reviewed-candidate admission so retry_delivery's
        # mechanical Git recheck can record a fail-closed inspection error.
        # Production services always have a registry and use its run outcome.
        if registry is None and reviews:
            return recovery_eligibility(
                (state, False, False), (True, "succeeded", True, False),
                (True, True), (disposition_action, parked, successor),
            )
        candidate_available = worktree_exists if state == "RECOMPOSE_BLOCKED" else False
        if (state != "RECOMPOSE_BLOCKED"
                and outcome and outcome.get("status") == "succeeded"
                and worktree_exists and allocation is not None):
            try:
                observer = getattr(
                    self, "_recovery_worktree_observer",
                    MissionService._recovery_worktree_observer)
                manager = observer(allocation)
                observe_stats = getattr(
                    self, "_observe_candidate_stats",
                    MissionService._observe_candidate_stats)
                stats = observe_stats(manager, allocation)
                if stats.get("files"):
                    candidate_available = True
            except (OSError, WorktreeError):
                inspection_certain = False
        decision_id = row.get("decision_id")
        approvals = ([node for _, node in self.graph.neighbors(
            decision_id, edge_type="answers", direction="in")
            if node.payload.get("choice") == "approve"] if decision_id else [])
        approval_valid = False
        if approvals:
            try:
                check_approval(dict(mission.payload),
                               approved_digest=str(approvals[-1].payload["digest"]),
                               approved_base_commit=str(approvals[-1].payload["base_commit"]))
                approval_valid = True
            except (MissionError, KeyError):
                pass
        normalized_outcome = (outcome or {}).get("status")
        if (state != "RECOMPOSE_BLOCKED" and normalized_outcome == "succeeded"
                and not candidate_available):
            normalized_outcome = "empty"
        infrastructure_shaped = normalized_outcome in ("empty", "provider_failed")
        run_artifacts = list(self.graph.neighbors(run.id, edge_type="produced", direction="out"))
        recovery_events = run_artifacts + mission_recovery_events(self.graph, mission_id)
        executor_incomplete_explicit = False
        for _, event in recovery_events:
            if getattr(event, "type", None) != "Event":
                continue
            trigger = str(event.payload.get("trigger") or "")
            kind = str(event.payload.get("kind") or "")
            # `supervisor_lost` is the trigger every remote lifecycle failure
            # records (a lost or replaced worker, a failed artifact sync or
            # candidate return); a remote run has no local outcome file to
            # make the shape visible any other way.
            if trigger in RECOVERY_INFRA_TRIGGERS:
                infrastructure_shaped = True
            if any(marker in kind for marker in RECOVERY_INFRA_KIND_MARKERS):
                infrastructure_shaped = True
            if (kind == "run.incomplete"
                    and event.payload.get("reason") == "executor_reported_incomplete"
                    and not is_empty_incomplete_report(str(event.payload.get("detail") or ""))):
                executor_incomplete_explicit = True
        blocked_reason = str(row.get("blocked_reason") or "").casefold()
        if any(marker in blocked_reason for marker in (
            "infrastructure failure", "supervisor lost", "runner lost",
            "review infrastructure", "verification infrastructure",
            "run.provider_failed",
        )):
            infrastructure_shaped = True
        executor_incomplete = blocked_reason.startswith("run.executor_incomplete")
        executor_interrupted = blocked_reason.startswith(
            "run.executor_interrupted")
        delivered_commit = None
        candidate_head = observed_head if candidate_dirty is False else None
        if (candidate_head is None and state != "RECOMPOSE_BLOCKED"
                and normalized_outcome == "succeeded" and candidate_available
                and worktree_exists and allocation is not None and inspection_certain):
            try:
                observer = getattr(
                    self, "_recovery_worktree_observer",
                    MissionService._recovery_worktree_observer)
                manager = observer(allocation)
                candidate_dirty = manager.is_dirty(allocation)
                if not candidate_dirty:
                    candidate_head = manager.observe_head(allocation)
            except (OSError, WorktreeError):
                candidate_head = None
        if (candidate_head and state != "RECOMPOSE_BLOCKED" and allocation is not None
                and inspection_certain):
            delivered_commit = self._recovery_delivered_commit(
                allocation.repository_root, allocation.base_commit, candidate_head)
        from .dependency_recovery import proof as dependency_recovery_proof, restrict_unchanged
        result = recovery_eligibility(
            (state, approval_valid, False),
            (True, normalized_outcome, candidate_available,
             "auto-fix exhausted" in str(row.get("blocked_reason") or ""),
             inspection_certain, infrastructure_shaped, reviewed_head,
             observed_head, candidate_dirty, executor_incomplete,
             executor_interrupted, executor_incomplete_explicit, delivered_commit),
            (bool(reviews), review_intact, review_blocked, review_infra_failed),
            (disposition_action, parked, successor),
            dependency_repaired=bool(dependency_recovery_proof(run.payload, mission.payload, row.get('blocked_reason'))),
        )
        from .failure_cause import diagnose_verification_retry, fresh_run_for_dead_check
        result = restrict_unchanged(result, run.payload, self)
        return fresh_run_for_dead_check(diagnose_verification_retry(result, run_artifacts,
            head=candidate_head, dirty=candidate_dirty,
            repo_root=getattr(allocation, 'worktree_path', '')), row.get("blocked_reason"))

    def _known_recovery_successor(self, mission_id: str) -> str | None:
        """A successor is known only through the graph's validated Mission edge."""
        successors = [
            node for _, node in self.graph.neighbors(
                mission_id, edge_type="supersedes", direction="in")
            if getattr(node, "type", None) == "Mission"
        ]
        return successors[-1].id if successors else None

    def _recovery_disposition(
        self, mission_id: str, *, row: dict,
    ) -> tuple[str | None, bool]:
        if str(row.get("blocked_reason") or "").startswith(
                "parked after fix exhaustion"):
            return None, True
        if str(row.get("blocked_reason") or "").startswith("replan requested"):
            return "replan_requested", False
        decisions = []
        for _, node in self.graph.neighbors(
            mission_id, edge_type="decides", direction="in",
        ):
            if (getattr(node, "type", None) == "Decision"
                    and node.payload.get("kind") == "fix_exhausted_disposition"
                    and not self.graph.neighbors(
                        node.id, edge_type="answers", direction="in")):
                decisions.append(node)
        if not decisions:
            return None, False
        severity = str(decisions[-1].payload.get("severity") or "")
        return ("continue" if severity == "light" else "replan"), False

    def _open_unpark_decision(self, mission_id: str) -> Node | None:
        """The single open (unanswered) unpark Decision for this mission, if
        any. Bound to the mission only, never to a requested action, so a
        second retry call (same action or not) never opens a second one."""
        return next((
            node for node in self.graph.iter_type(
                "Decision")
            if node.payload.get("kind") == "recovery_unpark"
            and node.payload.get("mission_id") == mission_id
            and not self.graph.neighbors(
                node.id, edge_type="answers", direction="in")
        ), None)

    def _unpark_recovery_decision(
        self, mission_id: str, action: str, *, row: dict,
    ) -> tuple[Node, bool]:
        """Record one owner choice to unpark a mission parked after fix
        exhaustion, bound to the exact action that first requested it.
        Idempotent: while the Decision is open, callers get it back
        unchanged rather than a duplicate."""
        existing = self._open_unpark_decision(mission_id)
        if existing is not None:
            return existing, False
        mission = self.graph.require(mission_id)
        from .delivery_cards import unpark_payload
        decision = self.graph.put_node(
            "Decision", unpark_payload(mission, row, action),
            {"creator": "agentos", "mission": mission_id},
        )
        self.graph.put_edge(decision.id, mission_id, "decides")
        self._event(mission_id, "recovery.unpark_requested", {
            "decision_id": decision.id, "action": action,
        })
        try:
            self.notifier.notify(decision)
        except Exception:
            # The durable Decision is the source of truth. A transport
            # failure cannot turn notification delivery into an unpark.
            pass
        return decision, True

    def _recovery_unpark_gate(
        self, mission_id: str, row: dict, action: str,
    ) -> dict | None:
        """Parked missions no longer flatly refuse retry_run/retry_pipeline.
        Returns an owner-facing pointer to the (possibly pre-existing) open
        unpark Decision, or None when the mission is not parked so the
        caller's normal eligibility gate applies unchanged."""
        _, parked = MissionService._recovery_disposition(
            self, mission_id, row=row)
        if not parked:
            return None
        decision, created = self._unpark_recovery_decision(
            mission_id, action, row=row)
        return {
            "mission_id": mission_id,
            "decision_id": decision.id,
            "requested_action": action,
            "outcome": (
                "decision_requested" if created else "decision_already_recorded"
            ),
        }

    def _recovery_decision_id(self, mission_id: str) -> str | None:
        for _, node in self.graph.neighbors(
            mission_id, edge_type="decides", direction="in",
        ):
            if (getattr(node, "type", None) == "Decision"
                    and node.payload.get("kind") == "fix_exhausted_disposition"
                    and not self.graph.neighbors(
                        node.id, edge_type="answers", direction="in")):
                return node.id
        return None

    @staticmethod
    def _recovery_worktree_observer(
        allocation: WorktreeAllocation,
    ) -> WorktreeManager:
        """Build the read-only portion of WorktreeManager without mkdir.

        Recovery projection runs on list/detail/notification reads. The normal
        manager constructor creates its allocation root, which is appropriate
        for execution but forbidden here. Observation methods need only these
        resolved path fields and the manager's hardened read-only git helpers.
        """
        manager = object.__new__(WorktreeManager)
        manager.repository_root = Path(allocation.repository_root).resolve()
        manager.allocation_root = Path(allocation.worktree_path).resolve().parent
        return manager

    @staticmethod
    def _recovery_git(
        repo_root: str, args: list[str], *, input_text: str | None = None,
    ) -> subprocess.CompletedProcess:
        """One read-only git invocation for the delivered-patch probe.

        Never fetches — reads whatever origin/main the local repository
        already observed, the same convention `spec_gate._base_freshness`
        uses ("repair the local Git observation ... do not fetch or claim
        freshness"). Any launch failure is the caller's problem to treat as
        an inconclusive observation, never a raised error here.
        """
        kwargs: dict = {"cwd": repo_root, "text": True,
                         "capture_output": True, "timeout": 60}
        if input_text is None:
            kwargs["stdin"] = subprocess.DEVNULL
        else:
            kwargs["input"] = input_text
        return subprocess.run(["git", *args], **kwargs)

    def _recovery_origin_main_patch_ids(
        self, repo_root: str,
    ) -> tuple[str, dict[str, str]] | None:
        """Read-only origin/main patch-id index, cached per observed head.

        `git patch-id` fingerprints a diff's actual content, invariant to
        which commit or rebase carried it — exactly what "this outcome
        already landed on main" needs to prove, where a plain SHA or path
        comparison would miss a squashed or rebased delivery. Bounded to
        the most recent `_RECOVERY_ORIGIN_MAIN_SCAN_LIMIT` commits and
        cached by the observed origin/main head, so a list view holding
        many failed missions against an unmoved origin/main pays this scan
        once, not once per mission. Returns None on any inspection gap —
        never raises — so callers leave the existing recovery
        recommendation unchanged.
        """
        run = getattr(self, "_recovery_git", MissionService._recovery_git)
        try:
            origin = run(repo_root, ["rev-parse", "--verify", "origin/main^{commit}"])
        except (OSError, subprocess.SubprocessError):
            return None
        origin_head = (origin.stdout or "").strip()
        if origin.returncode != 0 or not _RECOVERY_COMMIT_SHA_RE.fullmatch(origin_head):
            return None
        cache = getattr(self, "_recovery_origin_main_cache", None)
        if cache is None:
            cache = self._recovery_origin_main_cache = {}
        key = (str(repo_root), origin_head)
        if key in cache:
            return origin_head, cache[key]
        try:
            history = run(repo_root, [
                "log", "-p", NO_EXTERNAL_DIFF,
                f"-n{_RECOVERY_ORIGIN_MAIN_SCAN_LIMIT}", origin_head,
            ])
        except (OSError, subprocess.SubprocessError):
            return None
        if history.returncode != 0:
            return None
        try:
            patch_ids = run(
                repo_root, ["patch-id", "--stable"], input_text=history.stdout)
        except (OSError, subprocess.SubprocessError):
            return None
        if patch_ids.returncode != 0:
            return None
        mapping: dict[str, str] = {}
        for line in (patch_ids.stdout or "").splitlines():
            parts = line.split()
            if (len(parts) == 2 and _RECOVERY_COMMIT_SHA_RE.fullmatch(parts[0])
                    and _RECOVERY_COMMIT_SHA_RE.fullmatch(parts[1])):
                mapping.setdefault(parts[0], parts[1])
        cache[key] = mapping
        return origin_head, mapping

    def _recovery_delivered_commit(
        self, repo_root: str, base_commit: str, candidate_head: str,
    ) -> str | None:
        """The origin/main commit whose patch exactly matches the retained
        candidate's, if one landed after `base_commit`.

        Read-only and best-effort throughout: any inspection gap (no
        observable origin/main, a failing Git command) returns None so the
        caller's existing recovery recommendation is left unchanged. A
        writable-path or file-name overlap is never treated as evidence
        here — only an exact `git patch-id` match counts.
        """
        resolved = self._recovery_origin_main_patch_ids(repo_root)
        if resolved is None:
            return None
        _origin_head, patch_ids = resolved
        if not patch_ids:
            return None
        run = getattr(self, "_recovery_git", MissionService._recovery_git)
        try:
            diff = run(repo_root, [
                "diff", NO_EXTERNAL_DIFF, base_commit, candidate_head, "--"])
        except (OSError, subprocess.SubprocessError):
            return None
        if diff.returncode != 0 or not (diff.stdout or "").strip():
            return None
        try:
            candidate_id_proc = run(
                repo_root, ["patch-id", "--stable"], input_text=diff.stdout)
        except (OSError, subprocess.SubprocessError):
            return None
        if candidate_id_proc.returncode != 0:
            return None
        line = (candidate_id_proc.stdout or "").strip()
        if not line:
            return None
        commit = patch_ids.get(line.split()[0])
        if commit is None:
            return None
        try:
            ancestor = run(
                repo_root, ["merge-base", "--is-ancestor", base_commit, commit])
        except (OSError, subprocess.SubprocessError):
            return None
        if ancestor.returncode != 0:
            return None
        return commit

    @staticmethod
    def _require_recovery_eligibility(
        eligibility: RecoveryEligibility, action: str,
    ) -> None:
        if getattr(eligibility, action) != "eligible":
            raise ServiceError(eligibility.rejection_code, {
                "requested_action": action, "recovery_hint": {
                    "recommended_action": eligibility.recommended_action,
                    "reason": eligibility.reason,
                }})

    def show(self, mission_id: str) -> dict:
        # These details contain live, read-only repository observations:
        # SPEC_READY checks origin/main and registry files, while
        # RECOMPOSE_BLOCKED checks retained-worktree identity. A graph-token
        # cache cannot prove those external facts stayed fixed between reads.
        row = self._maybe_mission_row(mission_id)
        if row is not None and row["state"] in (
                "SPEC_READY", "RECOMPOSE_BLOCKED"):
            return self._mission_detail(mission_id)
        with self._mission_show_cache_lock:
            before = self.graph.mutation_token()
            cache_key = (mission_id, *before)
            if (
                cache_key == self._mission_show_cache_key
                and self._mission_show_cache_detail is not None
            ):
                return refresh_mission_evidence(self.graph, self._mission_show_cache_detail)
            detail = self._mission_detail(mission_id)
            after = self.graph.mutation_token()
            if after == before:
                self._mission_show_cache_key = cache_key
                self._mission_show_cache_detail = detail
            return detail

    def mission_status(self, mission_id: str) -> dict:
        """Current status without constructing the full evidence report."""
        return self._mission_detail(mission_id, summary=True)

    def _mission_detail(self, mission_id: str, *, summary: bool = False) -> dict:
        row = self._mission_row(mission_id)
        mission = self.graph.require(mission_id)
        event_nodes: dict[str, Node] = {}
        pr_url = None
        review = None
        evidence = None
        evidence_nodes: list[Node] = []
        execution_host = "local"
        execution_admission = None
        if row["run_id"]:
            current_run = self.graph.get(row["run_id"])
            if current_run is not None:
                execution_host = str(current_run.payload.get("execution_host") or "local")
                value = current_run.payload.get("execution_admission")
                if isinstance(value, Mapping):
                    execution_admission = dict(value)
            for _, node in self.graph.neighbors(row["run_id"], direction="out"):
                if summary and node.type != "PullRequest":
                    continue
                if node.type == "Event":
                    event_nodes[node.id] = node
                elif node.type == "PullRequest":
                    pr_url = node.payload.get("url")
                elif node.type == "Review" and is_binding_review(node.payload):
                    review = node.payload
                elif node.type == "Evidence":
                    evidence_nodes.append(node)
        settlement = self._mission_settlement.settlement(
            mission_id, row["state"], row["run_id"])
        status = {
            "mission_id": mission_id,
            "state": row["state"],
            "displayed_state": settlement.displayed_state,
            "superseded_by": settlement.superseded_by,
            "merged": settlement.merged,
            "blocked_reason": row["blocked_reason"],
            "goal": mission.payload.get("goal"),
            "created_at": mission.created_at,
            "mission_digest": mission_digest(dict(mission.payload)),
            "conversation_id": row["conversation_id"],
            "decision_id": row["decision_id"],
            "recovery_decision_id": self._recovery_decision_id(mission_id),
            "run_id": row["run_id"],
            "execution_host": execution_host,
            "pull_request_url": pr_url,
            "updated_at": row["updated_at"],
            "recovery_hint": self.recovery_hint(mission_id),
        }
        if summary:
            return compact_mission_detail(status)
        fast_path = policy_mod.fast_path_enabled()
        claim = mission_evidence_claim(self.graph, fast_path=fast_path)
        for _, node in self.graph.neighbors(
            mission_id, edge_type="produced", direction="out",
        ):
            if node.type == "Event":
                event_nodes[node.id] = node
            elif (
                execution_admission is None
                and node.type == "Evidence"
                and node.payload.get("kind") == "execution_admission"
            ):
                execution_admission = {
                    key: value for key, value in node.payload.items()
                    if key != "kind"
                }
        if evidence_nodes:
            verification_nodes = verification_evidence(evidence_nodes)
            evidence_node = max(
                verification_nodes,
                key=lambda node: (node.created_at, node.id),
                default=None,
            )
            if evidence_node is not None:
                from .build_product import _fast_path_skip_metadata
                skipped = _fast_path_skip_metadata(
                    evidence_node.payload,
                    [node.payload for node in event_nodes.values()],
                ) or {}
                evidence = {
                    "passed": (
                        None if skipped.get("verification") is True
                        else evidence_node.payload.get("passed")
                    ),
                    "commands": len(evidence_node.payload.get("observations") or []),
                    "head_commit": evidence_node.payload.get("head_commit"),
                    "skipped": skipped,
                    "created_at": evidence_node.created_at,
                }
        mission_ref = node_ref(mission_id, "Mission", mission.payload.get("goal"))
        from .evidence import host_proof_failures
        from .outcome import outcome_receipt
        receipt = outcome_receipt(
            self.graph, (bundle := collect_mission_bundle(self.graph, mission_id)),
            mission_snapshot=(row["state"], row["run_id"]),
            settlement_projection=self._mission_settlement)
        preflight = (
            preflight_verification(
                [list(argv) for argv in mission.payload.get("verification_commands") or []],
                writable_paths=list(mission.payload.get("writable_paths") or []),
                repo_root=str(
                    (mission.payload.get("repository") or {}).get("root") or ""
                ) or None,
                payload=dict(mission.payload),
            ) + spec_gate.repair_notices(mission.payload.get("planning_readiness_repairs"))
            if row["state"] in ("DRAFT", "PLANNING", "SPEC_READY") else []
        )
        obligation_findings = (
            obligation_preapproval_findings(dict(mission.payload))
            if row["state"] in ("DRAFT", "PLANNING", "SPEC_READY") else []
        )
        return {
            **status,
            "mission_ref": mission_ref,
            "story": self.queries.mission_story(mission, row),
            "mission": dict(mission.payload),
            "execution_role": mission_execution_role(dict(mission.payload)),
            "engine_mix": mission_engine_mix(dict(mission.payload)),
            "decision_ref": node_ref(row["decision_id"], "Decision",
                                      "Approval decision"),
            "recovery_successor": self._known_recovery_successor(mission_id),
            "host_context": self._host_context(execution_host,
                str(mission.payload.get("engine") or "codex")),
            "events": [
                node.payload for node in sorted(
                    event_nodes.values(),
                    key=lambda node: (
                        str(node.payload.get("at") or node.created_at), node.id,
                    ),
                )
            ],
            "evidence": evidence,
            "host_proof_failures": host_proof_failures(bundle, run_id=row["run_id"]),
            "review": review,
            # Only unapproved missions have live preflight findings. Later
            # states retain the approval-time findings on the Answer record.
            "preflight": preflight,
            "obligation_findings": obligation_findings,
            "spec_readiness": (
                spec_gate.evaluate(
                    dict(mission.payload), mission_id=mission_id,
                    graph=self.graph, preflight_findings=preflight)
                if row["state"] == "SPEC_READY" else None
            ),
            **mission_accounting(self.graph, mission),
            "containment": engine_claim(str(mission.payload.get("engine") or ""),
                                         network=bool(mission.payload.get("network"))),
            "execution_admission": execution_admission,
            "evidence_claim": claim,
            "related_missions": self._related_missions(mission_id),
            "admission": self._admission_projection(
                mission_id, dict(mission.payload), row,
                provisional=row["state"] in ("DRAFT", "PLANNING", "SPEC_READY")),
            "outcome_receipt": receipt,
        }

    def list_missions(
        self, *, states: tuple[str, ...] | None = None,
        include_recovery_hint: bool = True,
    ) -> list[dict]:
        """Internal mission summaries, newest first.

        Omitting ``states`` preserves the compatibility projection for CLI,
        MCP, and other in-process callers: every mission, with no latest-N cap.
        Resident control-plane loops may request only the states they can act
        on. This never verifies the graph chain. The public HTTP collection is
        page-bounded separately via ``mission_summary_page``; both projections
        share one row builder.

        Callers that provably discard recovery controls may opt out of the
        comparatively expensive recovery observation. Public mission and
        Build projections retain the default truthful hint contract.
        """
        from .storage.mission_rows import PostgresMissionRows
        rows = PostgresMissionRows(self.graph.database, self.graph.scope, self.graph.project).all_current(states=states)
        return [
            self._mission_summary_row(
                row, include_recovery_hint=include_recovery_hint)
            for row in rows
        ]

    def mission_summary_row(self, mission_id: str) -> dict | None:
        """One Mission's ``list_missions`` row without its recovery hint, or
        None when it does not exist."""
        row = self._maybe_mission_row(mission_id)
        return self._mission_summary_row(row, include_recovery_hint=False) if row else None

    @staticmethod
    def _operator_mission_version(row: Mapping[str, object]) -> str:
        """Stable compare-and-claim token for one reducer-owned version."""
        binding = {
            "mission_id": row.get("mission_id"),
            "workflow_version": int(row.get("workflow_version") or 0),
            "state": row.get("state"),
            "run_id": row.get("run_id"),
        }
        encoded = json.dumps(
            binding, sort_keys=True, separators=(",", ":")).encode()
        return "sha256:" + hashlib.sha256(encoded).hexdigest()

    def operator_mission_version(self, mission_id: str) -> str:
        """Return the current compare-and-claim token for one Mission."""
        return self._operator_mission_version(self._mission_row(mission_id))

    def _same_repository(self, left: object, right: object) -> bool:
        """Compare checkout observations through operational repo identity.

        Graph payloads retain the checkout path observed when they were
        written.  Operator projections must not turn those durable facts into
        separate repositories merely because Brain is serving another clone.
        Exact paths remain equal even if owner-managed identity configuration
        is temporarily invalid; different paths fail closed on that error.
        """
        # bounded_resolve so a recorded root on a wedged filesystem
        # degrades to a non-match instead of hanging the caller.
        if bounded_resolve(left) == bounded_resolve(right):
            return True
        if str(left) == str(right):
            return True
        try:
            return (
                self._canonical_repository_identity(str(left))
                == self._canonical_repository_identity(str(right))
            )
        except RepositoryIdentityError:
            return False

    def _operator_repository_roots(self, repo_root: str) -> tuple[str, ...]:
        """Recorded roots that currently resolve to Brain's repository."""
        roots = [repo_root]
        roots.extend(
            str(entry.get("root") or "")
            for entry in self.known_repositories()
            if entry.get("root")
            and self._same_repository(entry["root"], repo_root)
        )
        stable = []
        seen = set()
        for root in roots:
            normalized = bounded_resolve(root)
            if normalized and normalized not in seen:
                stable.append(normalized)
                seen.add(normalized)
        return tuple(stable)

    def _operator_board_decisions(
        self, repo_root: str, mission_ids: set[str],
    ) -> list[dict]:
        from .storage.read_batch import batch
        with batch(self.graph):  # ProjectGraph reads reuse the open-card facts
            return self._board_decisions(repo_root, mission_ids)

    def _board_decisions(self, repo_root: str, mission_ids: set[str]) -> list[dict]:
        stable = []
        resolved = self._board_decision_targets(self.open_decisions())
        # Two batched reads per board, not two node fetches per card.
        missions = nodes_by_id(self.graph, [row[4] for row in resolved if row[4]])
        for entry, decision_id, payload, target, mission_id in resolved:
            mission_node = missions.get(mission_id) if mission_id else None
            repository = mission_node.payload.get("repository") \
                if mission_node is not None else None
            mission_root = repository.get("root") \
                if isinstance(repository, dict) else None
            idea_id, visible = decision_in_repository(
                self.graph, decision_id, payload, repo_root=repo_root,
                mission_ids=mission_ids, mission_id=mission_id,
                mission_root=mission_root,
                same_repository=self._same_repository)
            if not visible:
                continue
            stable.append({
                key: value for key, value in {
                    "decision_id": decision_id,
                    "mission_id": mission_id,
                    "idea_id": idea_id,
                    "kind": payload.get("kind") or entry.get("kind"),
                    "title": entry.get("title"),
                    "question": entry.get("question"),
                    "rationale": entry.get("rationale"),
                    "options": list(entry.get("options") or []),
                    "default": entry.get("default"),
                    "action": payload.get("action"),
                    "target": target,
                    "created_at": entry.get("created_at"),
                    "recovery_hint": entry.get("recovery_hint"),
                }.items() if value is not None
            })
        return sorted(stable, key=lambda item: item["decision_id"])

    def _board_decision_targets(self, entries) -> list[tuple]:
        """``(entry, decision id, payload, target, mission id)`` per open card."""
        identities = [str(entry.get("decision_id") or "") for entry in entries]
        decisions = nodes_by_id(self.graph, identities)
        resolved = []
        for entry, decision_id in zip(entries, identities):
            payload = dict(decisions[decision_id].payload) if decision_id in decisions else {}
            target = payload.get("target")
            target_mission = target.get("mission_id") if isinstance(target, dict) else None
            resolved.append((entry, decision_id, payload, target,
                             str(entry.get("mission_id") or target_mission or "") or None))
        return resolved

    def repository_open_decisions(self, repo_root: str) -> list[dict]:
        """Open owner Decisions scoped to one canonical repository."""
        return self._operator_board_decisions(repo_root, set())

    def _operator_job_repository(self, job: Mapping[str, object]) -> str | None:
        association = job.get("association")
        node = self.graph.get(str(association.get("id"))) \
            if isinstance(association, dict) and association.get("id") else None
        if node is None:
            return None
        payload = dict(node.payload)
        repository = payload.get("repository")
        if isinstance(repository, dict) and repository.get("root"):
            return str(repository["root"])
        if payload.get("repository_root"):
            return str(payload["repository_root"])
        for _, related in self.graph.neighbors(
                node.id, edge_type="derived_from", direction="out"):
            related_repository = related.payload.get("repository")
            if isinstance(related_repository, dict) and related_repository.get("root"):
                return str(related_repository["root"])
            if related.payload.get("repository_root"):
                return str(related.payload["repository_root"])
        return None

    def _operator_board_jobs(
        self, repo_root: str, planning_jobs: Sequence[Mapping[str, object]],
    ) -> list[dict]:
        jobs = []
        for job in planning_jobs[:50]:
            root = self._operator_job_repository(job)
            if root is None or not self._same_repository(root, repo_root):
                continue
            jobs.append({
                key: copy.deepcopy(job.get(key)) for key in (
                    "job_id", "kind", "status", "attempt", "accepted_at",
                    "started_at", "finished_at", "meta", "association", "error",
                ) if job.get(key) is not None
            })
        return sorted(jobs, key=lambda item: str(item.get("job_id") or ""))

    def _operator_queue_depth(self, repository_roots: Sequence[str]) -> int:
        return len(self.idea_queue.actionable(repository_roots))

    @staticmethod
    def _bounded_json(path: Path) -> dict | None:
        try:
            if not path.is_file() or path.stat().st_size > _OPERATOR_BOARD_FILE_LIMIT:
                return None
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else None
        except (OSError, ValueError):
            return None

    def _operator_deploy_posture(self) -> dict:
        attestation = self._bounded_json(
            self.state_root / "continuous-deploy.json")
        if attestation is None:
            return {
                "deploy": {"status": "unavailable"},
                "canonical_gate": {"status": "unknown"},
            }
        deployed_value = attestation.get("deployed_commit")
        deployed = deployed_value if isinstance(deployed_value, str) \
            and re.fullmatch(r"[0-9a-f]{40}", deployed_value) else None
        failure = attestation.get("failed_candidate")
        failed = failure if isinstance(failure, dict) \
            and isinstance(failure.get("commit"), str) \
            and re.fullmatch(r"[0-9a-f]{40}", failure["commit"]) else None
        deploy = {
            "status": ("candidate_failed" if failed else
                       "attested" if deployed else "unavailable"),
            **({"deployed_commit": deployed} if deployed else {}),
            **({"proved_at": attestation.get("proved_at")}
               if isinstance(attestation.get("proved_at"), (int, float)) else {}),
            **({"failed_candidate": {
                key: failed[key] for key in ("commit", "detail", "failed_at")
                if key in failed
            }} if failed else {}),
        }
        gate_commit = failed.get("commit") if failed else deployed
        verdict = self._bounded_json(
            self.state_root / "verification-evidence" / "deploy"
            / f"{gate_commit}.verdict.json"
        ) if isinstance(gate_commit, str) else None
        receipt = self._bounded_json(
            self.state_root / "verification-evidence" / "deploy"
            / f"{gate_commit}.json") if isinstance(gate_commit, str) else None
        from .brain_gate import project_deploy_evidence
        passed, result, projected_verdict = project_deploy_evidence(
            receipt, verdict, gate_commit,
            evidence_root=self.state_root / "verification-evidence")
        gate = {
            "status": "failed" if failed else "passed" if passed else "unknown",
            **({"commit": gate_commit} if isinstance(gate_commit, str) else {}),
            **({"verdict": projected_verdict}
               if failed and projected_verdict is not None else {}),
            **({"result": {
                key: result[key] for key in
                ("passed", "exit_code", "duration_seconds") if key in result
            }} if passed else {}),
        }
        return {"deploy": deploy, "canonical_gate": gate}

    def _operator_board_rows(
        self, repository_roots: Sequence[str], states: tuple[str, ...],
        *, limit: int | None = None,
    ) -> list[dict]:
        if limit is None:
            from .storage.mission_rows import PostgresMissionRows
            reader = PostgresMissionRows(self.graph.database, self.graph.scope, self.graph.project)
            rows = [row for root in repository_roots
                    for row in reader.all_current(states=states, repository_root=root)]
        else:
            rows = [row for root in repository_roots
                    for row in canonical_mission_rows(
                        self.graph, states=states, repository_root=root, limit=limit)]
        rows.sort(
            key=lambda row: (
                str(row.get("updated_at") or ""),
                str(row.get("mission_id") or ""),
            ),
            reverse=True,
        )
        return rows[:limit] if limit is not None else rows

    def operator_board(
        self, *, repo_root: str,
        planning_jobs: Sequence[Mapping[str, object]] = (),
        mission_filter: Callable[[Mapping[str, object]], bool] = lambda _row: True,
    ) -> dict:
        """Bounded, repository-scoped facts for one Operator Brain wake."""
        # One read snapshot for the whole projection: consistent facts, one
        # pooled connection, and no wait in the queue of short writers on the
        # workspace commit-order lock. Merge composition does not hold that
        # lock: its gate runs with no transaction open, and push
        # expected_base, the post-gate re-read, the repository merge mutex
        # and the attempt lease/epoch fence protect the base (2026-09-25).
        from .storage.cooccurrence_recovery import annotate_board
        with self._read_snapshot():
            return annotate_board(self.graph, self._operator_board(
                repo_root=repo_root, planning_jobs=planning_jobs, mission_filter=mission_filter))

    def _read_snapshot(self):
        return self.graph.database.read_snapshot(self.graph.scope)

    def _operator_board(
        self, *, repo_root: str, planning_jobs: Sequence[Mapping[str, object]],
        mission_filter: Callable[[Mapping[str, object]], bool] = lambda _row: True,
    ) -> dict:
        canonical_root = str(Path(repo_root).resolve())
        repository_roots = self._operator_repository_roots(canonical_root)
        active_rows = list(filter(mission_filter, self._operator_board_rows(
            repository_roots, OPERATOR_BOARD_STATES)))
        missions = []
        for row in self.idea_queue.unsettled_rows(active_rows):
            view = self._mission_summary_row(row)
            if isinstance(view.get("admission"), dict):
                view["admission"] = {
                    key: value for key, value in view["admission"].items()
                    if key != "wait_age_seconds"
                }
            view.update({
                "version": self._operator_mission_version(row),
                "attention_worthy": True,
            })
            mission = self.graph.require(row["mission_id"])
            view.update(spec_gate.board_projection(
                dict(mission.payload), row, self.graph))
            missions.append(view)
        history = []
        history_rows = self._operator_board_rows(
            repository_roots, _OPERATOR_BOARD_HISTORY_STATES,
            limit=_OPERATOR_BOARD_HISTORY_LIMIT)
        for row in history_rows:
            view = self._mission_summary_row(row)
            if isinstance(view.get("admission"), dict):
                view["admission"] = {
                    key: value for key, value in view["admission"].items()
                    if key != "wait_age_seconds"
                }
            history.append(view)
        mission_ids = {row["mission_id"] for row in active_rows}
        posture = self._operator_deploy_posture()
        return {
            "repository_root": canonical_root,
            "repository_identity": self._canonical_repository_identity(
                canonical_root),
            "repository_roots": list(repository_roots),
            "missions": missions,
            "open_decisions": self._operator_board_decisions(
                canonical_root, mission_ids),
            "planning_jobs": self._operator_board_jobs(
                canonical_root, planning_jobs),
            "queued_idea_depth": self._operator_queue_depth(repository_roots),
            **posture,
            "recent_history": history,
        }

    def _superseded_by(self, mission_id: str) -> str | None:
        """Return the normalized reference from the committed close-out."""
        return self._mission_settlement.superseded_by(mission_id)

    def _stuck_close_out(self, mission_id: str) -> tuple[str, str | None] | None:
        """Return the durable reason/reference for a stuck-mission close-out."""
        found = []
        for _, node in self.graph.neighbors(
            mission_id, edge_type="produced", direction="out",
        ):
            if (node.type != "Event"
                    or node.payload.get("kind") != "workflow.transition"
                    or node.payload.get("prior_state") not in (
                        "FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED")
                    or node.payload.get("state") not in (
                        "MERGED", "CANCELLED")):
                continue
            detail = node.payload.get("detail") or {}
            if not isinstance(detail, dict) or not detail.get("reason"):
                continue
            found.append((
                str(node.payload.get("at") or ""),
                str(detail["reason"]),
                (str(detail["superseded_by"])
                 if detail.get("superseded_by") else None),
            ))
        if not found:
            return None
        _, reason, reference = max(found)
        return reason, reference

    def _closed_without_merge_runs(self, rows: list[dict]) -> set[str]:
        return self._summary_pages._closed_without_merge_runs(rows)

    def _mission_summary_rows(self, rows: list[dict]) -> list[dict]:
        return self._summary_pages._mission_summary_rows(rows)

    def _mission_summary_row(
        self, row: dict, *, closed_without_merge: bool = False,
        include_closed_without_merge: bool = False,
        include_recovery_hint: bool = True,
    ) -> dict:
        return self._summary_pages._mission_summary_row(
            row, closed_without_merge=closed_without_merge,
            include_closed_without_merge=include_closed_without_merge,
            include_recovery_hint=include_recovery_hint)

    def _mission_execution_row(self, row: dict) -> dict:
        return self._summary_pages._mission_execution_row(row)

    def _resolve_page_limit(self, limit: object) -> int:
        return self._summary_pages._resolve_page_limit(limit)

    def _encode_mission_cursor(self, updated_at: str, mission_id: str) -> str:
        return self._summary_pages._encode_mission_cursor(updated_at, mission_id)

    def _decode_mission_cursor(self, cursor: str) -> tuple[str, str]:
        return self._summary_pages._decode_mission_cursor(cursor)

    def _mission_page(
        self, *, limit: object, cursor: object, row_builder,
        projection: str, repository_root: str | None = None,
        rows_builder=None,
    ) -> dict:
        return self._summary_pages._mission_page(
            limit=limit, cursor=cursor, row_builder=row_builder,
            projection=projection, repository_root=repository_root,
            rows_builder=rows_builder)

    def mission_summary_page(self, *, limit: object = None,
                             cursor: object = None,
                             repository_root: str | None = None,
                             include_closed_without_merge: bool = False) -> dict:
        return self._summary_pages.mission_summary_page(
            limit=limit, cursor=cursor, repository_root=repository_root,
            include_closed_without_merge=include_closed_without_merge)

    def mission_execution_page(self, *, limit: object = None,
                               cursor: object = None,
                               repository_root: str | None = None) -> dict:
        return self._summary_pages.mission_execution_page(
            limit=limit, cursor=cursor, repository_root=repository_root)

    def _host_context(self, host: str, engine: str) -> dict:
        reason = None if host == "local" else (
            self._remote_parking.get((host, engine)) or self._remote_pool_is_parked(
                host, engine, self._remote_registry_identity))
        return {"host": host, "engine": engine,
                "pool": f"{host}/{engine}", "parked": bool(reason),
                "failure": reason or None}

    def history(self, query: str = "", *, limit: int = 50) -> dict:
        """Read-only cockpit projection over every settled mission.

        Filtering deliberately happens before the display limit so an older
        match cannot be hidden by a busy recent history.
        """
        limit = max(1, min(int(limit), 200))
        normalized = " ".join(str(query).split()).casefold()
        rows = canonical_mission_rows(
            self.graph,
            states=("DRAFT_READY", "MERGED", "FAILED", "CANCELLED"))
        matches = []
        for row in rows:
            mission = self.graph.get(row["mission_id"])
            if mission is None:
                continue
            payload = dict(mission.payload)
            repository = payload.get("repository") or {}
            root = str(repository.get("root") or "") if isinstance(repository, dict) else ""
            slug = str(repository.get("slug") or "") if isinstance(repository, dict) else ""
            if not slug and root:
                slug = Path(root).name
            settlement = self._mission_settlement.settlement(
                row["mission_id"], row["state"], row["run_id"])
            displayed_state = settlement.displayed_state
            view = {
                "mission_id": row["mission_id"], "state": row["state"],
                "mission_ref": node_ref(row["mission_id"], "Mission", payload.get("goal")),
                "displayed_state": displayed_state, "merged": settlement.merged,
                "superseded_by": settlement.superseded_by,
                "goal": payload.get("goal"), "outcome": payload.get("outcome"),
                "repository_root": root, "repository_slug": slug,
                "blocked_reason": row["blocked_reason"],
                "created_at": mission.created_at, "updated_at": row["updated_at"],
            }
            searchable = " ".join(str(value or "") for value in (
                view["goal"], view["outcome"], view["mission_id"], displayed_state,
                root, slug, view["blocked_reason"],
            )).casefold()
            if not normalized or normalized in " ".join(searchable.split()):
                matches.append(view)
        return {
            "query": " ".join(str(query).split()), "match_count": len(matches),
            "limit": limit, "capped": len(matches) > limit,
            "results": matches[:limit],
        }

    def open_conversations(self) -> list[dict]:
        return self.queries.open_conversations()

    def open_decisions(self) -> list[dict]:
        from .storage import read_batch
        # Each card's answers, targets, Mission row, queue entry and usage
        # come from set-based reads in one snapshot, not ~100 per card.
        return read_batch.open_decisions(self.graph, self._open_decisions)

    def _open_decisions(self, candidates) -> list[dict]:
        from .payment_routes import card_payment_view

        out = []
        now = time.time()
        for node in candidates:
            if node.payload.get("kind") == "ceiling_amendment":
                # Retired size approvals remain graph-readable history, not
                # live owner work or a card contract for current consumers.
                continue
            options = node.payload.get("options")
            if not (isinstance(options, list)
                    and any(isinstance(option, str) and option.strip()
                            for option in options)):
                # Decision nodes also record immutable product and system
                # decisions (for example an epoch-genesis receipt). They are
                # durable history, not unanswered owner work. Only a node with
                # at least one legal answer belongs in Needs you.
                continue
            answered = self.graph.neighbors(node.id, edge_type="answers", direction="in")
            if answered:
                continue
            targets = self.graph.neighbors(node.id, edge_type="decides", direction="out")
            mission_node = next(
                (target for _, target in targets if target.type == "Mission"),
                None,
            )
            mission_id = mission_node.id if mission_node else None
            recovery_row = (
                self._maybe_mission_row(mission_id) if mission_id else None)
            merge_blocked = (
                node.payload.get("kind") == "auto_merge_blocked"
                or str(node.payload.get("title") or "").startswith(
                    "Auto-merge blocked"))
            if merge_blocked and mission_id:
                row = self._maybe_mission_row(mission_id)
                merged = bool(row and row["run_id"]
                              and self._receipt_for(row["run_id"], "merge"))
                if not merged and row and row["run_id"]:
                    try:
                        run = self.graph.require(row["run_id"])
                        prs = [item for _, item in self.graph.neighbors(
                            run.id, edge_type="delivered_as", direction="out")
                            if item.type == "PullRequest"]
                        if prs:
                            pr = prs[-1]
                            allocation = WorktreeAllocation.from_dict(
                                dict(run.payload["allocation"]))
                            # The mission's worktree is routinely cleaned up
                            # after delivery; observing from the repository
                            # root keeps the gh read working instead of
                            # silently reading as "not merged" forever.
                            observe_from = Path(allocation.worktree_path)
                            if not observe_from.exists():
                                observe_from = Path(allocation.repository_root)
                            remote = self.remote_factory(observe_from)
                            observed = remote.observe_pull_request(PullRequestRecord(
                                number=int(pr.payload["number"]),
                                url=str(pr.payload["url"]),
                                repository=str(pr.payload["repository"]),
                                base_branch="main",
                                head_branch=str(pr.payload["head_branch"]),
                                head_commit=str(pr.payload["head_commit"]),
                                is_draft=bool(pr.payload.get("is_draft", True)),
                            ))
                            observed_state = str(
                                observed.get("state") or "").upper()
                            merged = observed_state == "MERGED"
                            # Closed PRs are terminal; withdraw the card rather
                            # than re-raising or leaving it in the inbox.
                            if (observed_state == "CLOSED"
                                    and not policy_mod.get_bool(
                                        "cards.reraise_blocked")):
                                self._withdraw_open_decisions(
                                    mission_id,
                                    reason="resolved: PR observed CLOSED on GitHub")
                                continue
                    except Exception:
                        # An unavailable/unknown observation is not evidence.
                        merged = False
                if merged:
                    # The PR this decision complained about has since merged —
                    # withdraw instead of haunting the attention queue.
                    self._withdraw_open_decisions(
                        mission_id, reason="resolved: PR observed MERGED on GitHub",
                        keep_kinds=frozenset({"merged_head_mismatch"}))
                    continue
            if mission_id and "approve" in options:
                # mission-approval decisions expire with the mission; other
                # decision classes (drift, merge-blocked, delivery) stay open
                # until answered regardless of mission state
                row = self._maybe_mission_row(mission_id)
                if row is not None and row["state"] in (
                    "MERGED", "CANCELLED", "DRAFT_READY", "FAILED",
                ):
                    continue
            entry = {
                "decision_id": node.id,
                "decision_ref": node_ref(node.id, "Decision", node.payload.get("title")),
                "mission_id": mission_id,
                "title": node.payload.get("title"),
                "question": node.payload.get("question"),
                "rationale": node.payload.get("rationale"),
                "why_now": node.payload.get("why_now"),
                "options": options,
                "default": node.payload.get("default"),
                "consequence_if_ignored": node.payload.get("consequence_if_ignored"),
                "created_at": node.created_at,
                "age_seconds": self._age_seconds(node.created_at, now),
                "age_label": self._age_label(self._age_seconds(node.created_at, now)),
                "evidence_pack": node.payload.get("evidence_pack"), "drift": node.payload.get("drift"),
                "risk_tier": (node.payload.get("evidence_pack") or {}).get("risk_tier"), "review_evidence": node.payload.get("review_evidence"),
                # Every card must be answerable cold: what the mission is
                # for, and what each verb actually does.
                "mission_goal": (node.payload.get("mission_goal")
                                 or self._mission_goal_line(mission_id, mission_node)),
                "option_effects": {
                    **decision_option_effects(options),
                    **(
                        node.payload.get("option_effects")
                        if isinstance(node.payload.get("option_effects"), dict)
                        else {}
                    ),
                },
                "option_labels": {
                    str(key): str(value)
                    for key, value in (
                        node.payload.get("option_labels") or {}
                    ).items()
                },
                "recovery_hint": (
                    self.recovery_hint(mission_id) if recovery_row else
                    {"recommended_action": None,
                     "reason": "No recoverable mission state backs this decision."}),
            }
            if (node.payload.get("kind") == "fix_exhausted_disposition"
                    and mission_id):
                entry["kind"] = "fix_exhausted_disposition"
            if (node.payload.get("kind") == "github_quota_recovery"
                    and mission_id):
                entry["kind"] = "github_quota_recovery"
            if (node.payload.get("kind") == "pipeline_recovery"
                    and mission_id):
                entry["kind"] = "pipeline_recovery"
            if (node.payload.get("kind") == "delivery_recovery"
                    and mission_id):
                entry["kind"] = "delivery_recovery"
            if (node.payload.get("kind") == "merged_head_mismatch"
                    and mission_id):
                entry["kind"] = "merged_head_mismatch"
            if (node.payload.get("kind") == "recovery_unpark"
                    and mission_id):
                entry["kind"] = "recovery_unpark"
            if (node.payload.get("kind") == "engine_reroute"
                    and mission_id):
                entry["kind"] = "engine_reroute"
                entry["limit_recovery"] = node.payload.get("limit_recovery")
            if mission_id:
                entry["mission_ref"] = node_ref(
                    mission_id, "Mission",
                    mission_node.payload.get("goal"))
                row = self._maybe_mission_row(mission_id)
                if row:
                    entry["admission"] = self._admission_projection(
                        mission_id, dict(mission_node.payload), row,
                        provisional=True)
                try:
                    # The decides target is this exact immutable Mission node.
                    entry["cost_so_far"] = mission_usage(self.graph, mission_node)
                except Exception:
                    entry["cost_so_far"] = None
                entry["payment_routes"] = card_payment_view(
                    dict(mission_node.payload), entry["cost_so_far"])
            else:
                entry["mission_ref"] = None
            if merge_blocked:
                # PR link, conflicts, and the gate diagnostic — reconstructed
                # when the card predates these fields being stamped.
                entry.update(self._merge_blocked_projection(node, mission_id))
            if node.payload.get("kind") == "envelope_amendment":
                entry.update({
                    "kind": "envelope_amendment",
                    "dimension": node.payload.get("dimension"),
                    "denied_destination": node.payload.get("denied_destination"),
                    "rationale": node.payload.get("rationale"),
                    "original_envelope": copy.deepcopy(
                        node.payload.get("original_envelope")),
                    "proposed_envelope": copy.deepcopy(
                        node.payload.get("proposed_envelope")),
                    "original_digest": node.payload.get("original_digest"),
                    "proposed_digest": node.payload.get("effective_digest"),
                    "effective_digest": node.payload.get("effective_digest"),
                    "base_commit": node.payload.get("base_commit"),
                    "mission_id": mission_id,
                    "run_id": node.payload.get("run_id"),
                    "candidate_head": node.payload.get("head_commit"),
                    "head_commit": node.payload.get("head_commit"),
                })
            out.append(entry)
        return out

    def _merge_blocked_projection(self, node: Node, mission_id: str | None) -> dict:
        """Detail for an auto-merge-blocked card. Decisions raised before the
        fields were stamped are reconstructed from the title and the PR's
        receipts, so a stranded card gains detail without being recreated."""
        payload = node.payload or {}
        detail = {
            "kind": "auto_merge_blocked",
            "pr_url": payload.get("pr_url"),
            "pr_number": payload.get("pr_number"),
            "repository": payload.get("repository"),
            "blocker": payload.get("blocker"),
            "conflicts": list(payload.get("conflicts") or []),
            "gate_command": payload.get("gate_command"),
            "diagnostic": payload.get("diagnostic"),
        }
        if not detail["pr_url"]:
            title = str(payload.get("title") or "")
            prefix = "Auto-merge blocked: "
            if title.startswith(prefix):
                detail["pr_url"] = title[len(prefix):].strip() or None
        if detail["conflicts"] and detail["pr_number"] and detail["gate_command"]:
            return detail
        row = self._maybe_mission_row(mission_id) if mission_id else None
        if not (row and row["run_id"]):
            return detail
        try:
            run = self.graph.require(row["run_id"])
            prs = [item for _, item in self.graph.neighbors(
                run.id, edge_type="delivered_as", direction="out")
                if item.type == "PullRequest"]
        except Exception:
            return detail
        if not prs:
            return detail
        pr = prs[-1]
        detail["pr_url"] = detail["pr_url"] or str(pr.payload.get("url") or "") or None
        detail["repository"] = detail["repository"] or (
            str(pr.payload.get("repository") or "") or None)
        if detail["pr_number"] is None:
            try:
                detail["pr_number"] = int(pr.payload["number"])
            except Exception:
                pass
        recovered = self._merge_receipt_detail(pr)
        detail["conflicts"] = detail["conflicts"] or recovered["conflicts"]
        detail["blocker"] = detail["blocker"] or recovered["blocker"]
        if detail["gate_command"] is None:
            detail["gate_command"] = recovered["gate_command"]
        detail["diagnostic"] = detail["diagnostic"] or recovered["diagnostic"]
        return detail

    def known_repositories(self) -> list[dict]:
        return self.queries.known_repositories()

    def lineage(self, node_id: str) -> list[dict]:
        return self.queries.lineage(node_id)

    def scoreboard(self) -> dict:
        """Graph-derived engine cutover report. Read-only projection."""
        from .storage.scoreboard_report import read
        return read(self.graph)

    def evidence_pack(self, mission_id: str) -> dict:
        """Self-contained, tamper-evident export of one mission's record."""
        from .evidence import evidence_pack
        row = self._maybe_mission_row(mission_id)
        if row is None and self.graph.get(mission_id) is None:
            raise ServiceError("mission.not_found", mission_id)
        return evidence_pack(
            self.graph, mission_id,
            mission_state=row["state"] if row else None,
            mission_snapshot=(
                (row["state"], row["run_id"]) if row else None
            ),
            settlement_projection=self._mission_settlement,
        )

    def replay(self, mission_id: str) -> dict:
        """Deterministic read-only reconstruction of one mission's record."""
        from .replay import replay_mission
        row = self._maybe_mission_row(mission_id)
        node = self.graph.get(mission_id)
        if row is None and (node is None or node.type != "Mission"):
            raise ServiceError("mission.not_found", mission_id)
        return replay_mission(self.graph, mission_id,
                              mission_state=row["state"] if row else None,
                              mission_snapshot=(
                                  (row["state"], row["run_id"])
                                  if row else None),
                              settlement_projection=self._mission_settlement)

    # -- memory ------------------------------------------------------------
    def memories(
        self, *, repo_root: str | None = None, limit: int = 100,
    ) -> list[dict]:
        return self.queries.memories(repo_root=repo_root, limit=limit)

    def raw_memories(
        self, *, repo_root: str | None = None, limit: int = 100,
    ) -> list[dict]:
        current = {entry["memory_id"] for entry in self.memories(
            repo_root=repo_root, limit=limit)}
        from .mission_queries import _paged
        found: list[dict] = []
        for node in _paged(self.graph, "Memory"):
            if node.id in current:
                found.append(_raw_node(node))
                if len(found) == len(current):
                    break
        return found

    def record_memory(
        self, *, statement: str, repo_root: str, kind: str = "constraint",
        detail: str = "", tags: list[str] | None = None,
        slug: str | None = None, source_node_id: str | None = None,
        source_node_type: str | None = None, mission_id: str | None = None,
        supersedes: str | None = None, actor: str = "brian",
    ) -> dict:
        """Record one durable fact by hand.

        `supersedes` is the only correction path: it appends a new Memory and
        links it to the stale one, which stays in the graph unchanged.
        """
        if not isinstance(statement, str) or not statement.strip():
            raise ServiceError("memory.statement_required")
        if not isinstance(repo_root, str) or not repo_root.strip():
            raise ServiceError("memory.repo_root_required")
        if kind not in MEMORY_KINDS:
            raise ServiceError("memory.kind_invalid",
                               {"kind": kind, "options": sorted(MEMORY_KINDS)})
        if tags is not None and not isinstance(tags, (list, tuple)):
            raise ServiceError("memory.tags_invalid")
        normalized: list[str] = []
        for tag in tags or []:
            if not isinstance(tag, str):
                raise ServiceError("memory.tags_invalid")
            value = tag.strip()
            if value and value not in normalized:
                normalized.append(value)
        stale = None
        if supersedes:
            stale = self.graph.require(supersedes)
            if stale.type != "Memory":
                raise ServiceError("memory.supersedes_wrong_type", stale.type)
        source_node = None
        if source_node_id:
            source_node = self.graph.require(source_node_id)
        memory = self.graph.put_node(
            "Memory",
            {
                "scope": {"repo_root": repo_root.strip(), "slug": slug},
                "kind": kind,
                "statement": statement.strip(),
                "detail": str(detail or ""),
                "tags": normalized,
                "source": {
                    "node_id": source_node.id if source_node else "",
                    "node_type": (source_node.type if source_node
                                  else str(source_node_type or "manual")),
                    "mission_id": mission_id,
                },
            },
            {"creator": actor},
        )
        if source_node is not None:
            self.graph.put_edge(memory.id, source_node.id, "derived_from")
        if stale is not None:
            self.graph.put_edge(memory.id, stale.id, "supersedes")
        return _raw_node(memory)

    def _memory_for_source(
        self, source_node_id: str, *, kind: str | None = None,
    ) -> Node | None:
        """Return the Memory already recorded for this source (and kind).

        Idempotency is (source_node_id, kind): a mission can hold both a
        failure memory (earlier attempt) and a merge memory (eventual
        ship) without either write becoming a silent no-op of the other.
        Callers that omit `kind` still match any memory on the source —
        the pre-merge-kind behaviour.
        """
        return self.graph.memory_for_source(source_node_id, kind=kind)

    def _record_source_memory(
        self, *, source: Node, kind: str, statement: str, detail: str,
        tags: list[str], repo_root: str, slug: str | None,
        mission_id: str | None,
    ) -> Node | None:
        """Append at most one Memory per (source node, kind), ever.

        The (source node id, kind) pair IS the idempotency key, and the
        check and the append are one atomic unit under the graph lock:
        poll() re-enters terminal states, retries leave and re-enter
        them, and the two answer paths overlap — every repeat must be a
        silent no-op. Kind is part of the key so a mission that failed
        once and later merged keeps both facts.
        """
        with self.graph.transaction() as transaction:
            existing = transaction.memory_for_source(source.id, kind=kind)
            if existing is not None:
                linked = transaction.has_asserted_edge(existing.id, source.id, "derived_from")
                if not linked:
                    transaction.put_edge(
                        existing.id, source.id, "derived_from")
                return existing
            memory = transaction.put_node(
                "Memory",
                {
                    "scope": {"repo_root": repo_root, "slug": slug},
                    "kind": kind,
                    "statement": statement,
                    "detail": detail,
                    "tags": [tag for tag in tags if tag],
                    "source": {"node_id": source.id, "node_type": source.type,
                               "mission_id": mission_id},
                },
                {"creator": "agentos"},
            )
            transaction.put_edge(memory.id, source.id, "derived_from")
            return memory

    def _record_failure_memory(
        self, mission_id: str, state: str, blocked: str | None,
    ) -> Node | None:
        """What blocked this mission, as one sentence the Oracle can read."""
        mission = self.graph.get(mission_id)
        if mission is None:
            return None
        payload = dict(mission.payload)
        repository = payload.get("repository") or {}
        goal = str(payload.get("goal") or "").strip() or mission_id
        reason = str(blocked or "no reason recorded").strip()
        return self._record_source_memory(
            source=mission, kind="failure",
            statement=f'Mission "{goal[:100]}" ended in {state}: {reason[:280]}',
            detail=f"Mission {mission_id} entered {state} with blocked reason: "
                   f"{reason}",
            tags=["failure", state.lower(), str(payload.get("engine") or "")],
            repo_root=str(repository.get("root") or ""),
            slug=repository.get("slug"), mission_id=mission_id,
        )

    def _record_merge_memory(
        self, mission_id: str, detail: dict | None = None,
    ) -> Node | None:
        """What shipped, as one sentence the Oracle can read at planning.

        Repository-scoped, keyed on the Mission node under kind=merge so a
        prior failure memory on the same mission does not suppress it.
        Best-effort: the outbox (and every call site) swallows write
        failures so a memory that cannot land never strands the close-out.
        """
        mission = self.graph.get(mission_id)
        if mission is None:
            return None
        payload = dict(mission.payload)
        repository = payload.get("repository") or {}
        goal = str(payload.get("goal") or "").strip() or mission_id
        detail = dict(detail or {})
        sha = str(detail.get("sha") or "").strip()
        url = str(detail.get("url") or "").strip()
        pr_number = detail.get("pr_number") or detail.get("number")
        origin_idea_id = ""
        try:
            idea = resolve_origin_idea(self.graph, mission)
            if idea is not None:
                origin_idea_id = idea.id
        except Exception:
            origin_idea_id = ""
        run_id = None
        try:
            row = self._mission_row(mission_id)
            run_id = row.get("run_id") if row else None
        except Exception:
            run_id = None
        if run_id:
            receipt = self._receipt_for(run_id, "merge")
            if receipt is not None:
                sha = sha or str(receipt.payload.get("sha") or "").strip()
                url = url or str(receipt.payload.get("url") or "").strip()
            pr_nodes = [
                node for _, node in self.graph.neighbors(
                    run_id, edge_type="delivered_as", direction="out")
                if node.type == "PullRequest"
            ]
            if pr_nodes and pr_number is None:
                pr_number = pr_nodes[-1].payload.get("number")
        pr_label = ""
        if pr_number is not None and str(pr_number).strip():
            pr_label = f"PR #{pr_number}"
        elif url:
            pr_label = url[:120]
        commit_label = f"commit {sha[:12]}" if sha else ""
        origin_label = (
            f"origin idea {origin_idea_id}" if origin_idea_id else "")
        # writable_paths is the mission's declared scope, not a diff — a
        # compact, deterministic stand-in for "what surfaces this touched"
        # that costs nothing to compute at close-out.
        surface_paths = [
            str(path) for path in (payload.get("writable_paths") or [])
            if str(path).strip()]
        surfaces_summary = ", ".join(surface_paths[:5])
        if len(surface_paths) > 5:
            surfaces_summary += f" (+{len(surface_paths) - 5} more)"
        surfaces_label = f"surfaces {surfaces_summary}" if surfaces_summary else ""
        extras = "; ".join(
            part for part in (pr_label, commit_label, origin_label,
                              surfaces_label) if part)
        statement = f'Mission "{goal[:100]}" merged'
        if extras:
            statement = f"{statement}: {extras}"
        statement = statement[:400]
        detail_bits = [
            f"Mission {mission_id} reached MERGED",
            f"goal={goal[:200]}",
        ]
        if pr_number is not None and str(pr_number).strip():
            detail_bits.append(f"pr_number={pr_number}")
        if url:
            detail_bits.append(f"url={url[:200]}")
        if sha:
            detail_bits.append(f"sha={sha[:40]}")
        if origin_idea_id:
            detail_bits.append(f"origin_idea_id={origin_idea_id}")
        if surface_paths:
            detail_bits.append(f"surfaces={','.join(surface_paths)[:300]}")
        memory = self._record_source_memory(
            source=mission, kind="merge",
            statement=statement,
            detail="; ".join(detail_bits)[:800],
            tags=["merge", "merged", str(payload.get("engine") or "")],
            repo_root=str(repository.get("root") or ""),
            slug=repository.get("slug"), mission_id=mission_id,
        )
        # Work-bound missions claim a real queued Idea. Merge close-out is
        # therefore also the canonical lifecycle close-out; synthetic
        # owner-spec missions have no binding and preserve their old path.
        if isinstance(payload.get("work_binding"), dict):
            evidence = f"merge memory {memory.id}" if memory else "merge evidence"
            self._retire_origin_idea(
                mission_id, evidence, terminal_state="MERGED")
        return memory

    def _retire_origin_idea(
        self, mission_id: str, blocked: str | None, *,
        terminal_state: str = "ALREADY_SATISFIED",
    ) -> dict:
        """Retire the origin Idea a successful terminal outcome closes out.

        Best-effort exactly like `_record_failure_memory`: an idea already
        retired, an idea mid-planning (`retire_idea` refuses by design), an
        unresolvable origin, or any other exception must never strand or
        fail the transition it closes out — this logs an Event and returns
        rather than raising.
        """
        mission = self.graph.get(mission_id)
        if mission is None:
            return {"retired": False, "reason": "mission_not_found"}
        try:
            idea = resolve_origin_idea(self.graph, mission)
            if idea is None:
                self._event(mission_id, "workflow.retire_origin_idea_skipped",
                            {"reason": "unresolvable_origin"})
                return {"retired": False, "reason": "unresolvable_origin"}
            requeued = idea_settlement.requeue_open_requirements(self, mission, idea)
            if requeued is not None:
                return requeued
            reason = (
                f"mission {mission_id} reached {terminal_state}: "
                f"{(blocked or 'no reason recorded').strip()}"
            )[:500]
            retired = self.retire_idea(idea.id, reason, actor="agentos")
            self._event(mission_id, "workflow.origin_idea_retired", {
                "idea_id": idea.id, "retired_id": retired["id"],
                "terminal_state": terminal_state,
            })
            self._close_project(idea.id)
            return {
                "retired": True, "idea_id": idea.id,
                "retired_id": retired["id"],
            }
        except ServiceError as exc:
            self._event(mission_id, "workflow.retire_origin_idea_skipped",
                        {"reason": exc.code})
            return {"retired": False, "reason": exc.code}
        except Exception as exc:
            self._event(mission_id, "workflow.retire_origin_idea_skipped",
                        {"reason": type(exc).__name__})
            return {"retired": False, "reason": type(exc).__name__}

    def _idea_recovery_exhausted(self, mission_id: str) -> bool:
        return idea_settlement.recovery_exhausted(self, mission_id)

    def _idea_failure_settled(self, row) -> bool:
        return self.idea_queue.failure_settled(row)

    def _settle_terminal_idea(self, mission_id: str, *, row: dict | None = None) -> dict | None:
        return idea_settlement.settle_terminal_idea(self, mission_id, row=row)

    def _reconcile_idea_settlements(self) -> list[dict]:
        return idea_settlement.reconcile_idea_settlements(self)

    def _record_decision_memory(
        self, decision: Node, choice: str, approver: str,
    ) -> Node | None:
        """What was decided, so the same question is not re-opened blind."""
        targets = self.graph.neighbors(
            decision.id, edge_type="decides", direction="out")
        mission_id = targets[0][1].id if targets else None
        repository: dict = {}
        if mission_id:
            mission = self.graph.get(mission_id)
            if mission is not None:
                repository = dict(mission.payload.get("repository") or {})
        title = str(decision.payload.get("title") or "").strip() or decision.id
        return self._record_source_memory(
            source=decision, kind="decision",
            statement=f'Decision "{title[:140]}" was answered "{choice}".',
            detail=f"Answered by {approver}; options offered were "
                   f"{list(decision.payload.get('options') or [])}.",
            tags=["decision", choice],
            repo_root=str(repository.get("root") or ""),
            slug=repository.get("slug"), mission_id=mission_id,
        )

    # -- helpers -----------------------------------------------------------
    def _gate_review_scorer(self):
        """The scorer the binding gate receives under the verdict-mode
        policy. model_authored is the recorded owner override
        (2026-08-24): a Claude-only reviewer cannot use the scorer path
        because Anthropic's API exposes no logprobs, and None selects the
        model-authored gate inside gate_verdict."""
        if policy_mod.get_enum("review.verdict_mode") == "model_authored":
            return None
        return self.review_scorer

    def _preferred_review_engine(self) -> str | None:
        """Owner-set default reviewer, or None for configured ordering."""
        value = policy_mod.get_enum("review.preferred_engine")
        return None if value == "auto" else value

    def _review_transports(
        self, run_engine: str, *, preferred: str | None = None,
        allow_same_vendor: bool = True,
    ) -> list[OracleTransport]:
        """Configured-order transports whose engine differs from the run,
        plus (when review.cross_vendor_required allows it) the run's own
        engine as recorded LAST resort: during a provider outage a
        fresh-context same-vendor review (with the fallback trail in
        provenance) beats a failed mission (B4 died all_reviewers_failed
        when claude was down and grok's narration verdicts were rejected).

        Grok, OpenCode, Kimi, and Muse cannot honestly hold the
        independent-review seat (mission.REVIEW_INELIGIBLE_ENGINES is the
        one shared authority for that exclusion — see its module docstring
        for the per-engine reasons). They remain full executors.

        An explicitly requested reviewer goes FIRST and changes nothing
        else: the remaining independent reviewers stay behind it as
        fallbacks; high assurance passes false and has no last resort."""
        capabilities = (
            self.engine_capabilities() if hasattr(self, "graph") else {
                engine: {"eligibility": {
                    "selectable": True, "automatic_routing": True}}
                for engine in self.transports
            })

        def ready(transport) -> bool:
            configured_name = next((
                name for name, value in self.transports.items()
                if value is transport), transport.engine_id)
            row = capabilities.get(configured_name)
            if not row:
                return False
            return bool(row["eligibility"]["automatic_routing"])

        independent = [
            transport for transport in self.transports.values()
            if ready(transport)
            and transport.engine_id != run_engine
            and transport.engine_id not in REVIEW_INELIGIBLE_ENGINES
        ]
        same_vendor = [
            transport for transport in self.transports.values()
            if ready(transport)
            and transport.engine_id == run_engine
            and transport.engine_id not in REVIEW_INELIGIBLE_ENGINES
        ]
        chosen = next((transport for transport in independent
                       if transport.engine_id == preferred), None)
        if chosen is not None:
            independent = [chosen] + [transport for transport in independent
                                      if transport is not chosen]
        # review.cross_vendor_required strengthens ordering only (independent
        # transports are already tried first, above); it must never drop the
        # same-vendor tail, or a provider outage with every independent down
        # converts a recorded last-resort review into all_reviewers_failed.
        return independent + (same_vendor if allow_same_vendor else [])

    def _worktree_manager(self, repository_root: str) -> WorktreeManager:
        name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(repository_root).name)
        return WorktreeManager(
            repository_root=repository_root,
            allocation_root=self.state_root / "worktrees" / name,
        )

    def _executor_prompt(self, payload: dict, branch: str) -> str:
        return self._executor_prompt_with_ref(payload, branch)[0]

    def _executor_prompt_with_ref(
        self, payload: dict, branch: str,
    ) -> tuple[str, dict]:
        """Use the shared, required-only executor context assembler."""
        from .execution_context import build
        engines = getattr(self, "engines", None) or {}
        note = getattr(engines.get(payload.get("engine")), "prompt_note", "")
        return build(payload, branch, role=mission_execution_role(payload),
                     note=note, template=EXECUTOR_PROMPT_TEMPLATE)

    def _pr_body(
        self, mission_id: str, payload: dict, run: Node, *,
        head: str = "", fast_path: bool = False,
    ) -> str:
        proof_lines = (
            [
                "**Workflow:** owner-selected fast path",
                "- Verification, review, and re-review were intentionally skipped.",
            ]
            if fast_path else [
                "**Verification run by the harness:**",
                *[
                    f"- `{' '.join(argv)}`"
                    for argv in payload.get("verification_commands") or []
                ],
            ]
        )
        lines = [
            f"**Goal:** {payload.get('goal', '')}", "",
            f"**Outcome:** {payload.get('outcome', '')}", "",
            f"**Mission:** `{mission_id}` · digest `{mission_digest(payload)[:19]}…`",
            f"**Engine:** {payload.get('engine')}",
            f"**Engines:** {render_engine_mix(mission_engine_mix(payload))}", "",
            "**Success criteria:**",
            *[f"- {item}" for item in payload.get("success_criteria") or []],
            "",
            *proof_lines,
            "",
            "Delivered as a draft by Agent OS; merge remains an exact-head human decision.",
        ]
        return "\n".join(lines) + merge_attestation.pr_section(
            self.graph, mission_id, payload, run, head, fast_path=fast_path)

    def _receipt_for(self, run_id: str, effect: str) -> Node | None:
        return self.graph.latest_run_receipt(run_id, effect=effect)

    def _mission_for_run(self, run_id: str) -> str | None:
        for _, node in self.graph.neighbors(run_id, edge_type="executed_as", direction="in"):
            if node.type == "Mission":
                return node.id
        return None

    def _record_inspection_failure(
        self, run_id: str, exc: GitInspectionError, *, stage: str,
        once: bool = False,
    ) -> None:
        """Append linked, blocking evidence for a Git observation that failed.

        This is the record that keeps a failed inspection from being mistaken
        for an observation: it names the stable code, the operation and stage
        that failed, bounded detail, and what the operator should do about it.

        `once` collapses repeats for observations that sit in the poll loop, so
        a persistently failing checkpoint leaves one durable record per
        (stage, code) instead of one per poll.
        """
        if once and self._has_inspection_failure(run_id, stage, exc.code):
            return
        self._event(run_id, "git.inspection_failed",
                    {**exc.to_evidence(), "pipeline_stage": stage})

    def _has_inspection_failure(self, run_id: str, stage: str, code: str) -> bool:
        for _, event in self.graph.neighbors(
            run_id, edge_type="produced", direction="out",
        ):
            if (event.type == "Event"
                    and event.payload.get("kind") == "git.inspection_failed"
                    and event.payload.get("pipeline_stage") == stage
                    and event.payload.get("code") == code):
                return True
        return False

    def _event(self, run_id: str, kind: str, detail: dict) -> None:
        pipeline_recovery.record_event(self, run_id, kind, detail)

    def _record_run_usage(self, run: Node) -> Node | None:
        """Append the first usage observation without disrupting completion."""
        observe_local_claude(self.graph, run.provenance.get("mission"), run.id, run.payload)
        try:
            with self.graph.transaction() as tx:
                existing = tx.produced_events(run.id, kind="run.usage")
                if existing:
                    return existing[0]
                engine = str(run.payload.get("engine") or "")
                adapter = self.engines.get(engine)
                summary = None
                stdout = None
                run_dir = Path(str(run.payload.get("run_dir") or ""))
                stdio_dir = _run_stdio_dir(run, run_dir)
                if adapter is not None:
                    stdout_path = stdio_dir / "stdout"
                    try:
                        stdout = stdout_path.read_text(
                            encoding="utf-8", errors="replace")
                        summary = adapter.parse_stream(stdout)
                    except Exception:
                        summary = None
                session_id = summary.session_id if summary is not None else None
                validator = getattr(adapter, "valid_session_id", None)
                if validator is not None and not validator(session_id):
                    session_id = None
                codex_home = (
                    self._codex_session_home_for_run(run)
                    if engine == "codex" else None)
                if (summary is not None and session_id is not None
                        and codex_home is not None):
                    self._persist_codex_session_manifest(
                        run, adapter, str(session_id), codex_home)
                wall_time_seconds = None
                try:
                    outcome = json.loads(
                        (run_dir / "outcome").read_text(encoding="utf-8"))
                    started = parse_timestamp(outcome.get("started_at"))
                    observed = parse_timestamp(outcome.get("observed_at"))
                    if started is not None and observed is not None:
                        wall_time_seconds = max(
                            0.0, round((observed - started).total_seconds(), 3))
                except (OSError, json.JSONDecodeError, TypeError):
                    pass
                resume_failure = 0
                if run.payload.get("execution_mode") == "resumed":
                    try:
                        stdout = (stdio_dir / "stdout").read_text(
                            encoding="utf-8", errors="replace")
                        stderr = (stdio_dir / "stderr").read_text(
                            encoding="utf-8", errors="replace")
                        detector = getattr(adapter, "resume_rejected", None)
                        resume_failure = int(bool(
                            detector and detector(stdout, stderr)))
                    except OSError:
                        resume_failure = 0
                if codex_home is not None:
                    auth_bridge = codex_home / "auth.json"
                    try:
                        if auth_bridge.is_symlink():
                            auth_bridge.unlink()
                    except OSError:
                        pass
                effective_model = run.payload.get("effective_model")
                if isinstance(effective_model, str) and effective_model:
                    effective_model_basis = "configured"
                else:
                    effective_model = stream_model(engine, stdout or "")
                    effective_model_basis = (
                        "provider_stream" if effective_model else None)
                event = tx.put_node(
                    "Event",
                    contextual_usage({"kind": "run.usage", "at": utc_now(), "engine": engine,
                     "execution_host": str(run.payload.get("execution_host") or "local"),
                     "tokens": summary.tokens if summary is not None else None,
                     "input_tokens": (summary.input_tokens
                                      if summary is not None else None),
                     "cached_input_tokens": (summary.cached_input_tokens
                                             if summary is not None else None),
                     "cache_creation_input_tokens": (
                         summary.cache_creation_input_tokens
                         if summary is not None else None),
                     "output_tokens": (summary.output_tokens
                                       if summary is not None else None),
                     "reasoning_output_tokens": (
                         summary.reasoning_output_tokens
                         if summary is not None else None),
                     "compactions": ((summary.compactions or 0)
                                     if summary is not None and engine == "codex"
                                     else None),
                     "wall_time_seconds": wall_time_seconds,
                     "corrective_turns": (
                         summary.corrective_turns
                         if summary is not None and (
                             run.payload.get("fix_of")
                             or run.payload.get("continuation_of"))
                         else 0 if summary is not None else None),
                     "resume_failures": resume_failure,
                     "correctness": (summary.correctness
                                     if summary is not None else None),
                     "cost_usd": summary.cost_usd if summary is not None else None,
                     "session_id": session_id,
                     "execution_mode": run.payload.get("execution_mode"),
                     "resume_fallback_reason": run.payload.get(
                         "resume_fallback_reason"),
                     "effective_execution_effort": (
                         self._effective_execution_effort(run, adapter)),
                     "effective_model": effective_model,
                     "effective_model_basis": effective_model_basis,
                     "usage_unparsed": (
                         getattr(summary, "usage_unparsed", None)
                         if summary is not None
                         and engine in _USAGE_MODEL_EVIDENCE_ENGINES else None),
                     "stream_event_count": summary.event_count if summary is not None else None}, engine=engine, raw=stdout),
                    {"creator": "agentos"},
                )
                tx.put_edge(run.id, event.id, "produced")
                return event
        except Exception as exc:
            # Fire-once: a first-attempt failure here permanently loses the
            # run.usage datapoint with no other retry path, so burn_report /
            # mission_usage would undercount with no signal it happened.
            # Leave a durable marker instead of just swallowing it — guarded
            # separately so the marker write cannot recurse into this failure.
            try:
                self._event(run.id, "run.usage.degraded", {
                    "reason": str(exc)[:200], "error_type": type(exc).__name__,
                })
            except Exception:
                pass
            return None

    def _persist_codex_session_manifest(
        self, run: Node, adapter, session_id: str, home: Path,
    ) -> None:
        """Persist only a sanitized locator/binding beside scoped CLI state."""
        try:
            resolved = home.resolve(strict=True)
            resolved.relative_to((self.state_root / "runs").resolve(strict=True))
            if home.is_symlink():
                return
        except (OSError, RuntimeError, ValueError):
            return
        failure, relative = adapter.validate_session_material(
            resolved, session_id)
        if failure or relative is None:
            return
        mission_id = str(run.provenance.get("mission") or "")
        mission = self.graph.get(mission_id)
        if mission is None or mission.type != "Mission":
            return
        try:
            allocation = WorktreeAllocation.from_dict(
                dict(run.payload["allocation"]))
        except Exception:
            return
        binding = self._codex_binding(
            mission_id, dict(mission.payload), allocation, adapter)
        manifest = {
            "schema_version": 1, "status": "active",
            "session_id": session_id, "session_home": resolved.as_posix(),
            "session_path": relative, "binding": binding,
        }
        destination = Path(str(run.payload["run_dir"])) / "codex-session.json"
        temporary = destination.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(manifest, sort_keys=True), encoding="utf-8")
        os.chmod(temporary, 0o600)
        temporary.replace(destination)

    def _codex_session_home_for_run(self, run: Node) -> Path | None:
        try:
            runs_root = (self.state_root / "runs").resolve(strict=True)
            raw_run_dir = Path(str(run.payload.get("run_dir") or ""))
            run_dir = raw_run_dir.resolve(strict=True)
            run_dir.relative_to(runs_root)
            if raw_run_dir.is_symlink():
                return None
        except (OSError, RuntimeError, ValueError):
            return None
        if run.payload.get("execution_mode") != "resumed":
            return run_dir / "codex-home"
        parent_ids = [str(run.payload.get(key) or "")
                      for key in ("fix_of", "continuation_of")
                      if run.payload.get(key)]
        if len(parent_ids) != 1:
            return None
        parent = self.graph.get(parent_ids[0])
        if parent is None or parent.type != "Run":
            return None
        try:
            raw_parent_dir = Path(str(parent.payload.get("run_dir") or ""))
            parent_dir = raw_parent_dir.resolve(strict=True)
            parent_dir.relative_to(runs_root)
            if raw_parent_dir.is_symlink():
                return None
            manifest = json.loads(
                (parent_dir / "codex-session.json").read_text(encoding="utf-8"))
        except (OSError, RuntimeError, ValueError, json.JSONDecodeError):
            return None
        raw_home = manifest.get("session_home") if isinstance(manifest, dict) else None
        if not isinstance(raw_home, str):
            return None
        try:
            home_path = Path(raw_home)
            home = home_path.resolve(strict=True)
            home.relative_to(runs_root)
            if home_path.is_symlink():
                return None
            return home
        except (OSError, RuntimeError, ValueError):
            return None

    def _effective_execution_effort(self, run, adapter):
        if run.payload.get('execution_host', 'local') != 'local' or 'prepared_candidate' in run.payload:
            from .storage.remote_return import execution_effort
            return execution_effort(self.graph, run)
        return (self._codex_effective_effort(run, adapter) if run.payload.get('engine') == 'codex'
                else run.payload.get('effective_execution_effort'))

    def _codex_effective_effort(self, run: Node, adapter) -> str | None:
        mission_id = run.provenance.get("mission")
        mission = self.graph.get(mission_id) if isinstance(mission_id, str) else None
        if mission is None or mission.type != "Mission":
            return None
        effort = mission.payload.get("execution_effort")
        return adapter.effective_effort(str(effort) if effort else None)

    def _mission_row(self, mission_id: str) -> dict:
        row = self._maybe_mission_row(mission_id)
        if row is None:
            raise ServiceError("mission.not_found", mission_id)
        return row

    def _maybe_mission_row(self, mission_id: str) -> dict | None:
        """The mission projection, with workflow AUTHORITY overlaid.

        `state` is always the reducer's authoritative state and
        `workflow_version` the version it was read at — the pair a caller must
        carry back into its transitions for the compare-and-swap to mean
        anything.
        """
        rows = canonical_mission_rows(
            self.graph, mission_id=mission_id, limit=1)
        return rows[0] if rows else None

    # -- the workflow seam -------------------------------------------------
    def _cursor(self, mission_id: str) -> WorkflowCursor:
        """A cursor at the workflow version this caller observes right now."""
        row = self._mission_row(mission_id)
        return self._cursor_for(mission_id, row)

    @staticmethod
    def _cursor_for(mission_id: str, row: dict) -> WorkflowCursor:
        return WorkflowCursor(
            mission_id, row["state"], row.get("workflow_version", 0))

    def _command(
        self, mission_id: str, state: str, *, trigger: str,
        cursor: WorkflowCursor | None = None, run_id: str | None = None,
        blocked: str | None = None, actor: str = "agentos",
        detail: dict | None = None,
        drive_effects: bool = True,
    ) -> WorkflowResult:
        """Apply an operator/API verb. Somebody with authority asked for this.

        `WorkflowCommand` requires a revision to compare-and-swap against.
        Every in-tree flow threads its own cursor, captured before whatever
        fallible work precedes the transition; a caller that supplies none
        gets the mission's cursor read right here instead, which is a valid
        revision but not the flow-initial one, so it forgoes the earlier
        capture's protection against a race that lands in between.
        """
        cursor = cursor or self._cursor(mission_id)
        return self._set_state(WorkflowCommand(
            mission_id=mission_id, to_state=state, trigger=trigger,
            expected_version=cursor.version,
            actor=actor, blocked=blocked, run_id=run_id,
            detail=detail or {},
        ), cursor, drive_effects=drive_effects)

    def _observe(
        self, mission_id: str, state: str, *, trigger: str,
        cursor: WorkflowCursor | None = None, run_id: str | None = None,
        blocked: str | None = None, actor: str = "agentos",
        detail: dict | None = None,
    ) -> WorkflowResult:
        """Apply a pipeline fact. The machinery saw this; nobody asked for it.

        `ObservedEvent` requires the same mandatory revision as a command —
        the reducer no longer accepts a state-only staleness check or an
        omitted one. Same fallback as `_command` when no cursor is threaded
        in.
        """
        cursor = cursor or self._cursor(mission_id)
        return self._set_state(ObservedEvent(
            mission_id=mission_id, to_state=state, trigger=trigger,
            expected_version=cursor.version,
            actor=actor, blocked=blocked, run_id=run_id,
            detail=detail or {},
        ), cursor)

    def _set_state(
        self, request, cursor: WorkflowCursor, *, drive_effects: bool = True,
    ) -> WorkflowResult:
        """The one path a mission's state changes through.

        `apply` commits authority, projection, and causal Event atomically or
        raises. Effects run strictly AFTER the commit, so a rejected stale
        transition emits no notification, no dispatch, no memory, no rebuild.
        """
        result = self.reducer.apply(request)
        cursor.observe(result)
        if drive_effects:
            self._run_effects(result)
        self._withdraw_advanced_pipeline_recovery_decisions(result.mission_id)
        if result.state == "CANCELLED":
            self._cleanup_cancelled_worktree(result.mission_id)
        if result.state in ("FAILED", "CANCELLED"):
            self._settle_terminal_idea(result.mission_id)
        if result.state == "MERGED":
            idea_settlement.queue_follow_up(self, result.mission_id)
        return result

    def _run_effects(self, result: WorkflowResult) -> None:
        """Attempt this transition's committed outbox rows after commit.

        Delivery failure never rewrites or misreports the transition. The row
        records one durable failure receipt and requires explicit recovery;
        startup reconciliation never executes the failed effect again.
        """
        try:
            self.drive_workflow_effects(
                transition_event_id=result.event_id,
                limit=max(1, len(result.effects)),
            )
        except Exception:
            # The authoritative transition is already committed. Its outbox
            # row, rather than a traceback or a false caller failure, is the
            # durable recovery contract.
            return

    def drive_workflow_effects(
        self, *, transition_event_id: str | None = None,
        now: float | None = None,
        limit: int = WorkflowEffectQueue._WORKFLOW_EFFECT_BATCH_LIMIT,
    ) -> list[dict]:
        """Deliver due effects in transition order under a renewable fence."""
        return self._workflow_effect_queue.drive(
            transition_event_id=transition_event_id, now=now, limit=limit)

    def _claim_workflow_effect(
        self, *, transition_event_id: str | None, now: float,
    ) -> dict | None:
        return self._workflow_effect_queue.claim(
            transition_event_id=transition_event_id, now=now)

    def _renew_workflow_effect(self, row: dict, *, now: float) -> None:
        self._workflow_effect_queue.renew(row, now=now)

    def _execute_workflow_effect(
        self, row: dict, *, claim_checked: bool = False,
        now: float | None = None,
    ) -> dict:
        return self._workflow_effect_queue.execute(
            row, claim_checked=claim_checked, now=now)

    def _complete_workflow_effect(self, row: dict, result: dict) -> Node:
        return self._workflow_effect_queue.complete(row, result)

    def _release_workflow_effect(
        self, row: dict, exc: Exception, *, now: float,
    ) -> Node | None:
        return self._workflow_effect_queue.release(row, exc, now=now)

    def _dispatch_effect_dispatch_queued(self, row: dict, payload: dict) -> dict:
        started = self.dispatch_queued()
        return {"started_count": len(started), "started": started[:50]}

    def _dispatch_effect_notify_terminal(self, row: dict, payload: dict) -> dict:
        # A block arrives with its drafted remedy: the card is offered before
        # the notification so the push can name the draft.
        block_remedy.offer_on_transition(
            self, str(row["mission_id"]), str(payload["state"]), payload.get("blocked"))
        self._notify_terminal(
            str(row["mission_id"]), str(payload["state"]),
            str(payload["prior_state"]), payload.get("blocked"),
            workflow_effect_id=str(row["effect_id"]),
            workflow_claim=row,
        )
        return {
            "local_enqueue": "committed",
            "provider_delivery": "pending",
            "provider_delivery_semantics": "single_attempt",
        }

    def _dispatch_effect_failure_memory(self, row: dict, payload: dict) -> dict:
        memory = self._record_failure_memory(
            str(row["mission_id"]), str(payload["state"]),
            payload.get("blocked"),
        )
        return {"memory_id": memory.id if memory is not None else None}

    def _dispatch_effect_merge_memory(self, row: dict, payload: dict) -> dict:
        memory = self._record_merge_memory(
            str(row["mission_id"]),
            payload.get("detail") if isinstance(
                payload.get("detail"), dict) else None,
        )
        return {"memory_id": memory.id if memory is not None else None}

    def _dispatch_effect_cooccurrence_rebuild(self, row: dict, payload: dict) -> dict:
        if policy_mod.fast_path_enabled():
            return {"skipped": True, "reason": "workflow.mode=fast"}
        result = schedule_rebuild(self.graph, str(row["mission_id"]))
        return {
            "edges_added": result.edges_added,
            "candidates_scored": result.candidates_scored,
        }

    def _dispatch_effect_retire_origin_idea(self, row: dict, payload: dict) -> dict:
        return self._retire_origin_idea(
            str(row["mission_id"]), payload.get("blocked"))

    #: effect name -> unbound handler, called as ``handler(self, row, payload)``.
    _WORKFLOW_EFFECT_HANDLERS = {
        EFFECT_DISPATCH_QUEUED: _dispatch_effect_dispatch_queued,
        EFFECT_NOTIFY_TERMINAL: _dispatch_effect_notify_terminal,
        EFFECT_FAILURE_MEMORY: _dispatch_effect_failure_memory,
        EFFECT_MERGE_MEMORY: _dispatch_effect_merge_memory,
        EFFECT_COOCCURRENCE_REBUILD: _dispatch_effect_cooccurrence_rebuild,
        EFFECT_RETIRE_ORIGIN_IDEA: _dispatch_effect_retire_origin_idea,
    }

    def _dispatch_workflow_effect(
        self, effect: str, row: dict, payload: dict,
    ) -> dict:
        """The effect-execution callback surface: what each named effect
        actually does, once WorkflowEffectQueue has validated the claim."""
        handler = self._WORKFLOW_EFFECT_HANDLERS.get(effect)
        if handler is None:
            raise ServiceError("workflow_effect.unknown", effect)
        return handler(self, row, payload)

    def _on_workflow_effect_delivered(
        self, effect: str, row: dict, result: dict,
    ) -> None:
        if effect == EFFECT_NOTIFY_TERMINAL:
            # The local enqueue is committed and receipted first. A provider
            # ambiguity can retry the digest, but can no longer make the
            # workflow effect itself execute again.
            try:
                self.notifier.flush_due_digests()
            except Exception:
                pass

    def _on_workflow_effect_failed(
        self, mission: Node, row: dict, failure_receipt: Node,
    ) -> None:
        self._warn_once(
            mission, state="WORKFLOW_EFFECT_FAILED",
            transition=str(row["effect_id"]),
            event_class="workflow_effect_failed",
            title="Review failed workflow effect",
            body=(
                f"Review {row['effect']} for mission "
                f"{row['mission_id']}. Automated retries "
                f"stopped; inspect receipt "
                f"{failure_receipt.id} "
                "before retrying the mission."
            ),
        )

    def _related_missions(self, mission_id: str) -> list[dict]:
        """Up to 5 co-occurrence neighbors: id, goal, weight, state, and the
        tokens that caused the match."""
        related: list[dict] = []
        seen: set[str] = set()
        for edge, node in self.graph.neighbors(
            mission_id, direction="both", kind="derived",
        ):
            if edge.method != cooccurrence_mod.METHOD or node.type != "Mission":
                continue
            if node.id == mission_id or node.id in seen:
                continue
            seen.add(node.id)
            op = self._maybe_mission_row(node.id)
            related.append({
                "id": node.id,
                "goal": node.payload.get("goal") if isinstance(node.payload, dict) else None,
                "weight": edge.weight,
                "state": op["state"] if op is not None else None,
                "matched_tokens": list(
                    cooccurrence_mod.explain(self.graph, mission_id, node.id)),
            })
        related.sort(key=lambda item: (-(item["weight"] or 0.0), item["id"]))
        return related[:5]

    def _notify_terminal(
        self, mission_id: str, state: str, prior_state: str | None,
        blocked: str | None, *, workflow_effect_id: str | None = None, workflow_claim: dict | None = None,
    ) -> None:
        if not self.notifier.channels:
            return
        if state not in _TERMINAL_NOTIFY or state == prior_state:
            return
        mission = self.graph.get(mission_id)
        if mission is None:
            return
        transition = workflow_effect_id
        goal = str(mission.payload.get("goal") or "").strip() or mission_id
        mix = mission_engine_mix(mission.payload)
        actual_reviewer = None
        for _, run in self.graph.neighbors(
            mission_id, edge_type="executed_as", direction="out",
        ):
            for _, review in self.graph.neighbors(
                run.id, edge_type="reviewed_by", direction="out",
            ):
                if review.type == "Review" and is_binding_review(review.payload):
                    actual_reviewer = review.payload.get("reviewer_engine") or actual_reviewer
        evidence = render_engine_mix(mix)
        if actual_reviewer:
            evidence += f" · actual reviewer {actual_reviewer}"
        if state == "DRAFT_READY":
            title = f"Draft ready: {goal[:70]}"
            body = (f"Mission {mission_id} reached DRAFT_READY and is ready for review."
                    f"\nEngines: {evidence}")
        elif state == "FAILED":
            title = f"Mission failed: {goal[:70]}"
            body = (f"Mission {mission_id} FAILED"
                    + (f": {blocked}" if blocked else ".")
                    + f"\nEngines: {evidence}")
        else:  # RECOVERY_REQUIRED
            title = f"Recovery required: {goal[:70]}"
            body = (f"Mission {mission_id} needs recovery"
                    + (f": {blocked}" if blocked else ".")
                    + f"\nEngines: {evidence}")
        if state in ("FAILED", "RECOVERY_REQUIRED"):
            hint = self.recovery_hint(mission_id)
            step = (hint["recommended_action"] or "no executable recovery action").replace("_", " ")
            body += f"\nRecommended: {step}. {hint['reason']}"
            body += block_remedy.notification_line(self, mission_id)
        notification = {
            "title": title,
            "body": body,
            "mission": mission_id,
            "state": state,
            "transition": transition,
            "engine_mix": mix,
            "actual_reviewer": actual_reviewer,
        }
        if workflow_effect_id is not None:
            notification["workflow_effect_id"] = workflow_effect_id
        notification["_workflow_claim"] = workflow_claim
        self.notifier.notify_state(mission, notification)

    def _transition_token(self, mission_id: str, state: str) -> int:
        """A per-entry token so a retry that leaves and re-enters the same
        terminal state is a distinct transition. It is the count of distinct
        transition tokens already recorded for this mission+state — 0 on the
        first entry, incrementing on each genuine re-entry."""
        seen = set()
        for _, node in self.graph.neighbors(
            mission_id, edge_type="receipt_of", direction="in",
        ):
            payload = node.payload
            if (payload.get("effect") == "state_notification"
                    and payload.get("mission") == mission_id
                    and payload.get("state") == state):
                seen.add(payload.get("transition"))
        return len(seen)

    def _set_blocked(self, mission_id: str, blocked: str | None, *, run_id: str | None = None,
                     run_states: tuple[str, ...] = ("RUNNING",)) -> bool:
        from .storage.mission_blockers import set_blocked
        return set_blocked(self.graph, mission_id, blocked, expected_version=self._cursor(mission_id).version,
                           run_id=run_id, run_states=run_states)
