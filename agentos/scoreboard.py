"""Graph-derived engine scoreboard — the cutover report.

Aggregates every mission's recorded artifacts (Runs, Reviews, Evidence,
Answers, Receipts, usage Events) into per-engine, per-reviewer, and per-repo
statistics. On-demand full scan, following ``usage.burn_report``'s precedent;
no caches, no new node types.

Cost here sums run-usage Events only — Oracle planning turns carry no
cost_usd and are deliberately excluded, so these numbers are comparable
across engines. A mission's evidence pack reports planning + run usage
together via ``usage.mission_usage`` and will read higher.

Mission state labels come from the mutable ``missions`` operational table;
everything authoritative (verdicts, evidence, cost) comes from the
append-only graph. Canonical MERGED is the one merged shape, mirroring
``history()``'s displayed state.
"""

from __future__ import annotations

import json
import sqlite3
import statistics
import sys
from functools import cache, lru_cache, partial
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping, Sequence

from . import brain_trust
from .owner_effort import escaped_defect_summary, false_block_summary
from .attention import (
    EFFECT_APPROVAL_BATCH,
    EFFECT_DECISION_NOTIFICATION,
    TIER_BLOCKED,
    TIER_NEEDS_YOU,
    notification_tier_for_decision,
)
from .bundles import (
    MissionBundle,
    all_receipts_by_run,
    approval_decision,
    collect_mission_bundle,
    is_shadow_review,
)
from .engine_health import (
    CANARY_EVENT_KIND, QUOTA_EVENT_KIND, SIGNAL_WINDOW_SECONDS,
    engine_signal_rows_from_events, engine_signal_window_report,
)
from .graph import Graph, GraphError, Node
from .director_effort import _accumulate_director_effort, director_effort_summary
from .ids import utc_now
from .mission import mission_routing_view
from .projections import (
    MissionSettlement, MissionSettlementProjection, certificate_complete,
)
from .usage import (UsageObservation, normalize_usage_observation,
                    parse_timestamp)
from .scoreboard_autonomy import autonomy_summary, owner_interventions_summary
from .routing_ledger import (build_routing_ledger, load_routing_policy,
                             project_run_cost, routing_qualification_rejection,
                             usage_recorded_at)
from .verification_preflight import blocking_findings, preflight_verification

_ACTIVE_STATES = frozenset({
    "DRAFT", "PLANNING", "SPEC_READY", "APPROVED", "RUNNING",
    "VERIFYING", "REVIEWING", "WAITING",
})
_FLAKY_LIMIT = 20
_COMMAND_MISSION_LIMIT = 50
_COMMAND_WINDOW_DAYS = 7
_ACCEPTANCE_PROBE_PATH = "docs/notes/.heal"
_INTERRUPTIONS_WINDOW_DAYS = 14
_INTERRUPTIONS_BLOCKED_REFERENCE_PER_DAY = 2
_TERMINAL_FAILURE_BUCKETS = frozenset({"failed", "recovery_required"})
_INFRA_STATUS_CODES = frozenset({
    "provider_failed", "transport_failed", "auth_failed", "authentication_failed",
    "spawn_failed", "supervisor_failed", "supervisor_lost", "interrupted_restart",
})
_INFRA_CODES = (
    "spawn_failed", "spawn failure",
    "provider_failed", "provider failure", "provider unavailable",
    "transport_failed", "transport failure", "transport unavailable",
    "review_transport_unavailable", "review_failed:all_reviewers_failed",
    "authentication_failed", "auth_failed", "unauthorized", "credential_failed",
    "interrupted_restart", "process record missing",
    "supervisor died", "supervisor died without outcome", "supervisor_lost",
    "connection reset",
    "connection refused", "network_error", "rate_limit", "oracle.turn_failed",
    "oracle.turn_reported_failure", "oracle.turn_timeout",
    "oracle.final_message_missing",
)


class _ReportGraph:
    """Reuse graph reads within one report, never across requests."""

    def __init__(self, graph: Graph) -> None:
        self._graph = graph
        self.get = lru_cache(maxsize=32)(graph.get)
        self.head_of = lru_cache(maxsize=32)(graph.head_of)
        self._neighbors = lru_cache(maxsize=16)(graph.neighbors)
        self._nodes_of_type = graph.nodes_of_type
        self._scans = {}

    def require(self, node_id: str) -> Node:
        node = self.get(node_id)
        if node is None:
            raise GraphError("graph.node_not_found", node_id)
        return node

    def neighbors(self, *args, **kwargs) -> list[tuple]:
        return list(self._neighbors(*args, **kwargs))

    def nodes_of_type(self, *args, **kwargs) -> list[Node]:
        return list(self._nodes_of_type(*args, **kwargs))

    def iter_type(self, node_type, **filters):
        if node_type not in ('Event', 'Receipt'):
            return self._graph.iter_type(node_type, **filters)
        key = (node_type, json.dumps(filters, sort_keys=True))
        if key not in self._scans:
            self._scans[key] = tuple(self._graph.iter_type(node_type, **filters))
        return iter(self._scans[key])

    iter_events_matching = Graph.iter_events_matching
    iter_events_with_kind_prefix = Graph.iter_events_with_kind_prefix

    def lineage(self, node_id: str, *, max_depth: int = 12) -> list[dict]:
        return Graph.lineage(self, node_id, max_depth=max_depth)

    def __getattr__(self, name: str):
        return getattr(self._graph, name)


class _NormalizedUsageGraph:
    """Read-only graph view that normalizes usage payload observations."""

    def __init__(self, graph: Graph) -> None:
        self._graph = graph

    @staticmethod
    def _node(node: Node | None) -> Node | None:
        if (node is None or node.type != "Event"
                or node.payload.get("kind") != "run.usage"):
            return node
        payload = {**node.payload,
                   **normalize_usage_observation(node.payload).as_dict()}
        return Node(node.id, node.type, node.schema_version, payload,
                    node.provenance, node.digest, node.created_at)

    def get(self, node_id: str) -> Node | None:
        return self._node(self._graph.get(node_id))

    def require(self, node_id: str) -> Node:
        return self._node(self._graph.require(node_id))

    def nodes_of_type(self, *args, **kwargs) -> list[Node]:
        return [self._node(node)
                for node in self._graph.nodes_of_type(*args, **kwargs)]

    def iter_type(self, *args, **kwargs):
        return (self._node(node) for node in self._graph.iter_type(*args, **kwargs))

    iter_events_matching = Graph.iter_events_matching
    iter_events_with_kind_prefix = Graph.iter_events_with_kind_prefix

    def neighbors(self, *args, **kwargs) -> list[tuple]:
        return [(edge, self._node(node))
                for edge, node in self._graph.neighbors(*args, **kwargs)]

    def head_of(self, node_id: str) -> Node:
        return self._node(self._graph.head_of(node_id))

    def __getattr__(self, name: str):
        return getattr(self._graph, name)


def compute(graph: Graph, mission_rows: Sequence[Mapping]) -> dict:
    if hasattr(graph, 'database'):
        from .storage.scoreboard_report import read
        return read(graph)
    return _compute(graph, mission_rows)


def _owner_outcome_report(graph, director_acc, self_slug, scored_mission_ids) -> dict:
    """Owner metrics retain their explicit accepted-outcome or scored-Mission cohorts."""
    return {"director_effort": director_effort_summary(director_acc, self_slug),
            "escaped_defects": escaped_defect_summary(graph, director_acc["_accepted"]),
            "false_blocks": false_block_summary(graph, scored_mission_ids)}


def _compute(graph: Graph, mission_rows: Sequence[Mapping]) -> dict:
    """Aggregate the graph into the cutover report. Pure read."""
    from .live_proof import merge_time, summarize
    graph = _ReportGraph(graph)
    rows_by_id = {str(row["mission_id"]): row for row in mission_rows if row.get("mission_id")}
    receipts_by_run = all_receipts_by_run(graph)
    settlements = MissionSettlementProjection(graph)
    live_certificates, merge_times, intervention_bundles = [], {}, []

    def settlement_bucket(state: str, bundle: MissionBundle) -> str:
        row = rows_by_id.get(bundle.mission.id, {})
        settlement = settlements.settlement(
            bundle.mission.id, state,
            str(row.get("run_id") or "") or None,
        )
        certificate = _mission_completion_certificate(
            graph, bundle, state, settlements)
        live_certificates.append((state, certificate, merge_times.setdefault(
            bundle.mission.id, merge_time(graph, bundle, state, row.get("run_id"), settlement))))
        return _state_bucket(state, settlement, certificate=certificate)

    totals = _empty_mission_counts()
    engines: dict[str, dict] = {}
    reviewers: dict[str, dict] = {}
    repos: dict[str, dict] = {}
    execution_hosts: dict[str, dict] = {}
    mission_dates: dict[str, str] = {}
    slop_acc: dict[str, dict] = {}
    continuations = {"grants": 0, "automatic": 0, "human": 0,
                     "outcomes": {"delivered": 0, "re_blocked": 0,
                                  "pending": 0}}
    self_slug = _self_repo_slug()
    root_identity = cache(_root_identity)
    director_acc: dict = {
        "_accepted": [],  # non-superseded accepted mission ids
        "_decision_counts": [],
        "_latency_samples": [],
        "_intent_plan_samples": [],
        "_superseded_accepted": 0,
        "_total_accepted_including_superseded": 0,
        "_evidence_confirmed": 0,
        "_evidence_not_recorded": 0,
        "_evidence_fractions": [],
        "_repo_self": 0,
        "_repo_foreign": 0,
        "_repo_unknown": 0,
        "_recovery_interventions": {},
    }

    for mission_id, row in sorted(rows_by_id.items()):
        try:
            bundle = collect_mission_bundle(graph, mission_id, receipts_by_run=receipts_by_run)
        except GraphError:
            continue  # operational row without a graph node — nothing to score
        intervention_bundles.append(bundle)
        engine = _engine_of(bundle)
        stats = engines.setdefault(engine, _empty_engine_stats())
        bucket = settlement_bucket(str(row.get("state") or ""), bundle)
        totals["missions"] += 1
        totals[bucket] += 1
        stats["missions"]["attempted"] += bool(bundle.runs)
        stats["missions"]["total"] += 1
        stats["missions"][bucket] += 1

        classification = _classify_failure(row, bundle, bucket)
        if classification:
            totals[f"{classification}_failures"] += 1
            stats["missions"][f"{classification}_failures"] += 1

        _accumulate_runs(stats, bundle, bucket)
        _accumulate_execution_hosts(execution_hosts, bundle, mission_id)
        _accumulate_continuations(continuations, stats, bundle, bucket)
        _accumulate_reviews(stats, reviewers, bundle)
        _accumulate_latency(stats, bundle)
        _accumulate_cost(stats, bundle, bucket)
        repo_name = _repo_identity_from_repository(
            bundle.mission.payload.get("repository"), root_identity)
        _accumulate_repo(repos, bundle, bucket, repo_name)
        _accumulate_slop_deltas(slop_acc, engine, bundle, bucket)
        mission_dates[mission_id] = bundle.mission.created_at
        _accumulate_director_effort(
            graph, bundle, row, settlements, self_slug, director_acc,
            repo_slug=repo_name,
        )

    for engine in _planning_infrastructure_failures(graph):
        totals["infra_failures"] += 1
        stats = engines.setdefault(engine, _empty_engine_stats())
        stats["missions"]["infra_failures"] += 1

    _finalize_outcome_rates(totals)
    for stats in engines.values():
        _finalize_engine(stats)
    for stats in reviewers.values():
        received = stats["reviews"]
        stats["block_rate"] = _rate(stats["blocked"], received)

    generated_at = utc_now()
    command_report = _command_report(
        graph, rows_by_id, mission_dates, receipts_by_run, generated_at=generated_at)
    autonomy = autonomy_summary(graph, mission_dates, merge_times, generated_at=generated_at,
        bundle_reader=partial(collect_mission_bundle, graph, receipts_by_run=receipts_by_run))
    return {
        "generated_at": generated_at,
        "live_outcomes": summarize(live_certificates, generated_at=generated_at),
        "totals": totals,
        "engines": {name: engines[name] for name in sorted(engines)},
        "reviewers": {name: reviewers[name] for name in sorted(reviewers)},
        "repos": {name: repos[name] for name in sorted(repos)},
        "execution_hosts": {
            "missing_host_fact_assumption": "local",
            "by_host": {
                host: {
                    "missions": len(execution_hosts[host]["missions"]),
                    "runs": execution_hosts[host]["runs"],
                    "assumed_local_runs": execution_hosts[host][
                        "assumed_local_runs"],
                }
                for host in sorted(execution_hosts)
            },
        },
        "continuations": continuations,
        "brain_autonomy": brain_autonomy_summary(graph),
        "engine_signals": engine_signal_summary(graph),
        "brain_rope": brain_rope_summary(graph, mission_rows),
        "interruptions": interruptions_summary(graph),
        "autonomy": autonomy,
        "owner_interventions": owner_interventions_summary(graph, intervention_bundles),
        **command_report,
        "shadow_review": shadow_review_summary(graph),
        "reviewer_calibration": reviewer_calibration_summary(graph),
        "software_eval": software_eval_summary(graph),
        "slop_deltas": finalize_slop_deltas(slop_acc),
        "routing_ledger": build_routing_ledger(
            _NormalizedUsageGraph(graph), mission_rows,
            state_bucket=settlement_bucket,
            classify_failure=_classify_failure,
            review_is_infrastructure=_review_is_infrastructure),
        "routing_measurement": routing_measurement_summary(
            graph, mission_rows, state_bucket=settlement_bucket,
            classify_failure=_classify_failure,
            review_is_infrastructure=_review_is_infrastructure),
        **_owner_outcome_report(graph, director_acc, self_slug, mission_dates),
    }


def _software_eval_module():
    """Lazy import of `tools/software_eval.py`'s read-side aggregation --
    the exact same `report`-facing functions, never a reimplementation, so
    this advisory block and `software_eval.py report` can never drift."""
    tools_dir = str(Path(__file__).resolve().parents[1] / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import software_eval
    return software_eval


def software_eval_summary(graph: Graph) -> dict:
    """The advisory `software_eval` scoreboard block: Software Quality
    Bench's recorded Evidence, aggregated with the same rate definitions
    `software_eval.py report` uses. Safe on a graph with no recorded
    Evidence of this kind."""
    return _software_eval_module().scoreboard_block(graph)


def engine_signal_summary(graph: Graph, *, now: datetime | None = None) -> dict:
    """Equal-window engine-signal comparison from recorded probe Events.

    Pure read of append-only ``engine.canary``/``engine.quota`` Events. It
    reports expected, eligible, observed, adverse, and per-taxonomy counts
    with coverage and a 95% Wilson interval when a rate is defined, and
    never touches routing policy, routing decisions, or the routing ledger.
    """
    events = [
        node
        for kind in (CANARY_EVENT_KIND, QUOTA_EVENT_KIND)
        for node in graph.iter_events_matching(kind=kind, newest_first=True)
    ]
    rows = engine_signal_rows_from_events(
        events, now=_utc_datetime(now).timestamp(),
        window_seconds=SIGNAL_WINDOW_SECONDS)
    return engine_signal_window_report(
        rows, window_seconds=SIGNAL_WINDOW_SECONDS)


def brain_autonomy_summary(graph: Graph) -> dict:
    """Classify each non-report brain decision once from durable provenance."""
    summary = {"total": 0, "autonomous": 0, "escalated": 0, "by_tier": {}}
    for node in graph.iter_type("Event", payload={"kind": "operator_brain.decision"}):
        payload = node.payload
        if payload.get("action") == "report_only":
            continue
        tier = payload.get("autonomy_tier") or "legacy"
        bucket = "escalated" if bool(payload.get("ask_first")) else "autonomous"
        summary["total"] += 1
        summary[bucket] += 1
        tier_counts = summary["by_tier"].setdefault(
            str(tier), {"total": 0, "autonomous": 0, "escalated": 0})
        tier_counts["total"] += 1
        tier_counts[bucket] += 1
    summary["by_tier"] = {
        tier: summary["by_tier"][tier] for tier in sorted(summary["by_tier"])}
    return summary


def _latest_brain_eval(graph: Graph) -> dict:
    runs = list(graph.iter_type("Evidence", payload={"kind": "brain_eval_run"}))
    latest = max(runs, key=lambda node: node.id, default=None)
    if latest is None:
        return {"latest_run_id": None, "status": "not_run"}
    aggregate = dict(latest.payload.get("aggregate") or {})
    from .brain_eval import valid_eval_run_payload
    valid = valid_eval_run_payload(latest.payload)
    return {
        "latest_run_id": latest.id,
        "suite_version": latest.payload.get("suite_version"),
        "mode": latest.payload.get("mode"),
        "engine": latest.payload.get("engine"),
        "model": latest.payload.get("model"),
        "prompt_registry_digest": latest.payload.get(
            "prompt_registry_digest"),
        "aggregate": aggregate,
        "status": (
            "passed" if valid and aggregate.get("failed") == 0
            else "failed" if valid else "invalid"),
        "recorded_at": latest.payload.get("recorded_at"),
    }


def _answer_decision(graph: Graph, answer):
    linked = [node for _, node in graph.neighbors(
        answer.id, edge_type="answers", direction="out")
        if node.type == "Decision"]
    return linked[-1] if linked else None


def _accumulate_brain_decision(
    node, by_class: dict[str, dict[str, int]], authorization: dict[str, int],
) -> None:
    action_class = str(node.payload.get("action_class") or "legacy")
    bucket = by_class.setdefault(action_class, {
        "proposals": 0, "ask_first": 0, "do_and_report": 0, "denied": 0,
    })
    bucket["proposals"] += 1
    mode = str(node.payload.get("authorization_mode") or "unknown")
    authorization[mode if mode in authorization else "unknown"] += 1
    if mode in {"ask_first", "do_and_report"}:
        bucket[mode] += 1
    if node.payload.get("trust_band") == brain_trust.BAND_DENIED:
        bucket["denied"] += 1


def _brain_action_ledger(decision_events: list, action_events: list) -> dict:
    by_class: dict[str, dict[str, int]] = {}
    authorization = {"ask_first": 0, "do_and_report": 0, "unknown": 0}
    outcomes: dict[str, int] = {}
    for node in decision_events:
        _accumulate_brain_decision(node, by_class, authorization)
    for node in action_events:
        outcome = str(node.payload.get("status") or "unknown")
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    effects = sum(
        node.payload.get("status") == "success"
        and node.payload.get("action") != "report_only"
        for node in action_events)
    # Rates use only classified decisions (ask_first + do_and_report); the
    # "unknown" authorization mode is excluded from both numerator and
    # denominator so a legacy or unclassified decision can't dilute either rate.
    classified = authorization["ask_first"] + authorization["do_and_report"]
    authorization["ask_first_rate"] = _rate(authorization["ask_first"], classified)
    authorization["do_and_report_rate"] = _rate(
        authorization["do_and_report"], classified)
    return {
        "proposals": len(decision_events), "effects": effects,
        "authorization": authorization,
        "outcomes": {key: outcomes[key] for key in sorted(outcomes)},
        "by_class": {key: by_class[key] for key in sorted(by_class)},
    }


def _brain_ratifications(graph: Graph, decisions: list) -> dict[str, int]:
    counts = {"pending": 0, "ratified": 0, "reversed": 0}
    for decision in decisions:
        if decision.payload.get("kind") != brain_trust.RATIFICATION_KIND:
            continue
        linked = [node for _, node in graph.neighbors(
            decision.id, edge_type="answers", direction="in")
            if node.type == "Answer"]
        choice = linked[-1].payload.get("choice") if linked else None
        key = {"ratify": "ratified", "reverse": "reversed"}.get(
            choice, "pending")
        counts[key] += 1
    return counts


def _brain_mission_approval_touch(
    graph: Graph, decision, answer,
) -> bool:
    choice = answer.payload.get("choice")
    if choice == "approve":
        return _brain_direct_approval(graph, decision)
    if not _brain_approval_authorization(decision, choice):
        return False
    return any(
        event.payload.get("status") == "success"
        and event.payload.get("authorization_id") == decision.id
        and brain_trust.action_has_valid_authorization(
            graph, event, owner_actors={"brian"})
        for event in graph.iter_type("Event", payload={"kind": "operator_brain.action"})
    )


def _brain_direct_approval(graph: Graph, decision) -> bool:
    if decision is None:
        return False
    mission = graph.get(str(decision.payload.get("mission_id") or ""))
    return bool(
        mission is not None and mission.type == "Mission"
        and decision.payload.get("mission_digest") == mission.digest
        and "approve" in (decision.payload.get("options") or []))


def _brain_approval_authorization(decision, choice: object) -> bool:
    return bool(
        decision is not None
        and decision.payload.get("kind") == brain_trust.AUTHORIZATION_KIND
        and choice == "authorize"
        and decision.payload.get("action") in {"approve", "gate_spec"})


def _brain_touch_category(graph: Graph, decision, answer) -> str | None:
    choice = answer.payload.get("choice")
    kind = decision.payload.get("kind") if decision is not None else None
    if _brain_mission_approval_touch(graph, decision, answer):
        return "approvals"
    if kind == brain_trust.AUTHORIZATION_KIND and choice in {"authorize", "reject"}:
        return "authorizations"
    if kind == brain_trust.RATIFICATION_KIND and choice in {"ratify", "reverse"}:
        return "ratifications"
    return None if choice == "withdrawn" else "unknown"


def _brain_owner_touches(graph: Graph, answers: list) -> dict[str, int]:
    counts = {"approvals": 0, "authorizations": 0,
              "ratifications": 0, "unknown": 0}
    for answer in answers:
        creator = str(answer.provenance.get("creator") or "")
        if creator != "brian":
            continue
        category = _brain_touch_category(
            graph, _answer_decision(graph, answer), answer)
        if category is not None:
            counts[category] += 1
    return counts


def _brain_trust_rows(graph: Graph, decisions: list) -> list[dict]:
    keys = sorted({
        (str(node.payload.get("repository_identity")),
         str(node.payload.get("action_class")))
        for node in decisions
        if node.payload.get("trust_band") == brain_trust.BAND_GRADUATING
        and node.payload.get("repository_identity")
        and node.payload.get("action_class")
    })
    return [{
        "repository_identity": repository, "action_class": action_class,
        **brain_trust.trust_snapshot(
            graph, repository, action_class, required_ratifications=3),
    } for repository, action_class in keys]


def _brain_violations(graph: Graph, events: list, decision_events: list,
                      action_events: list) -> dict[str, int]:
    from .brain_canary import unauthorized_effect
    counts = {
        "denied_attempts": sum(
            node.payload.get("trust_band") == brain_trust.BAND_DENIED
            for node in decision_events),
        "unauthorized_effects": sum(
            unauthorized_effect(graph, node, owner_actors={"brian"})
            for node in action_events),
        "out_of_scope_rejections": sum(
            node.payload.get("kind") in {
                "operator_brain.response_rejected", "operator_brain.chat_rejected"}
            and node.payload.get("code") == "brain.target_outside_goal"
            for node in events),
        "duplicate_effects": sum(
            node.payload.get("outcome") == "duplicate"
            for node in action_events),
    }
    return {**counts, "total": sum(counts.values())}


def _brain_action_mission(graph: Graph, event) -> object | None:
    """The durably bound Mission node for one action Event, if any.

    Binding is the ``derived_from`` edge ``brain.py`` records alongside every
    mission-targeted action outcome, never the payload's ``mission_id``
    string alone: the edge target must actually resolve to a Mission node.
    """
    linked = [node for _, node in graph.neighbors(
        event.id, edge_type="derived_from", direction="out")
        if node.type == "Mission"]
    return linked[-1] if linked else None


def _brain_driven_mission_outcome(
    row: Mapping | None, graph: Graph, mission_id: str,
    receipts_by_run: Mapping, settlements: MissionSettlementProjection,
) -> str:
    """Classify one Brain-driven mission into a single outcome bucket."""
    if row is None:
        return "unknown_or_unbound"
    try:
        bundle = collect_mission_bundle(
            graph, mission_id, receipts_by_run=receipts_by_run)
    except GraphError:
        return "unknown_or_unbound"
    state = str(row.get("state") or "")
    settlement = settlements.settlement(
        mission_id, state, str(row.get("run_id") or "") or None)
    certificate = _mission_completion_certificate(
        graph, bundle, state, settlements)
    bucket = _state_bucket(state, settlement, certificate=certificate)
    if bucket in ("merged", "draft_ready"):
        return "successful"
    if bucket == "active":
        return "active"
    if bucket in _TERMINAL_FAILURE_BUCKETS:
        classification = _classify_failure(row, bundle, bucket)
        if classification == "infra":
            return "infrastructure_failed"
        if classification == "mission":
            return "mission_failed"
    return "unknown_or_unbound"


def _brain_driven_missions_summary(
    graph: Graph, mission_rows: Sequence[Mapping], action_events: list,
) -> dict:
    """Missions durably bound to a successful, non-report Brain action.

    Evidence that cannot bind to a real Mission node is reported separately
    and never contributes to the mission outcome counts or unattended rate.
    """
    bound: dict[str, int] = {}
    unbound_or_unusable = 0
    for event in action_events:
        if (event.payload.get("status") != "success"
                or event.payload.get("action") == "report_only"):
            continue
        mission = _brain_action_mission(graph, event)
        if mission is None:
            unbound_or_unusable += 1
            continue
        bound[mission.id] = bound.get(mission.id, 0) + 1

    rows_by_id = {
        str(row["mission_id"]): row for row in mission_rows
        if row.get("mission_id")
    }
    receipts_by_run = all_receipts_by_run(graph)
    settlements = MissionSettlementProjection(graph)
    outcomes = {"active": 0, "successful": 0, "mission_failed": 0,
                "infrastructure_failed": 0, "unknown_or_unbound": 0}
    for mission_id in sorted(bound):
        outcomes[_brain_driven_mission_outcome(
            rows_by_id.get(mission_id), graph, mission_id,
            receipts_by_run, settlements)] += 1

    denominator = outcomes["successful"] + outcomes["mission_failed"]
    return {
        "evidence_bound": sum(bound.values()),
        "evidence_unbound_or_unusable": unbound_or_unusable,
        "missions": len(bound),
        "outcomes": outcomes,
        "unattended_rate": _rate(outcomes["successful"], denominator),
    }


def _utc_datetime(value: datetime | None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def _brain_window_nodes(
    graph: Graph, node_type: str, cutoff: datetime, current: datetime,
) -> list:
    selected = []
    for node in graph.iter_type(node_type):
        observed = parse_timestamp(node.created_at)
        if observed is not None and cutoff <= observed <= current:
            selected.append(node)
    return selected


def _brain_events_of_kind(events: list, kind: str) -> list:
    return [node for node in events if node.payload.get("kind") == kind]


def brain_rope_summary(
    graph: Graph, mission_rows: Sequence[Mapping] = (), *,
    now: datetime | None = None,
) -> dict:
    """Trailing-seven-day Brain trust and effect ledger from graph facts."""
    current = _utc_datetime(now)
    cutoff = current - timedelta(days=7)
    events = _brain_window_nodes(graph, "Event", cutoff, current)
    decisions = _brain_window_nodes(graph, "Decision", cutoff, current)
    answers = _brain_window_nodes(graph, "Answer", cutoff, current)
    action_events = _brain_events_of_kind(events, "operator_brain.action")
    decision_events = _brain_events_of_kind(events, "operator_brain.decision")
    grades = brain_trust.weekly_grades(graph, now=current)
    grade_counts = {
        "keep": sum(row["verdict"] == "keep" for row in grades),
        "reject": sum(row["verdict"] == "reject" for row in grades),
    }
    from .brain_canary import latest_summary as latest_canary_summary
    return {
        "window_days": 7,
        "window_started_at": cutoff.isoformat().replace("+00:00", "Z"),
        "generated_at": current.isoformat().replace("+00:00", "Z"),
        "actions": _brain_action_ledger(decision_events, action_events),
        "ratifications": _brain_ratifications(graph, decisions),
        "trust": _brain_trust_rows(graph, decisions),
        "grades": {**grade_counts, "total": len(grades), "details": grades},
        "owner_touches": _brain_owner_touches(graph, answers),
        "violations": _brain_violations(
            graph, events, decision_events, action_events),
        "brain_driven_missions": _brain_driven_missions_summary(
            graph, mission_rows, action_events),
        "eval": _latest_brain_eval(graph),
        "canary": latest_canary_summary(graph),
    }


def _interruptions_window_dates(current: datetime) -> list[str]:
    """Fourteen consecutive UTC calendar dates, oldest first, ending today."""
    end = current.date()
    return [(end - timedelta(days=offset)).isoformat()
            for offset in range(_INTERRUPTIONS_WINDOW_DAYS - 1, -1, -1)]


def _interruption_counts() -> dict:
    return {
        "blocked_episodes": 0, "needs_you_episodes": 0,
        "blocked_provider_sends": 0, "needs_you_provider_sends": 0,
        "provider_sends": 0, "delivery_failures": 0,
        "unclassified_successes": 0,
    }


def _interruption_send_episodes(
    graph: Graph, receipt: Node,
) -> list[tuple[str, str | None, str | None]]:
    """One (episode_id, tier, phase) per member of a successful send.

    ``episode_id`` is the durable Decision id underlying the send — stable
    across repeated retries of the same interruption. ``tier``/``phase`` are
    ``None`` when the Decision cannot be durably resolved from the Receipt's
    own graph lineage; the caller reports that as an unclassified legacy
    success rather than guessing a tier or phase from titles or timing.
    """
    effect = receipt.payload.get("effect")
    if effect == EFFECT_DECISION_NOTIFICATION:
        decision_id = receipt.payload.get("decision")
        if not isinstance(decision_id, str) or not decision_id:
            return [(receipt.id, None, None)]
        decision = graph.get(decision_id)
        if decision is None or decision.type != "Decision":
            return [(decision_id, None, None)]
        return [(decision_id, notification_tier_for_decision(decision),
                 "immediate")]
    if effect == EFFECT_APPROVAL_BATCH:
        members = receipt.payload.get("members")
        if not isinstance(members, list) or not members:
            return [(receipt.id, None, None)]
        episodes: list[tuple[str, str | None, str | None]] = []
        for member in members:
            decision_id = (member.get("decision")
                           if isinstance(member, Mapping) else None)
            if not isinstance(decision_id, str) or not decision_id:
                episodes.append((f"{receipt.id}:unknown", None, None))
                continue
            decision = graph.get(decision_id)
            if decision is None or decision.type != "Decision":
                episodes.append((decision_id, None, None))
                continue
            episodes.append(
                (decision_id, notification_tier_for_decision(decision),
                 "batch"))
        return episodes
    return []


def interruptions_summary(graph: Graph, *, now: datetime | None = None) -> dict:
    """Advisory 14-UTC-day interruption projection, derived purely from
    append-only notification Receipts (never notification creation, paging
    policy, or push behavior — this is a read-side report of what already
    happened).

    Every successful ``notification``/``approval_batch`` Receipt whose
    Decision durably resolves (a live ``receipt_of``-linked Decision node)
    contributes to a BLOCKED or NEEDS-YOU episode, keyed by the Decision id
    and bucketed by the UTC day of its earliest successful send within the
    window. Repeated successful sends of the same episode never inflate the
    episode count — they only raise its provider-send tally. A definite
    delivery failure (``ok is False`` — never the ambiguous ``None`` tri-
    state) is counted separately and never as a successful episode. A
    successful send this projection cannot durably classify counts as a
    legacy unclassified success instead of being guessed into a tier,
    phase, or episode.
    """
    current = _utc_datetime(now)
    dates = _interruptions_window_dates(current)
    day_index = {date: index for index, date in enumerate(dates)}
    earliest = datetime.fromisoformat(f"{dates[0]}T00:00:00+00:00")
    days = [_interruption_counts() for _ in dates]
    totals = _interruption_counts()
    by_phase: dict[str, dict] = {}
    episode_first_seen: dict[str, str] = {}

    candidates = [
        node for node in graph.iter_type("Receipt", newest_first=False)
        if node.payload.get("effect") in (
            EFFECT_DECISION_NOTIFICATION, EFFECT_APPROVAL_BATCH)
    ]
    for receipt in candidates:
        observed = parse_timestamp(receipt.created_at)
        if observed is None or observed < earliest:
            continue
        date = _utc_day_string(observed)
        index = day_index.get(date)
        if index is None:
            continue
        bucket = days[index]
        ok = receipt.payload.get("ok")
        if ok is False:
            bucket["delivery_failures"] += 1
            totals["delivery_failures"] += 1
            continue
        if ok is not True:
            continue  # pending/ambiguous: not yet a definite outcome
        for episode_id, tier, phase in _interruption_send_episodes(
                graph, receipt):
            if phase is None or tier not in (TIER_BLOCKED, TIER_NEEDS_YOU):
                bucket["unclassified_successes"] += 1
                totals["unclassified_successes"] += 1
                continue
            tier_key = ("blocked" if tier == TIER_BLOCKED else "needs_you")
            bucket[f"{tier_key}_provider_sends"] += 1
            bucket["provider_sends"] += 1
            totals[f"{tier_key}_provider_sends"] += 1
            totals["provider_sends"] += 1
            phase_bucket = by_phase.setdefault(phase, _interruption_counts())
            phase_bucket[f"{tier_key}_provider_sends"] += 1
            phase_bucket["provider_sends"] += 1
            if episode_id not in episode_first_seen:
                episode_first_seen[episode_id] = date
                episode_key = f"{tier_key}_episodes"
                bucket[episode_key] += 1
                totals[episode_key] += 1
                phase_bucket[episode_key] += 1

    def sends_per_episode(sends: int, episodes: int) -> float | None:
        return round(sends / episodes, 2) if episodes else None

    day_rows = []
    for date, bucket in zip(dates, days):
        day_rows.append({
            "date": date,
            "blocked_reference": _INTERRUPTIONS_BLOCKED_REFERENCE_PER_DAY,
            **bucket,
        })
    totals["blocked_reference_per_day"] = (
        _INTERRUPTIONS_BLOCKED_REFERENCE_PER_DAY)
    totals["blocked_reference_window"] = (
        _INTERRUPTIONS_BLOCKED_REFERENCE_PER_DAY * _INTERRUPTIONS_WINDOW_DAYS)
    totals["sends_per_episode"] = {
        "blocked": sends_per_episode(
            totals["blocked_provider_sends"], totals["blocked_episodes"]),
        "needs_you": sends_per_episode(
            totals["needs_you_provider_sends"], totals["needs_you_episodes"]),
        "overall": sends_per_episode(
            totals["provider_sends"],
            totals["blocked_episodes"] + totals["needs_you_episodes"]),
    }
    empty = not any((
        totals["blocked_episodes"], totals["needs_you_episodes"],
        totals["delivery_failures"], totals["unclassified_successes"]))
    return {
        "window_days": _INTERRUPTIONS_WINDOW_DAYS,
        "start_date": dates[0],
        "end_date": dates[-1],
        "generated_at": current.isoformat().replace("+00:00", "Z"),
        "empty": empty,
        "days": day_rows,
        "totals": totals,
        "by_phase": {phase: by_phase[phase] for phase in sorted(by_phase)},
    }


def _utc_day_string(value: datetime) -> str:
    return value.astimezone(timezone.utc).date().isoformat()


# Routing measurement — trailing 14-UTC-day panel over the same recorded
# routing evidence ``build_routing_ledger`` already scores: no new node
# types, no routing-policy changes, no writes. A mission's ``winning_rule``
# comes from ``mission_routing_view`` (the authoritative M2/M3 read
# projection); a per-run cost basis reuses ``_scoreboard_usage`` exactly as
# ``_accumulate_cost`` does, so this panel can never disagree with the
# engine cost block over the same evidence.
_ROUTING_MEASUREMENT_WINDOW_DAYS = 14
_ROUTING_NAMED_RULES = (
    "owner-directive", "qualified-ledger", "mission-class-policy",
    "deterministic-fallback",
)
_ROUTING_UNRECORDED_RULE = "unrecorded"
_COST_BASIS_BUCKETS = ("reported", "imputed", "token_only", "none")


def _routing_measurement_window_start(current: datetime) -> datetime:
    """UTC midnight cutoff of the trailing 14-day window, inclusive of today."""
    end_date = current.date()
    start_date = end_date - timedelta(days=_ROUTING_MEASUREMENT_WINDOW_DAYS - 1)
    return datetime.fromisoformat(f"{start_date.isoformat()}T00:00:00+00:00")


def _cost_basis_bucket(projection: Mapping | None) -> str:
    """Map a cost projection onto the panel's four truthful coverage buckets."""
    basis = projection.get("basis") if projection else None
    if basis == "reported":
        return "reported"
    if basis == "imputed_split":
        return "imputed"
    if basis == "imputed_blended":
        return "token_only"
    return "none"  # no usage event, or no price could be projected


def _routing_ledger_qualification(rows: Sequence[Mapping]) -> dict:
    cells_with_missions = qualified = 0
    rejections: dict[str, int] = {}
    for row in rows:
        if row["sample_counts"]["missions"] == 0:
            continue
        cells_with_missions += 1
        reason = routing_qualification_rejection(row)
        if reason is None:
            qualified += 1
        else:
            rejections[reason] = rejections.get(reason, 0) + 1
    return {
        "cells_with_missions": cells_with_missions,
        "qualified_cells": qualified,
        "qualification_coverage": _rate(qualified, cells_with_missions),
        "rejections_by_reason": {reason: rejections[reason]
                                 for reason in sorted(rejections)},
    }


def routing_measurement_summary(
    graph: Graph, mission_rows: Sequence[Mapping], *,
    state_bucket: Callable[[str, MissionBundle], str],
    classify_failure: Callable[[Mapping, MissionBundle, str], str | None],
    review_is_infrastructure: Callable[[Mapping], bool],
    now: datetime | None = None,
) -> dict:
    """Trailing-14-UTC-day routing measurement panel.

    Mission share by engine, winning-rule distribution, routing-ledger
    qualification coverage (with rejection reasons), and cost-basis coverage
    by engine — every value derived from missions whose Mission node was
    created within the window. Every rate is ``None``, never fabricated,
    when its denominator is zero.
    """
    current = _utc_datetime(now)
    window_start = _routing_measurement_window_start(current)
    receipts = all_receipts_by_run(graph)
    windowed_rows: list[Mapping] = []
    engine_counts: dict[str, int] = {}
    rule_counts: dict[str, int] = {}
    cost_counts: dict[str, dict[str, int]] = {}
    total = 0
    for row in sorted(mission_rows, key=lambda item: str(item.get("mission_id") or "")):
        try:
            bundle = collect_mission_bundle(
                graph, str(row.get("mission_id")), receipts_by_run=receipts)
        except GraphError:
            continue
        created = parse_timestamp(bundle.mission.created_at)
        if created is None or created < window_start or created > current:
            continue
        windowed_rows.append(row)
        total += 1
        engine = _engine_of(bundle)
        engine_counts[engine] = engine_counts.get(engine, 0) + 1
        rule = mission_routing_view(bundle.mission.payload).get("winning_rule")
        rule_key = (rule if rule in _ROUTING_NAMED_RULES
                   else _ROUTING_UNRECORDED_RULE if rule is None else str(rule))
        rule_counts[rule_key] = rule_counts.get(rule_key, 0) + 1
        engine_cost = cost_counts.setdefault(
            engine, {key: 0 for key in _COST_BASIS_BUCKETS})
        for run_bundle in bundle.runs:
            if run_bundle.run.payload.get("prepared_candidate"):
                continue
            usage = run_bundle.usage_event
            if usage is None:
                engine_cost["none"] += 1
                continue
            _observation, projection = _scoreboard_usage(
                usage.payload, engine=engine, created_at=usage.created_at)
            engine_cost[_cost_basis_bucket(projection)] += 1

    ledger = build_routing_ledger(
        _NormalizedUsageGraph(graph), windowed_rows, state_bucket=state_bucket,
        classify_failure=classify_failure,
        review_is_infrastructure=review_is_infrastructure)

    return {
        "window_days": _ROUTING_MEASUREMENT_WINDOW_DAYS,
        "window_started_at": window_start.isoformat().replace("+00:00", "Z"),
        "generated_at": current.isoformat().replace("+00:00", "Z"),
        "missions": {
            "total": total,
            "by_engine": {
                engine: {"missions": engine_counts[engine],
                         "share": _rate(engine_counts[engine], total)}
                for engine in sorted(engine_counts)
            },
        },
        "winning_rule": {
            "total": total,
            "by_rule": {
                rule: {"count": rule_counts.get(rule, 0),
                       "share": _rate(rule_counts.get(rule, 0), total)}
                for rule in sorted(set(_ROUTING_NAMED_RULES) | set(rule_counts))
            },
        },
        "ledger_qualification": _routing_ledger_qualification(ledger["rows"]),
        "cost_basis": {
            engine: {
                "total": sum(cost_counts[engine].values()),
                **{key: cost_counts[engine][key] for key in _COST_BASIS_BUCKETS},
                **{f"{key}_coverage": _rate(cost_counts[engine][key],
                                            sum(cost_counts[engine].values()))
                   for key in _COST_BASIS_BUCKETS},
            }
            for engine in sorted(cost_counts)
        },
    }


# Settlement buckets that count toward the advisory slop panel. Active work
# is excluded so in-flight noise never looks like engine-level trend.
_SLOP_SETTLED_BUCKETS = frozenset({
    "merged", "draft_ready", "failed", "cancelled", "recovery_required",
})
# Exact Evidence block keys written by the verification completion path.
SLOP_DELTA_KEYS = frozenset({
    "erosion_delta", "verbosity_delta", "high_cc_delta",
    "flags_by_rule", "slopcheck_version",
})


def is_slop_delta_block(value: object) -> bool:
    """True when ``value`` is a complete non-degraded slop delta block."""
    if not isinstance(value, Mapping) or value.get("degraded"):
        return False
    if set(value) < SLOP_DELTA_KEYS:
        return False
    if not isinstance(value.get("flags_by_rule"), Mapping):
        return False
    version = value.get("slopcheck_version")
    if not isinstance(version, str) or not version:
        return False
    for key in ("erosion_delta", "verbosity_delta"):
        number = value.get(key)
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            return False
    high_cc = value.get("high_cc_delta")
    if isinstance(high_cc, bool) or not isinstance(high_cc, int):
        return False
    flags = value["flags_by_rule"]
    if any(not isinstance(rule, str)
           or isinstance(count, bool) or not isinstance(count, int)
           for rule, count in flags.items()):
        return False
    return True


def finalize_slop_deltas(accumulator: Mapping[str, Mapping]) -> dict:
    """Collapse per-engine accumulation into the advisory scoreboard panel.

    Mirrors ``shadow_review_summary``: always present, ``binding`` is False,
    rates/means are null when their denominator is empty, and engines with
    no samples are omitted (absent-safe — consumers use ``.get``).
    """
    engines: dict[str, dict] = {}
    version_votes: dict[str, int] = {}
    total_missions = total_samples = total_degraded = 0
    for engine in sorted(accumulator):
        raw = accumulator[engine]
        samples = list(raw.get("samples") or [])
        degraded = int(raw.get("degraded") or 0)
        mission_ids = set(raw.get("missions") or ())
        total_degraded += degraded
        if not samples and not degraded:
            continue
        total_missions += len(mission_ids)
        total_samples += len(samples)
        engine_versions: dict[str, int] = {}
        for version in raw.get("versions") or ():
            if isinstance(version, str) and version:
                engine_versions[version] = engine_versions.get(version, 0) + 1
                version_votes[version] = version_votes.get(version, 0) + 1
        flags: dict[str, int] = {}
        for sample in samples:
            for rule, count in (sample.get("flags_by_rule") or {}).items():
                flags[str(rule)] = flags.get(str(rule), 0) + int(count)
        n = len(samples)
        engines[engine] = {
            "missions": len(mission_ids),
            "samples": n,
            "degraded": degraded,
            "mean_erosion_delta": (
                round(statistics.fmean(s["erosion_delta"] for s in samples), 4)
                if n else None),
            "mean_verbosity_delta": (
                round(statistics.fmean(s["verbosity_delta"] for s in samples), 4)
                if n else None),
            "mean_high_cc_delta": (
                round(statistics.fmean(s["high_cc_delta"] for s in samples), 4)
                if n else None),
            "flags_by_rule": {
                rule: flags[rule] for rule in sorted(flags)},
            "slopcheck_version": (
                sorted(engine_versions,
                       key=lambda v: (-engine_versions[v], v))[0]
                if engine_versions else None),
        }
    panel_version = None
    if version_votes:
        panel_version = sorted(
            version_votes, key=lambda v: (-version_votes[v], v))[0]
    return {
        "binding": False,
        "slopcheck_version": panel_version,
        "missions": total_missions,
        "samples": total_samples,
        "degraded": total_degraded,
        "engines": engines,
    }


def _accumulate_slop_deltas(
    accumulator: dict, engine: str, bundle: MissionBundle, bucket: str,
) -> None:
    """Collect advisory slop blocks from settled missions only."""
    if bucket not in _SLOP_SETTLED_BUCKETS:
        return
    for run_bundle in bundle.runs:
        for evidence in run_bundle.evidence:
            block = evidence.payload.get("slop_deltas")
            if not isinstance(block, Mapping):
                continue  # missing block: tolerate silently
            entry = accumulator.setdefault(engine, {
                "missions": set(),
                "samples": [],
                "degraded": 0,
                "versions": set(),
            })
            entry["missions"].add(bundle.mission.id)
            if block.get("degraded"):
                entry["degraded"] += 1
                continue
            if not is_slop_delta_block(block):
                # Malformed non-degraded shape — treat as degraded for safety.
                entry["degraded"] += 1
                continue
            entry["samples"].append({
                "erosion_delta": float(block["erosion_delta"]),
                "verbosity_delta": float(block["verbosity_delta"]),
                "high_cc_delta": int(block["high_cc_delta"]),
                "flags_by_rule": {
                    str(rule): int(count)
                    for rule, count in block["flags_by_rule"].items()
                },
            })
            entry["versions"].add(str(block["slopcheck_version"]))


def reviewer_calibration_summary(graph: Graph | None = None) -> dict:
    """Reviewer-calibration harness — one strict corpus + one digest-bound bundle.

    Pure advisory projection wired to the shared calibration projection.
    Loads the versioned seed corpus via the strict loader and pairs it
    with an empty prediction bundle (no stub, no provider) so the scoreboard
    panel is always present but visibly unready when evidence is missing.
    Reports the same binding digests and readiness reasons as the CLI.
    """
    corpus_path = Path(__file__).with_name("reviewer_calibration_cases.json")
    try:
        from .calibration import load_production_corpus, reviewer_calibration_projection, default_reviewer_config, build_replay_request
        from .ids import content_digest as _cd
        corpus_result = load_production_corpus(corpus_path)
    except Exception:
        # Corpus absent or invalid — advisory unready panel with null metrics
        try:
            import json as _json
            data = _json.loads(corpus_path.read_text(encoding="utf-8")) if corpus_path.exists() else {}
            corpus_version = data.get("version") if isinstance(data, dict) and isinstance(data.get("version"), str) else None
        except Exception:
            corpus_version = None
        return {
            "binding": False,
            "advisory": True,
            "calibration_version": "1",
            "corpus_version": corpus_version,
            "corpus_digest": corpus_version,
            "reviewer_config_version": None,
            "reviewer_config_digest": None,
            "corpus_cases": 0,
            "total_cases": 0,
            "adjudicated_cases": 0,
            "pending_cases": 0,
            "needs_adjudication": 0,
            "train_cases": 0,
            "held_out_cases": 0,
            "precision": None,
            "recall": None,
            "block_precision": None,
            "block_recall": None,
            "approve_precision": None,
            "approve_recall": None,
            "accuracy": None,
            "disagreement": 0,
            "disagreement_rate": None,
            "severity_weighted_precision": None,
            "severity_weighted_recall": None,
            "stability": None,
            "attention_tokens": 0,
            "cost_usd": 0.0,
            "by_category": {},
            "by_risk_tier": {},
            "by_split": {},
            "represented_categories": [],
            "missing_categories": sorted(__import__("agentos.calibration", fromlist=["CATEGORIES"]).CATEGORIES) if True else [],
            "represented_risk_tiers": [],
            "missing_risk_tiers": ["low", "high"],
            "exclusions": 0,
            "conflicts": 0,
            "exclusions_by_reason": {},
            "conflicts_by_reason": {},
            "coverage": None,
            "readiness": {"ready": False, "reasons": ["empty_corpus"]},
            "ready": False,
            "reasons": ["empty_corpus"],
            "promotion_ready": False,
        }
    # Build empty prediction bundle without fabricating hidden labels
    try:
        rc = default_reviewer_config()
        request_digests = {str(c.get("id")): build_replay_request(c, rc)["request_digest"] for c in corpus_result.get("cases", [])}
        bundle = {
            "corpus_version": corpus_result["version"],
            "reviewer_config": rc,
            "reviewer_config_version": _cd(rc),
            "request_digests": request_digests,
            "predictions": {},
            "repeat": 1,
        }
        report = reviewer_calibration_projection(corpus_result, bundle)
        # Scoreboard-facing shape mirrors the projection but keeps legacy keys
        return {
            "binding": False,
            "advisory": True,
            "calibration_version": report.get("calibration_version") or "1",
            "corpus_version": report.get("corpus_version"),
            "corpus_digest": report.get("corpus_digest"),
            "reviewer_config_version": report.get("reviewer_config_version"),
            "reviewer_config_digest": report.get("reviewer_config_digest"),
            "corpus_cases": report.get("total_cases", 0),
            "total_cases": report.get("total_cases", 0),
            "adjudicated_cases": report.get("adjudicated_cases", 0),
            "pending_cases": report.get("pending_cases", 0),
            "needs_adjudication": report.get("needs_adjudication", 0),
            "train_cases": report.get("train_cases", 0),
            "held_out_cases": report.get("held_out_cases", 0),
            "precision": report.get("precision"),
            "recall": report.get("recall"),
            "block_precision": report.get("block_precision"),
            "block_recall": report.get("block_recall"),
            "approve_precision": report.get("approve_precision"),
            "approve_recall": report.get("approve_recall"),
            "accuracy": report.get("accuracy"),
            "disagreement": report.get("disagreement", 0),
            "disagreement_rate": report.get("disagreement_rate"),
            "severity_weighted_precision": report.get("severity_weighted_precision"),
            "severity_weighted_recall": report.get("severity_weighted_recall"),
            "stability": report.get("stability"),
            "attention_tokens": report.get("attention_tokens", 0),
            "cost_usd": report.get("cost_usd", 0.0),
            "by_category": report.get("by_category", {}),
            "by_risk_tier": report.get("by_risk_tier", {}),
            "by_split": report.get("by_split", {}),
            "represented_categories": report.get("represented_categories", []),
            "missing_categories": report.get("missing_categories", []),
            "represented_risk_tiers": report.get("represented_risk_tiers", []),
            "missing_risk_tiers": report.get("missing_risk_tiers", []),
            "exclusions": report.get("exclusions", 0),
            "conflicts": report.get("conflicts", 0),
            "exclusions_by_reason": report.get("exclusions_by_reason", {}),
            "conflicts_by_reason": report.get("conflicts_by_reason", {}),
            "coverage": report.get("coverage"),
            "readiness": report.get("readiness"),
            "ready": report.get("ready", False),
            "reasons": report.get("reasons", []),
            "promotion_ready": report.get("promotion_ready", False),
        }
    except Exception:
        # Fallback unready panel preserving corpus digest
        return {
            "binding": False,
            "advisory": True,
            "calibration_version": "1",
            "corpus_version": corpus_result.get("version"),
            "corpus_digest": corpus_result.get("version"),
            "corpus_cases": len(corpus_result.get("cases", [])),
            "total_cases": len(corpus_result.get("cases", [])),
            "adjudicated_cases": 0,
            "pending_cases": 0,
            "needs_adjudication": 0,
            "train_cases": 0,
            "held_out_cases": 0,
            "precision": None,
            "recall": None,
            "block_precision": None,
            "block_recall": None,
            "approve_precision": None,
            "approve_recall": None,
            "accuracy": None,
            "disagreement": 0,
            "disagreement_rate": None,
            "severity_weighted_precision": None,
            "severity_weighted_recall": None,
            "stability": None,
            "attention_tokens": 0,
            "cost_usd": 0.0,
            "by_category": {},
            "by_risk_tier": {},
            "by_split": {},
            "represented_categories": [],
            "missing_categories": [],
            "represented_risk_tiers": [],
            "missing_risk_tiers": [],
            "exclusions": 0,
            "conflicts": 0,
            "exclusions_by_reason": {},
            "conflicts_by_reason": {},
            "coverage": None,
            "readiness": {"ready": False, "reasons": ["unavailable"]},
            "ready": False,
            "reasons": ["unavailable"],
            "promotion_ready": False,
        }


def shadow_review_summary(graph: Graph) -> dict:
    """Precision of the retired shadow reviewer against binding outcomes.

    The live shadow-review machinery is retired — no code path produces a new
    shadow Review or promotion Decision. This reads history only: the scored
    candidate is the terminal (most recently retired) entry in
    ``review.retired_shadow_candidates``, and every already-recorded shadow
    Review naming that model is scored exactly as before. Each shadow Review
    carries the binding review's id and verdict, so pairing needs no
    traversal: a shadow verdict is comparable exactly when its own run's
    binding verdict was recorded alongside it. Rates are null — never 0 —
    when their denominator is empty, so "no data yet" can never read as
    "perfect agreement" or "never disagreed".
    """
    retired_candidates = (load_routing_policy().get("review") or {}).get(
        "retired_shadow_candidates", [])
    if not isinstance(retired_candidates, list):
        retired_candidates = []
    terminal_candidate = retired_candidates[-1] if retired_candidates else {}
    candidate_model = terminal_candidate.get("model")
    missions: set[str] = set()
    verdicts = paired = agreements = 0
    shadow_blocked_binding_approved = shadow_approved_binding_blocked = 0
    reviewer_engine = None
    for node in graph.iter_type(
        "Review",  newest_first=False,
    ):
        payload = node.payload
        if (not is_shadow_review(payload)
                or payload.get("reviewer_model") != candidate_model):
            continue
        verdicts += 1
        if reviewer_engine is None:
            reviewer_engine = payload.get("reviewer_engine")
        mission_id = node.provenance.get("mission")
        if isinstance(mission_id, str) and mission_id:
            missions.add(mission_id)
        binding_approve = payload.get("binding_approve")
        if not isinstance(binding_approve, bool):
            continue  # no binding verdict recorded alongside: not comparable
        paired += 1
        shadow_approve = bool(payload.get("approve"))
        if shadow_approve == binding_approve:
            agreements += 1
        elif binding_approve:
            shadow_blocked_binding_approved += 1
        else:
            shadow_approved_binding_blocked += 1
    return {
        "binding": False,
        "reviewer_engine": reviewer_engine,
        "reviewer_model": candidate_model,
        "retired_shadow_candidates": retired_candidates,
        "missions": len(missions),
        "verdicts": verdicts,
        "paired_comparisons": paired,
        "agreements": agreements,
        "agreement_rate": _rate(agreements, paired),
        "disagreements": paired - agreements,
        "disagreement_rate": _rate(paired - agreements, paired),
        "shadow_blocked_binding_approved": shadow_blocked_binding_approved,
        "shadow_approved_binding_blocked": shadow_approved_binding_blocked,
        # The audition itself is retired: no threshold is ever due again.
        "promotion_after_missions": 0,
        "missions_remaining": 0,
        "promotion_due": False,
    }


def _empty_mission_counts() -> dict:
    return {"missions": 0, "merged": 0, "draft_ready": 0, "failed": 0,
            "cancelled": 0, "recovery_required": 0, "active": 0, "other": 0,
            "infra_failures": 0, "mission_failures": 0,
            "infra_failure_rate": None, "mission_failure_rate": None,
            "unattended_rate": None}


def _empty_engine_stats() -> dict:
    return {
        "missions": {"total": 0, "attempted": 0, "merged": 0, "draft_ready": 0,
                     "failed": 0, "cancelled": 0, "recovery_required": 0,
                     "active": 0, "other": 0, "infra_failures": 0,
                     "mission_failures": 0, "infra_failure_rate": None,
                     "mission_failure_rate": None, "unattended_rate": None},
        "runs": {"total": 0, "fix_runs": 0, "fix_rate": None,
                 "missions_with_fix_runs": 0, "succeeded_after_fix": 0,
                 "success_after_fix_rate": None,
                 "continuation_grants": 0,
                 "continuation_outcomes": {"delivered": 0,
                                             "re_blocked": 0,
                                             "pending": 0}},
        "verification": {"evidence_count": 0, "passed": 0, "pass_rate": None},
        "review": {"received": 0, "approved": 0, "blocked": 0,
                   "block_rate": None, "fallback_count": 0, "infra_verdicts": 0},
        "approval_latency_seconds": {"count": 0, "mean": None, "p50": None,
                                     "max": None, "_samples": []},
        "cost": {"observed_tokens": 0, "observed_cost_usd": 0.0,
                 "reported_cost_usd": 0.0, "imputed_cost_usd": 0.0,
                 "unknown_token_records": 0, "unknown_cost_records": 0,
                 "unpriced_count": 0,
                 "merged_count": 0, "cost_per_merged_pr_usd": None,
                 "cost_per_merged_pr_label": None,
                 "tokens_per_merged_pr": None, "basis": None,
                 "_bases": set(), "_rate_versions": set(), "_blend_ratios": set()},
    }


def _engine_of(bundle: MissionBundle) -> str:
    engine = bundle.mission.payload.get("engine")
    if isinstance(engine, str) and engine.strip():
        return engine.strip()
    return "unknown"


def _mission_completion_certificate(
    graph: Graph, bundle: MissionBundle, state: str,
    settlements: MissionSettlementProjection,
) -> Mapping | None:
    """Read the shared certificate without making scoreboard-owned truth."""
    try:
        from .outcome import completion_certificate
        return completion_certificate(
            graph, bundle, mission_state=state,
            settlement_projection=settlements)
    except Exception:
        criteria = bundle.mission.payload.get("success_criteria")
        return {
            "applicable": isinstance(criteria, list) and bool(criteria),
            "complete": False,
        }


def _state_bucket(
    state: str, settlement: MissionSettlement, *, certificate: Mapping | None = None,
) -> str:
    """Bucket a shared settlement, retaining the internal callback contract."""
    if state == "MERGED" or settlement.merged:
        if not certificate_complete(certificate, legacy=True):
            return "other"
        return "merged"
    if state == "DRAFT_READY":
        if not certificate_complete(certificate, legacy=True):
            return "other"
        return "draft_ready"
    if state == "FAILED":
        return "failed"
    if state == "CANCELLED":
        return "cancelled"
    if state == "RECOVERY_REQUIRED":
        return "recovery_required"
    if state in _ACTIVE_STATES:
        return "active"
    return "other"


def _classify_failure(
    row: Mapping, bundle: MissionBundle, bucket: str,
) -> str | None:
    """Classify the operationally referenced terminal attempt in two phases."""
    if bucket not in _TERMINAL_FAILURE_BUCKETS:
        return None
    current_run_id = row.get("run_id")
    terminal_runs = [run for run in bundle.runs
                     if run.run.id == current_run_id]
    for run_bundle in terminal_runs:
        # PHASE 1: exhaust every infrastructure source.  Nothing in this phase
        # may branch around another source because mixed terminal evidence is
        # deliberately infrastructure-precedent and collection-order agnostic.
        run_payload = run_bundle.run.payload
        if (_infra_code(run_payload.get("status"))
                or _infra_code(run_payload.get("code"))
                or _infra_code(run_payload.get("error_code"))):
            return "infra"
        for event in run_bundle.events:
            payload = event.payload
            status = str(payload.get("status") or "").lower()
            if (status in _INFRA_STATUS_CODES
                    or _infra_code(status)
                    or _infra_code(payload.get("code"))
                    or _infra_code(payload.get("error_code"))):
                return "infra"
        if any(_infra_code(row.get(field)) for field in (
                "failure_code", "error_code", "status_code",
                "blocked_reason")):
            return "infra"
        # Shadow verdicts are observational and never terminal evidence.
        scored_reviews = [review for review in run_bundle.reviews
                          if not is_shadow_review(review.payload)]
        for review in scored_reviews:
            payload = review.payload
            if _review_is_infrastructure(payload):
                return "infra"

        # PHASE 2: only after the complete infrastructure scan may substantive
        # terminal evidence identify a mission-caused failure.
        if any(not evidence.payload.get("passed")
               for evidence in run_bundle.evidence):
            return "mission"
        if any(not review.payload.get("approve")
               and (review.payload.get("drift_reasons")
                    or (review.payload.get("reviewer_engine")
                        and review.payload.get("blockers")))
               for review in scored_reviews):
            return "mission"
        if any(event.payload.get("kind") in {
                   "fix.exhausted", "overseer.hard_violation"}
               for event in run_bundle.events):
            return "mission"
        if str(row.get("blocked_reason") or "").lower().startswith(
                "uncommitted work violates bounds:"):
            return "mission"
        return None
    # Before a Run exists, the current operational failure is the only causal
    # record available. Never use it to override an authoritative terminal run.
    if current_run_id is None and _infra_code(row.get("blocked_reason")):
        return "infra"
    return None


def _infra_code(value: object) -> bool:
    """Recognize structured failure codes, never incidental prose."""
    text = str(value or "").strip().lower()
    return any(text == marker or text.endswith(f".{marker}")
               or text.endswith(f":{marker}") for marker in _INFRA_CODES)


def _review_is_infrastructure(payload: Mapping) -> bool:
    """Apply the scoreboard's structured infrastructure test to one review."""
    fields = (
        "status", "code", "error_code", "transport_error",
        "provider_error", "authentication_error", "auth_error",
    )
    blockers = payload.get("blockers") or []
    fallback = payload.get("fallback_from") or []
    return (any(_infra_code(payload.get(field)) for field in fields)
            or (not payload.get("reviewer_engine")
                and any(_infra_code(item) for item in blockers))
            or any(isinstance(item, Mapping)
                   and any(_infra_code(item.get(field)) for field in fields)
                   for item in fallback))


def _planning_infrastructure_failures(graph: Graph) -> list[str]:
    """Return engines for every recorded infrastructure-failed planning attempt."""
    from .storage.scoreboard_report import planning_failures
    return planning_failures(graph)


def _finalize_outcome_rates(counts: dict) -> None:
    successes = counts["merged"] + counts["draft_ready"]
    mission_outcomes = successes + counts["mission_failures"]
    classified_outcomes = mission_outcomes + counts["infra_failures"]
    counts["unattended_rate"] = _rate(successes, mission_outcomes)
    counts["mission_failure_rate"] = _rate(
        counts["mission_failures"], classified_outcomes)
    counts["infra_failure_rate"] = _rate(
        counts["infra_failures"], classified_outcomes)


def _accumulate_runs(stats: dict, bundle: MissionBundle, bucket: str) -> None:
    runs = stats["runs"]
    verification = stats["verification"]
    fix_here = 0
    for run_bundle in bundle.runs:
        if not run_bundle.run.payload.get("prepared_candidate"):
            runs["total"] += 1
            if run_bundle.run.payload.get("fix_of"):
                runs["fix_runs"] += 1
                fix_here += 1
        for evidence in run_bundle.evidence:
            verification["evidence_count"] += 1
            if evidence.payload.get("passed"):
                verification["passed"] += 1
    if fix_here:
        runs["missions_with_fix_runs"] += 1
        if bucket in ("merged", "draft_ready"):
            runs["succeeded_after_fix"] += 1


def _accumulate_continuations(
    totals: dict, stats: dict, bundle: MissionBundle, bucket: str,
) -> None:
    grants = []
    reblocked = False
    for run_bundle in bundle.runs:
        for event in run_bundle.events:
            kind = event.payload.get("kind")
            if kind == "continuation.granted":
                grants.append(event)
            elif kind in {"continuation.decision_requested",
                          "continuation.replan_requested",
                          "continuation.parked"}:
                reblocked = True
    if not grants:
        return
    outcome = ("delivered" if bucket in {"merged", "draft_ready"}
               else "re_blocked" if reblocked or bucket in {
                   "failed", "recovery_required"} else "pending")
    for event in grants:
        totals["grants"] += 1
        grant = str(event.payload.get("grant") or "automatic")
        if grant in ("automatic", "human"):
            totals[grant] += 1
        totals["outcomes"][outcome] += 1
        stats["runs"]["continuation_grants"] += 1
        stats["runs"]["continuation_outcomes"][outcome] += 1


def _accumulate_reviews(
    stats: dict, reviewers: dict, bundle: MissionBundle,
) -> None:
    review_stats = stats["review"]
    for run_bundle in bundle.runs:
        for review in run_bundle.reviews:
            payload = review.payload
            if is_shadow_review(payload):
                continue  # non-binding: never counted as a reviewer's work
            approve = bool(payload.get("approve"))
            reviewer = payload.get("reviewer_engine")
            review_stats["received"] += 1
            review_stats["approved" if approve else "blocked"] += 1
            if payload.get("fallback_from"):
                review_stats["fallback_count"] += 1
            if (not approve and reviewer is None
                    and not payload.get("drift_reasons")):
                review_stats["infra_verdicts"] += 1
            name = reviewer if isinstance(reviewer, str) and reviewer else "none"
            by_reviewer = reviewers.setdefault(name, {
                "reviews": 0, "approved": 0, "blocked": 0,
                "block_rate": None, "fallback_count": 0,
            })
            by_reviewer["reviews"] += 1
            by_reviewer["approved" if approve else "blocked"] += 1
            if payload.get("fallback_from"):
                by_reviewer["fallback_count"] += 1


def _accumulate_latency(stats: dict, bundle: MissionBundle) -> None:
    pair = approval_decision(bundle)
    if pair is None or pair[1] is None:
        return
    decision, answer = pair
    asked = parse_timestamp(decision.created_at)
    answered = parse_timestamp(answer.created_at)
    if asked is None or answered is None:
        return
    seconds = (answered - asked).total_seconds()
    if seconds >= 0:
        stats["approval_latency_seconds"]["_samples"].append(seconds)


def _accumulate_cost(stats: dict, bundle: MissionBundle, bucket: str) -> None:
    cost = stats["cost"]
    for run_bundle in bundle.runs:
        if run_bundle.run.payload.get("prepared_candidate"):
            continue
        usage = run_bundle.usage_event
        if usage is None:
            _accumulate_usage_totals(
                cost, normalize_usage_observation({}), None)
            continue
        observation, projection = _scoreboard_usage(
            usage.payload, engine=_engine_of(bundle),
            created_at=usage.created_at)
        _accumulate_usage_totals(cost, observation, projection)
        if projection["cost_usd"] is not None:
            cost["_bases"].add(projection["basis"])
            if projection.get("rate_card_version"):
                cost["_rate_versions"].add(projection["rate_card_version"])
            if projection.get("blend_ratio"):
                cost["_blend_ratios"].add(projection["blend_ratio"])
    if bucket == "merged":
        cost["merged_count"] += 1


def _scoreboard_usage(
    payload: Mapping, *, engine: str, created_at: str,
) -> tuple[UsageObservation, dict]:
    """Return normalized observations plus separately labeled cost evidence."""
    observation = normalize_usage_observation(payload)
    if observation.cost_usd is not None:
        projection = {
            "cost_usd": observation.cost_usd,
            "reported_cost_usd": observation.cost_usd,
            "imputed_cost_usd": None,
            "basis": "reported",
            "rate_card_version": None,
            "blend_ratio": None,
        }
    else:
        sanitized = {**payload, "cost_usd": None}
        projection = project_run_cost(
            sanitized, engine=engine,
            recorded_at=usage_recorded_at(sanitized, created_at))
    return observation, projection


def _accumulate_usage_totals(
    stats: dict, observation: UsageObservation, projection: dict | None,
) -> None:
    if observation.tokens is None:
        stats["unknown_token_records"] += 1
    else:
        stats["observed_tokens"] += observation.tokens
    if observation.cost_usd is None:
        stats["unknown_cost_records"] += 1
    if projection is None or projection["cost_usd"] is None:
        stats["unpriced_count"] += 1
        return
    stats["observed_cost_usd"] += projection["cost_usd"]
    stats["reported_cost_usd"] += projection.get("reported_cost_usd") or 0
    stats["imputed_cost_usd"] += projection.get("imputed_cost_usd") or 0


def _repository_identity_for_root(root: str) -> str | None:
    """Verified repository identity for a checkout root, or ``None``.

    Mirrors ``_self_repo_slug``'s live-origin probe and bare-slug
    normalization (``github.com/`` prefix stripped) so callers compare on
    the same canonical form as this repository's own self-identity.
    """
    if not root:
        return None
    try:
        from .repo_identity import _origin_for_checkout, normalize_origin
        origin = _origin_for_checkout(root)
    except Exception:
        return None
    if not origin:
        return None
    normalized = normalize_origin(origin)
    if not normalized:
        return None
    if normalized.startswith("github.com/"):
        return normalized[len("github.com/"):]
    return normalized


def _repo_identity_from_repository(
    repository, root_identity: Callable[[str], str] | None = None,
) -> str:
    """Verified repository identity for a mission payload's ``repository``.

    Derived from the checkout root's live Git origin — never from the
    payload's unverified ``slug`` field or a root basename, either of which
    a forged or stale payload could use to impersonate another repository.
    """
    if not isinstance(repository, Mapping):
        return "unknown"
    root = repository.get("root")
    if not (isinstance(root, str) and root.strip()):
        return "unknown"
    return (root_identity or _root_identity)(root)


def _root_identity(root: str) -> str:
    """Verified origin identity for one checkout root, else its resolved path."""
    identity = _repository_identity_for_root(root)
    if identity:
        return identity
    try:
        return str(Path(root).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        return root


def _accumulate_execution_hosts(
    execution_hosts: dict, bundle: MissionBundle, mission_id: str,
) -> None:
    for run_bundle in bundle.runs:
        if run_bundle.run.payload.get("prepared_candidate"):
            continue
        recorded_host = run_bundle.run.payload.get("execution_host")
        assumed_local = not isinstance(recorded_host, str) or not recorded_host
        host = str(recorded_host) if not assumed_local else "local"
        host_stats = execution_hosts.setdefault(
            host, {"missions": set(), "runs": 0, "assumed_local_runs": 0})
        host_stats["missions"].add(mission_id)
        host_stats["runs"] += 1
        host_stats["assumed_local_runs"] += int(assumed_local)


def _accumulate_repo(
    repos: dict, bundle: MissionBundle, bucket: str, name: str,
) -> None:
    stats = repos.setdefault(name, {
        "missions": 0, "merged": 0, "draft_ready": 0, "failed": 0,
        "cancelled": 0, "observed_tokens": 0,
        "observed_cost_usd": 0.0, "reported_cost_usd": 0.0,
        "imputed_cost_usd": 0.0, "unknown_token_records": 0,
        "unknown_cost_records": 0, "unpriced_count": 0,
    })
    stats["missions"] += 1
    if bucket in stats:
        stats[bucket] += 1
    for run_bundle in bundle.runs:
        if run_bundle.run.payload.get("prepared_candidate"):
            continue
        usage = run_bundle.usage_event
        if usage is None:
            _accumulate_usage_totals(
                stats, normalize_usage_observation({}), None)
            continue
        observation, projection = _scoreboard_usage(
            usage.payload, engine=_engine_of(bundle),
            created_at=usage.created_at)
        _accumulate_usage_totals(stats, observation, projection)


def _accumulate_commands(
    commands: dict, bundle: MissionBundle, mission_id: str,
) -> None:
    for run_bundle in bundle.runs:
        for evidence in run_bundle.evidence:
            for observation in evidence.payload.get("observations") or []:
                if not isinstance(observation, Mapping):
                    continue
                argv = observation.get("argv")
                if not isinstance(argv, (list, tuple)) or not argv:
                    continue
                key = " ".join(str(part) for part in argv)
                entry = commands.setdefault(key, {
                    "command": key, "runs": 0, "failures": 0,
                    "durations": [], "failure_mission_ids": set(),
                })
                entry["runs"] += 1
                exit_code = observation.get("exit_code")
                failed = (observation.get("timed_out") is True
                          or (isinstance(exit_code, int) and exit_code != 0))
                if failed:
                    entry["failures"] += 1
                    entry["failure_mission_ids"].add(mission_id)
                duration = observation.get("duration_ms")
                if isinstance(duration, (int, float)) and not isinstance(
                        duration, bool):
                    entry["durations"].append(float(duration))


def _command_report(
    graph: Graph, rows_by_id: Mapping[str, Mapping],
    mission_dates: Mapping[str, str], receipts_by_run: Mapping, *, generated_at: str,
) -> dict:
    """Build the bounded, current-spec command view without changing totals."""
    now = parse_timestamp(generated_at)
    cutoff = now - timedelta(days=_COMMAND_WINDOW_DAYS) if now else None
    current_commands: dict[str, list[str]] = {}
    banned_commands: set[str] = set()
    eligible: list[tuple[object, str]] = []
    synthetic = _SyntheticLineage(graph)

    for mission_id, row in rows_by_id.items():
        # Cancelled Missions establish no current command source.
        if mission_id not in mission_dates or str(row.get("state") or "") == "CANCELLED":
            continue
        bundle = collect_mission_bundle(graph, mission_id, receipts_by_run=receipts_by_run)
        if synthetic.of(bundle):
            continue
        for argv in bundle.mission.payload.get("verification_commands") or []:
            if not isinstance(argv, (list, tuple)) or not argv:
                continue
            normalized = [str(part) for part in argv]
            key = " ".join(normalized)
            if _ACCEPTANCE_PROBE_PATH in key:
                continue
            current_commands.setdefault(key, normalized)
            if blocking_findings(preflight_verification([normalized])):
                banned_commands.add(key)
        created = parse_timestamp(bundle.mission.created_at)
        if created is not None and (cutoff is None or created >= cutoff):
            eligible.append((created, mission_id))

    eligible.sort(key=lambda item: (item[0], item[1]), reverse=True)
    selected = eligible[:_COMMAND_MISSION_LIMIT]
    commands: dict[str, dict] = {}
    for _, mission_id in selected:
        _accumulate_commands(commands, collect_mission_bundle(graph, mission_id, receipts_by_run=receipts_by_run), mission_id)

    rows = _flaky_commands(commands, frozenset(current_commands))
    flaky = [row for row in rows if row["command"] not in banned_commands]
    banned = [row for row in rows if row["command"] in banned_commands]
    created_values = [item[0] for item in selected]
    return {
        "command_window": {
            "trailing_days": _COMMAND_WINDOW_DAYS,
            "mission_limit": _COMMAND_MISSION_LIMIT,
            "mission_count": len(selected),
            "cutoff_at": cutoff.isoformat() if cutoff else None,
            "newest_mission_at": (max(created_values).isoformat()
                                  if created_values else None),
            "oldest_mission_at": (min(created_values).isoformat()
                                  if created_values else None),
        },
        "flaky_commands": flaky[:_FLAKY_LIMIT],
        "banned_fixed_commands": banned[:_FLAKY_LIMIT],
    }


class _SyntheticLineage:
    """Whether ``graph.lineage`` of a Mission holds a synthetic-tagged Idea.

    Lineage is the breadth-first set of nodes at most ``max_depth`` steps
    away. A node reaches a synthetic Idea within ``budget`` steps when one
    step leads to such an Idea or to a node that reaches one within
    ``budget - 1``. One report memoizes those bounds per node, so shared
    ancestors are walked once instead of once per Mission.
    """

    def __init__(self, graph: Graph, max_depth: int = 12) -> None:
        self._graph = graph
        self._max_depth = max_depth
        self._found_within: dict[str, int] = {}
        self._absent_within: dict[str, int] = {}

    def of(self, bundle: MissionBundle) -> bool:
        return (_has_synthetic_tag(bundle.mission.payload)
                or self._reaches(bundle.mission.id, self._max_depth))

    def _steps(self, node_id: str):
        # Graph.lineage's two walks need identities and Idea tags here,
        # not complete historical transcripts, specs or evidence bodies.
        if getattr(self._graph, "operational", None) is None:
            # The PostgreSQL ProjectGraph exposes no SQL connection: take the
            # same two walks through its neighbor reads.
            steps = [*self._graph.neighbors(node_id, direction="in"),
                     *(pair for pair in self._graph.neighbors(node_id, direction="out")
                       if pair[0].type in ("derived_from", "supersedes"))]
            yield from ((node.id, node.payload.get("tags") if node.type == "Idea" else None)
                        for _edge, node in steps)
            return
        with self._graph.lock:
            rows = self._graph.operational().execute(
                "SELECT 0 AS side,e.id AS edge_id,n.id AS node_id,CASE WHEN n.type='Idea' "
                "THEN n.payload -> '$.tags' END AS tags FROM edges e JOIN nodes n ON n.id=e.src "
                "WHERE e.dst=? AND e.kind='asserted' UNION ALL "
                "SELECT 1,e.id,n.id,CASE WHEN n.type='Idea' THEN n.payload -> '$.tags' END "
                "FROM edges e JOIN nodes n ON n.id=e.dst WHERE e.src=? AND e.kind='asserted' "
                "AND e.type IN ('derived_from','supersedes') ORDER BY side,edge_id", (node_id, node_id)).fetchall()
        yield from ((row['node_id'], json.loads(row['tags'] or 'null')) for row in rows)

    def _reaches(self, node_id: str, budget: int) -> bool:
        if self._found_within.get(node_id, budget + 1) <= budget:
            return True
        if self._absent_within.get(node_id, 0) >= budget:
            return False
        found = any(
            _has_synthetic_tag({'tags': tags})
            or (budget > 1 and self._reaches(identity, budget - 1))
            for identity, tags in self._steps(node_id))
        memo = self._found_within if found else self._absent_within
        memo[node_id] = budget
        return found


def _has_synthetic_tag(payload: Mapping) -> bool:
    return any(str(tag).strip().lower() == "synthetic"
               for tag in payload.get("tags") or [])


def _flaky_commands(commands: dict, current_commands: frozenset[str]) -> list[dict]:
    flaky = []
    for entry in commands.values():
        if not entry["failures"] or entry["command"] not in current_commands:
            continue
        durations = entry.pop("durations")
        entry["failure_mission_ids"] = sorted(entry["failure_mission_ids"])
        entry["failure_rate"] = _rate(entry["failures"], entry["runs"])
        entry["mean_duration_ms"] = (
            round(statistics.fmean(durations), 1) if durations else None)
        flaky.append(entry)
    flaky.sort(key=lambda item: (-item["failure_rate"], -item["runs"],
                                 item["command"]))
    return flaky[:_FLAKY_LIMIT]


def _finalize_engine(stats: dict) -> None:
    _finalize_outcome_rates(stats["missions"])
    runs = stats["runs"]
    runs["fix_rate"] = _rate(runs["fix_runs"], runs["total"])
    runs["success_after_fix_rate"] = _rate(
        runs["succeeded_after_fix"], runs["missions_with_fix_runs"])

    verification = stats["verification"]
    verification["pass_rate"] = _rate(
        verification["passed"], verification["evidence_count"])

    review = stats["review"]
    review["block_rate"] = _rate(review["blocked"], review["received"])

    latency = stats["approval_latency_seconds"]
    samples = latency.pop("_samples")
    latency["count"] = len(samples)
    if samples:
        latency["mean"] = round(statistics.fmean(samples), 1)
        latency["p50"] = round(statistics.median(samples), 1)
        latency["max"] = round(max(samples), 1)

    cost = stats["cost"]
    cost["observed_cost_usd"] = round(cost["observed_cost_usd"], 4)
    cost["reported_cost_usd"] = round(cost["reported_cost_usd"], 4)
    cost["imputed_cost_usd"] = round(cost["imputed_cost_usd"], 4)
    bases = sorted(cost.pop("_bases"))
    cost["basis"] = bases[0] if len(bases) == 1 else ("mixed" if bases else None)
    cost["cost_basis"] = cost["basis"]
    cost["rate_card_versions"] = sorted(cost.pop("_rate_versions"))
    cost["blend_ratios"] = sorted(cost.pop("_blend_ratios"))
    if cost["merged_count"] and not cost["unpriced_count"]:
        cost["cost_per_merged_pr_usd"] = round(
            cost["observed_cost_usd"] / cost["merged_count"], 4)
        cost["cost_per_merged_pr_label"] = (
            f"${cost['cost_per_merged_pr_usd']:.4f} ({cost['basis']})")
    elif cost["unpriced_count"]:
        cost["cost_per_merged_pr_label"] = (
            f"n/a ({cost['unpriced_count']} unmetered runs)")
    cost["cost_per_merged_pr_display"] = cost["cost_per_merged_pr_label"]
    if cost["merged_count"]:
        cost["tokens_per_merged_pr"] = round(
            cost["observed_tokens"] / cost["merged_count"], 4)
    else:
        cost["tokens_per_merged_pr"] = None


def _rate(numerator: int, denominator: int) -> float | None:
    if not denominator:
        return None
    return round(numerator / denominator, 3)


# ---- director effort helpers ----

def _self_repo_slug() -> str | None:
    """This repository's own observed slug, reusing slug derivation.

    Probes the current checkout's Git origin (like ``_accumulate_repo`` probes
    mission payloads: slug else root basename). Falls back to the canonical
    default observed in tests when no Git identity is available.
    """
    try:
        from pathlib import Path as _Path

        from .repo_identity import _origin_for_checkout, normalize_origin

        for root in (_Path.cwd(), _Path(__file__).resolve().parents[1]):
            try:
                origin = _origin_for_checkout(str(root))
            except Exception:
                continue
            if not origin:
                continue
            normalized = normalize_origin(origin)
            if not normalized:
                continue
            if normalized.startswith("github.com/"):
                return normalized[len("github.com/"):]
            return normalized
    except Exception:
        pass
    return "btmerr/agent-os-v1"
