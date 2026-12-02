"""Order open decision cards by consequence and unblock value.

``order`` ranks the cards a decision listing already read: consequence tier
(BLOCKED first), then risk, then how many queued Ideas wait on the card's
Mission, then age, oldest first, then decision id. The tier and the risk come
from the Decision node and the row the listing read. The queued Ideas and the
page's Mission to origin-Idea links are one set-based read each per call,
never one per card.

``load`` summarizes the ordered cards for the review-load panel: open cards
per tier with the oldest age, and how many of the last seven days' Decisions
were answered, plus read-only review metrics with measurement coverage.

``launch_blocker`` holds an APPROVED Mission at launch while more non-FYI
cards are open than admission.review_capacity allows (0, the default, is
off). A Mission that will merge automatically, or that a queued Idea waits
on, still launches.

``groups`` gathers the ordered cards that share a Program (the origin Idea's
parent_project), else a goal, else a repository; a card with none of those
stands alone. ``answer_group`` answers every member of one group, each with
its own choice, after checking every member before it records anything.
"""

from __future__ import annotations

import time
from collections import Counter, defaultdict
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace

from . import policy as policy_mod
from . import review_metrics
from .attention import (TIER_BLOCKED, TIER_FYI, TIER_NEEDS_YOU, decision_content_digest,
                        notification_tier_for_decision)
from .brain_delegation import parse_dependency_entries, unmet_dependencies
from .graph import GraphError
from .intent_trace import resolve_origin_idea
from .mission_contract import mission_contract
from .service import ServiceError
from .storage.project_graph import nodes_by_id
from .storage.read_batch import batch, prefetch_neighbors
from .usage import parse_timestamp
from .workflow_profiles import HIGH_ASSURANCE

TIER_ORDER = (TIER_BLOCKED, TIER_NEEDS_YOU, TIER_FYI)
RISK_ORDER = ("high", "medium", "low", "unknown")
ANSWER_WINDOW_DAYS = 7
REVIEW_CAPACITY_KEY = "admission.review_capacity"

# The open transaction ``listing`` shares with ``order``'s reads.
_SHARED = ContextVar("review_queue_shared", default=None)

# Queued Idea heads whose text can declare Dependencies (parse_dependency_entries
# matches the "dependencies"/"dependency" headings, case-insensitively).
_QUEUED_IDEAS = (
    "SELECT {columns} FROM graph_nodes n WHERE n.workspace_id=%s AND n.project_id=%s "
    "AND n.type='Idea' AND n.query_payload->>'status'='queued' "
    "AND n.query_payload->>'text' ILIKE '%%dependenc%%' AND NOT EXISTS ("
    "SELECT 1 FROM graph_edges e WHERE e.workspace_id=n.workspace_id AND e.project_id=n.project_id "
    "AND e.dst=n.id AND e.type='supersedes' AND e.kind='asserted') ORDER BY n.id")

# Every node and edge resolve_origin_idea can visit for the page's Missions:
# proposing and provenance Conversations with their whole supersession
# component, their derived_from targets, and the bound and revision ids.
# Each link type is its own indexed branch and the nodes are read by id, the
# reached ones once: one OR across the three types made the planner read
# every project edge (1.7M) and node (347k) for 40 Missions (core, 2026-11-25).
_LINEAGE = """
WITH RECURSIVE reach(id) AS (
 SELECT e.src FROM graph_edges e WHERE e.workspace_id=%(ws)s AND e.project_id=%(project)s
  AND e.kind='asserted' AND e.type='proposes' AND e.dst=ANY(%(missions)s)
 UNION SELECT unnest(%(conversations)s::text[])
 UNION SELECT linked.id FROM reach r CROSS JOIN LATERAL (
  SELECT e.src AS id FROM graph_edges e WHERE e.workspace_id=%(ws)s AND e.project_id=%(project)s
   AND e.kind='asserted' AND e.type='supersedes' AND e.dst=r.id
  UNION ALL SELECT e.dst FROM graph_edges e WHERE e.workspace_id=%(ws)s AND e.project_id=%(project)s
   AND e.kind='asserted' AND e.type='supersedes' AND e.src=r.id) linked
), links AS (
 SELECT e.id AS edge,e.src,e.dst,e.type FROM graph_edges e WHERE e.workspace_id=%(ws)s
  AND e.project_id=%(project)s AND e.kind='asserted' AND e.type='proposes' AND e.dst=ANY(%(missions)s)
 UNION ALL SELECT e.id,e.src,e.dst,e.type FROM reach r JOIN graph_edges e ON e.workspace_id=%(ws)s
  AND e.project_id=%(project)s AND e.kind='asserted' AND e.type='supersedes' AND e.dst=r.id
 UNION ALL SELECT e.id,e.src,e.dst,e.type FROM reach r JOIN graph_edges e ON e.workspace_id=%(ws)s
  AND e.project_id=%(project)s AND e.kind='asserted' AND e.type='derived_from' AND e.src=r.id
), reached AS MATERIALIZED (
 SELECT n.id,n.type,n.query_payload->'work_binding' AS binding FROM graph_nodes n
  WHERE n.workspace_id=%(ws)s AND n.project_id=%(project)s AND n.id=ANY(ARRAY(SELECT id FROM reach))
)
(SELECT 'edge' AS part,src AS id,dst,type,NULL::jsonb AS binding FROM links ORDER BY edge)
UNION ALL
SELECT 'node',id,NULL,type,binding FROM reached
UNION ALL
SELECT 'node',n.id,NULL,n.type,n.query_payload->'work_binding' FROM graph_nodes n
 WHERE n.workspace_id=%(ws)s AND n.project_id=%(project)s AND n.id=ANY(ARRAY(
  (SELECT unnest(%(bound)s::text[]) UNION SELECT dst FROM links
   UNION SELECT binding #>> '{revision_id}' FROM reached) EXCEPT SELECT id FROM reached))
"""


@contextmanager
def listing(service):
    """One read batch for a decision listing and its ``order``.

    On the native store it is also one transaction: the listing's reads nest
    as savepoints and ``order`` reads on the same connection, so ordering a
    listing adds no transaction of its own (tests/test_route_statement_budget.py).
    """
    graph = service.graph
    with batch(graph):
        if graph.database.transaction_active:
            yield
            return
        from .storage.database import require_project
        with graph.database.transaction(graph.scope) as conn:
            require_project(conn, graph.scope, graph.project)
            token = _SHARED.set((graph, conn))
            try:
                yield
            finally:
                _SHARED.reset(token)


def order(service, rows) -> list[dict]:
    """``rows`` most consequential first, each a copy with the ranking it got.

    ``consequence`` is the card's notification tier, ``risk`` its evidence
    pack risk tier (high, medium, low or unknown) and ``waiting_dependents``
    the queued Ideas whose unmet Dependencies name its Mission or the
    Mission's origin Idea. Call it inside the listing's read batch: the
    Decision and Mission nodes are then the ones the listing already read.
    """
    graph = service.graph
    with batch(graph):
        ranked = [dict(row) for row in rows]
        missions = {}
        for row in ranked:
            mission_id = row.get("mission_id")
            node = graph.get(mission_id) if isinstance(mission_id, str) else None
            if node is not None and node.type == "Mission":
                missions[node.id] = node
        waiting = _waiting_dependents(graph, missions)
        for row in ranked:
            row["consequence"] = _consequence(graph, row)
            risk = str(row.get("risk_tier") or "").strip().lower()
            row["risk"] = risk if risk in RISK_ORDER else "unknown"
            row["waiting_dependents"] = waiting.get(row.get("mission_id"), 0)
    return sorted(ranked, key=lambda row: (
        TIER_ORDER.index(row["consequence"]), RISK_ORDER.index(row["risk"]),
        -row["waiting_dependents"], str(row.get("created_at") or ""),
        str(row.get("decision_id") or "")))


def load(service, rows, *, now=None) -> dict:
    """Open cards per tier with their oldest age, and the 7-day answer rate.

    ``rows`` are the cards ``order`` ranked; ``now`` is epoch seconds. An
    empty tier reports count 0 and oldest_age_seconds None. The answer rate
    counts the Decisions that raised a card (they offer an option and are not
    ceiling amendments) within the window, and those with an answers edge;
    its rate is None when nothing was raised. ``metrics`` adds evidence-based
    measurements from review_metrics; rows must be the complete open queue.
    """
    now = time.time() if now is None else now
    ages = {tier: [] for tier in TIER_ORDER}
    for row in rows:
        ages[row["consequence"]].append(_age_seconds(row.get("created_at"), now))
    known = [age for tier in TIER_ORDER for age in ages[tier] if age is not None]
    raised, answered, metrics = _answered_in_window(service.graph, now, rows)
    return {
        "open": len(rows),
        "by_consequence": {tier: {
            "count": len(ages[tier]),
            "oldest_age_seconds": max((age for age in ages[tier] if age is not None), default=None),
        } for tier in TIER_ORDER},
        "oldest_age_seconds": max(known, default=None),
        "answer_rate_7d": {"window_days": ANSWER_WINDOW_DAYS, "raised": raised, "answered": answered,
                           "rate": answered / raised if raised else None},
        "metrics": metrics,
    }


def launch_blocker(service, mission_id) -> str | None:
    """The queue reason that holds this Mission for review capacity, or None.

    It holds only while the open non-FYI cards exceed admission.review_capacity
    and the Mission will need review: no automatic merge grant covers its
    repository, or workflow.mode is high_assurance. A Mission a queued Idea
    waits on launches anyway, so the queue it unblocks keeps moving.
    """
    capacity = policy_mod.get_int(REVIEW_CAPACITY_KEY)
    if capacity <= 0:
        return None
    graph = service.graph
    mission = graph.get(mission_id)
    if mission is None or mission.type != "Mission":
        return None
    slug = mission_contract(mission.payload).repository.slug
    if (service.merge_grants.automatic(slug) is not None
            and policy_mod.workflow_mode() != HIGH_ASSURANCE):
        return None
    with listing(service):
        open_count = sum(1 for row in order(service, service.open_decisions())
                         if row["consequence"] != TIER_FYI)
    if open_count <= capacity:
        return None
    if _waiting_dependents(graph, {mission.id: mission}).get(mission.id):
        return None
    return f"queued: review capacity full ({open_count} open, capacity {capacity})"


def groups(service, rows) -> list[dict]:
    """The ``order`` rows gathered into groups, in the order of their first member.

    A card's group is its origin Idea's parent_project, else its Decision's
    goal_id, else its Mission's repository slug, else the card alone. Each
    member is its ordered row plus the Decision's decision_digest, the digest
    ``answer_group`` checks. The origin Ideas are one set-based read.
    """
    graph = service.graph
    out = {}
    with batch(graph):
        decisions = nodes_by_id(graph, [row.get("decision_id") for row in rows])
        missions = {node.id: node for node in nodes_by_id(
            graph, [row.get("mission_id") for row in rows]).values() if node.type == "Mission"}
        origins = _origin_ideas(graph, missions)
        for row in rows:
            decision, mission = decisions.get(row.get("decision_id")), missions.get(row.get("mission_id"))
            kind, key = _group_key(row, decision, mission, origins.get(row.get("mission_id")))
            group = out.setdefault(f"{kind}:{key}", {
                "group_id": f"{kind}:{key}", "kind": kind, "key": key,
                "consequence": row.get("consequence"), "members": []})
            group["members"].append({**row, "decision_digest": (
                decision_content_digest(decision) if decision is not None else None)})
    return list(out.values())


def answer_group(service, group_id, answers, *, approver, channel=None) -> tuple[dict, int]:
    """Record one Answer per member of the open group ``group_id``, and the status.

    ``answers`` holds one ``{decision_id, choice, decision_digest}`` per
    member. Every member is checked first: a stale digest, a choice its
    Decision does not offer, a repeated or foreign decision_id, or a member
    left unanswered refuses the whole group with 409, naming each refused
    member and recording nothing. Then service.answer_decision runs once per
    member; one that fails there stops the rest and the 409 names what was
    already recorded.
    """
    if not isinstance(answers, list) or not answers or not all(
            isinstance(item, Mapping) and isinstance(item.get("decision_id"), str) for item in answers):
        return {"error": "decision_group.answers_required",
                "detail": "answers is a list of {decision_id, choice, decision_digest}"}, 400
    with listing(service):
        group = next((group for group in groups(service, order(service, service.open_decisions()))
                      if group["group_id"] == group_id), None)
    members = {member["decision_id"]: member for member in (group or {}).get("members", ())}
    refused = _group_refusals(service.graph, members, answers, channel)
    if refused:
        return {"error": "decision_group.refused", "group_id": group_id,
                "refused": [{"decision_id": decision_id, "reasons": reasons}
                            for decision_id, reasons in refused.items()]}, 409
    answered = []
    for item in answers:
        try:
            result = service.answer_decision(
                decision_id=item["decision_id"], choice=item["choice"], approver=approver,
                channel=channel, background_resume=True)
        except ServiceError as exc:
            return {"error": "decision_group.partial", "group_id": group_id, "answered": answered,
                    "refused": [{"decision_id": item["decision_id"], "reasons": [exc.code]}]}, 409
        answered.append({"decision_id": item["decision_id"], "choice": item["choice"], "result": result})
    return {"group_id": group_id, "answered": answered}, 200


def _group_key(row, decision, mission, origin) -> tuple[str, str]:
    project = origin.payload.get("parent_project") if origin is not None else None
    if isinstance(project, str) and project:
        return "project", project
    payload = decision.payload if decision is not None else {}
    goal = payload.get("goal_id")
    if isinstance(goal, str) and goal:
        return "goal", goal
    slug = mission_contract(mission.payload).repository.slug if mission is not None else None
    if slug:
        return "repository", slug
    return "decision", str(row.get("decision_id"))


def _origin_ideas(graph, missions) -> dict:
    """Origin Idea node by Mission id: one lineage read, then one node read."""
    if not missions:
        return {}
    with _connection(graph) as conn:
        origin_ids = _origins(graph, conn, missions)
    ideas = nodes_by_id(graph, [origin for origin in origin_ids.values() if origin])
    return {mission_id: ideas[origin] for mission_id, origin in origin_ids.items()
            if origin in ideas and ideas[origin].type == "Idea"}


def _group_refusals(graph, members, answers, channel) -> dict:
    """The reasons each named decision_id is refused, by decision_id."""
    from .brain_trust import OWNER_ONLY_DECISION_KINDS
    refused, seen = defaultdict(list), Counter(item["decision_id"] for item in answers)
    for item in answers:
        decision_id = item["decision_id"]
        member, reasons = members.get(decision_id), refused[decision_id]
        if seen[decision_id] > 1 and "duplicate" not in reasons:
            reasons.append("duplicate")
        if member is None:
            if "not_a_member" not in reasons:
                reasons.append("not_a_member")
            continue
        if item.get("decision_digest") != member["decision_digest"]:
            reasons.append("stale_digest")
        choice = item.get("choice")
        if not isinstance(choice, str) or choice not in (member.get("options") or ()) or choice == "revise":
            reasons.append("illegal_choice")
        node = graph.get(decision_id)
        if channel is None and node is not None and node.payload.get("kind") in OWNER_ONLY_DECISION_KINDS:
            reasons.append("owner_channel_required")
    for decision_id in members:
        if decision_id not in seen:
            refused[decision_id].append("unanswered")
    return {decision_id: reasons for decision_id, reasons in refused.items() if reasons}


def _age_seconds(created_at, now):
    created = parse_timestamp(created_at)
    return max(0, int(now - created.timestamp())) if created else None


def _answered_in_window(graph, now, rows) -> tuple[int, int, dict]:
    """Cards raised in the window and how many of them were answered.

    Decisions are scanned newest first and the scan stops at the first one
    older than the window; the raised cards' answers are one set-based read.
    """
    edge = now - ANSWER_WINDOW_DAYS * 86400
    raised, undated = [], []
    with batch(graph):
        for node in graph.iter_type("Decision"):
            created = parse_timestamp(node.created_at)
            if created is None:
                if _raises_card(node.payload):
                    undated.append(node)
                continue
            if created.timestamp() < edge:
                break
            if _raises_card(node.payload):
                raised.append(node)
        prefetch_neighbors(graph, raised, "answers", directions=("in",))
        answered = sum(1 for node in raised if graph.neighbors(node.id, edge_type="answers", direction="in"))
        metrics = review_metrics.calculate(graph, raised + undated, rows, now=now,
                                           window_days=ANSWER_WINDOW_DAYS)
    return len(raised), answered, metrics


def _raises_card(payload) -> bool:
    """The open_decisions test for owner work: a legal option, not a ceiling amendment."""
    options = payload.get("options")
    return payload.get("kind") != "ceiling_amendment" and isinstance(options, list) and any(
        isinstance(option, str) and option.strip() for option in options)


def _consequence(graph, row) -> str:
    decision_id = row.get("decision_id")
    node = graph.get(decision_id) if isinstance(decision_id, str) else None
    if node is None:
        node = SimpleNamespace(payload={"kind": row.get("kind")})
    tier = notification_tier_for_decision(node)
    return tier if tier in TIER_ORDER else TIER_NEEDS_YOU


def _waiting_dependents(graph, missions) -> dict:
    """Queued Ideas waiting on each Mission, by Mission id."""
    if not missions:
        return {}
    with _connection(graph) as conn:
        ideas = _queued_ideas(graph, conn)
        declared = {idea.id: set(parse_dependency_entries(str(idea.payload.get("text") or "")))
                    for idea in ideas}
        ideas = [idea for idea in ideas if declared[idea.id]]
        origins = {}
        if any(declared[idea.id] - set(missions) for idea in ideas):
            origins = _origins(graph, conn, missions)
    named = set(missions) | {origin for origin in origins.values() if origin}
    waiting = Counter()
    for idea in ideas:
        if not declared[idea.id] & named:
            continue
        unmet = {finding.get("node_id") for finding in unmet_dependencies(graph, idea)}
        for mission_id in missions:
            origin = origins.get(mission_id)
            if mission_id in unmet or (origin is not None and origin in unmet):
                waiting[mission_id] += 1
    return dict(waiting)


@contextmanager
def _connection(graph):
    shared = _SHARED.get()
    if shared is not None and shared[0] is graph:
        yield shared[1]
        return
    from .storage.database import require_project
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        yield conn


def _queued_ideas(graph, conn) -> list:
    from .graph import _node
    from .storage.graph import NODE_COLUMNS
    columns = ",".join("n." + name for name in NODE_COLUMNS.split(","))
    return [_node(row) for row in conn.execute(
        _QUEUED_IDEAS.format(columns=columns), (graph.scope.workspace, graph.project))]


def _origins(graph, conn, missions) -> dict:
    """Origin Idea id by Mission id, from one read of the page's lineage."""
    bound, conversations = [], []
    for mission in missions.values():
        payload, binding = mission.payload, mission.payload.get("work_binding")
        bound_id = binding.get("work_id") if isinstance(binding, Mapping) else None
        bound_id = (bound_id or payload.get("source_work_id")
                    or payload.get("work_id") or payload.get("idea_id"))
        if isinstance(bound_id, str):
            bound.append(bound_id)
        conversation = mission.provenance.get("conversation")
        if isinstance(conversation, str):
            conversations.append(conversation)
    lineage = _Lineage(conn.execute(_LINEAGE, {
        "ws": graph.scope.workspace, "project": graph.project, "missions": sorted(missions),
        "conversations": conversations, "bound": bound}).fetchall())
    return {mission_id: getattr(resolve_origin_idea(lineage, mission), "id", None)
            for mission_id, mission in missions.items()}


class _Lineage:
    """The graph reads resolve_origin_idea makes, answered from one lineage read."""

    def __init__(self, rows):
        self.nodes, self.edges = {}, defaultdict(list)
        for row in rows:
            if row["part"] == "node":
                binding = row["binding"]
                self.nodes[row["id"]] = SimpleNamespace(
                    id=row["id"], type=row["type"], provenance={},
                    payload={"work_binding": binding} if binding is not None else {})
            else:
                self.edges[(row["dst"], row["type"], "in")].append(row["id"])
                self.edges[(row["id"], row["type"], "out")].append(row["dst"])

    def get(self, node_id):
        return self.nodes.get(node_id)

    def neighbors(self, node_id, *, edge_type=None, direction="out"):
        return [(None, self.nodes[linked]) for linked in self.edges.get((node_id, edge_type, direction), ())
                if linked in self.nodes]

    def head_of(self, node_id):
        current = self.nodes[node_id]
        for _ in range(64):
            newer = self.neighbors(current.id, edge_type="supersedes", direction="in")
            if not newer:
                return current
            current = max((node for _, node in newer), key=lambda node: node.id)
        raise GraphError("graph.supersedes_cycle", node_id)
