"""Idea queue revisions, retirement, and planning-claim checks.

Owns append-only Idea lifecycle operations. Mission state is supplied by the
workflow owner; this component does not run planners or change mission state.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING

from . import brain_delegation, idea_claims
from .brain_autopilot import successor_missions
from .errors import ServiceError
from .graph import Node
from .idea_requirements import RequirementsError, coerce, remaining
from .intent_trace import resolve_origin_idea
from .mission_queries import raw_node
from .projections import MissionSettlementProjection
from .transitions import FINAL_STATES

if TYPE_CHECKING:
    from .storage.project_graph import ProjectGraph

def _request_key(text: object) -> str:
    return " ".join(text.split()).casefold() if isinstance(text, str) else ""


def _select_bounded(graph, node_type, payload, limit):
    """A bounded payload lookup on a service graph or a native transaction store."""
    from .storage import node_reads
    conn = getattr(graph, "conn", None)
    if conn is None or hasattr(graph, "database"):
        return node_reads.select(graph, node_type, payload=payload, limit=limit)
    indexed = node_reads.available(conn, graph.scope, graph.project, node_type)
    query, params = node_reads._select_query(
        graph, node_type, payload, None, (), None, None, limit, True, False, None, indexed)
    return [node_reads._node(row) for row in conn.execute(query, params).fetchall()[:limit]]


def repository_root(node):
    repository = node.payload.get("repository")
    return node.payload.get("repository_root") or (repository.get("root") if isinstance(repository, dict) else None)


def recovery_evidence_exhausted(graph, mission_id, row, run_handle):
    """Require completed runs and exhausted fix/restart evidence.

    A cancelled mission is final: a correction needs a superseding mission,
    so nothing can still recover it. A cancel can also cut a run before it
    records an outcome. Waiting for that outcome left three cancelled
    Builds' Ideas (E02, E05, E11, 2026-10-25) in planning for good, and
    they blocked most roadmap epics.
    """
    if row["state"] == "CANCELLED":
        return True
    from . import corrective_replan as corrective_replan_mod
    run_id = row.get("run_id")
    if run_id:
        if graph.get(run_id) is None:
            return False
        handle = run_handle(run_id)
        if handle is None or not handle.outcome():
            return False
    mission = graph.require(mission_id)
    # TEACH-1 is the current bounded fix allowance. Use its existing
    # signature, protected-path and consumed-turn policy unchanged.
    evidence = [str(row.get("blocked_reason") or "")]
    for anchor in filter(None, (mission_id, run_id)):
        for relation in ("produced", "verified_by"):
            evidence.extend(str(node.payload) for _, node in graph.neighbors(anchor, edge_type=relation))
    contract = corrective_replan_mod.match_failure("\n".join(evidence))
    if contract and row["state"] == "FAILED":
        from .admission import AdmissionController
        from .mission_contract import mission_contract
        if not corrective_replan_mod.covers_protected_path(
                mission_contract(dict(mission.payload)).writable_paths,
                AdmissionController.PROTECTED_ADMISSION_PREFIXES):
            conversation_id = row.get("conversation_id")
            if not conversation_id:
                return False
            conversation = graph.head_of(conversation_id)
            if not corrective_replan_mod.turn_already_recorded(
                    conversation.payload.get("turns") or (), contract.gate_id):
                return False
    for anchor in filter(None, (mission_id, run_id)):
        for _, receipt in graph.neighbors(anchor, edge_type="receipt_of", direction="in"):
            if (receipt.payload.get("effect") == "restart_recovery"
                    and not graph.neighbors(receipt.id, edge_type="receipt_of", direction="in")):
                return False
    return True


class IdeaQueue:
    def __init__(
        self, graph: ProjectGraph, *,
        mission_row: Callable[[str], Mapping | None],
        recovery_check: Callable[[str], bool] | None = None,
    ) -> None:
        self.graph = graph
        self._mission_row = mission_row
        self._recovery_check = recovery_check or (lambda identity: False)

    def queue(
        self, text: str, repo_root: str, actor: str,
        tags: list[str] | None = None, *, import_digest: str | None = None,
        work_revision: dict | None = None, requirements: list | None = None,
        parent_project: str | None = None, prior_art: bool = True,
    ) -> dict:
        """Append an Idea without observing the repository or calling an Oracle.

        ``requirements`` fixes the Idea's whole scope up front: the planner
        covers it piece by piece and the Idea stays queued until all ship."""
        if not isinstance(text, str) or not text.strip():
            raise ServiceError("idea.text_required")
        try:
            requirements = coerce(requirements)
        except RequirementsError as exc:
            raise ServiceError("idea.requirements_invalid", exc.code) from None
        dependency_findings = brain_delegation.unparseable_dependency_entries(
            self.graph, text)
        if dependency_findings:
            lines = []
            for finding in dependency_findings:
                line = {
                    "line_number": finding["line_number"],
                    "line": finding["line"],
                }
                if line not in lines:
                    lines.append(line)
            raise ServiceError("idea.dependencies_invalid", {
                "lines": lines, "findings": dependency_findings,
            })
        if not isinstance(repo_root, str) or not repo_root.strip():
            raise ServiceError("idea.repo_root_required")
        if tags is not None and not isinstance(tags, (list, tuple)):
            raise ServiceError("idea.tags_invalid")
        normalized: list[str] = []
        for tag in tags or []:
            if not isinstance(tag, str):
                raise ServiceError("idea.tags_invalid")
            value = tag.strip()
            if value and value not in normalized:
                normalized.append(value)
        provenance = {"creator": actor}
        if import_digest:
            provenance["import_digest"] = import_digest
        payload = {
            "text": text.strip(), "repository_root": repo_root,
            "tags": normalized, "status": "queued",
        }
        if work_revision is not None:
            payload["work_revision"] = dict(work_revision)
        if requirements:
            payload["requirements"] = requirements
        if parent_project:
            payload["parent_project"] = str(parent_project)
        node = self.graph.put_node(
            "Idea",
            payload,
            provenance,
        )
        view = raw_node(node)
        if not prior_art:
            return view
        # Response-only graph memory — never part of the Idea payload, so the
        # artifact stays lean and nothing needs keeping fresh.
        try:
            from .memory import prior_art, summarize
            art = prior_art(self.graph, text=text.strip(), repo_root=repo_root)
            view["prior_art"] = art
            view["prior_art_summary"] = summarize(art)
        except Exception:
            view["prior_art"], view["prior_art_summary"] = [], ""
        return view

    def actionable(
        self, repository_roots: Sequence[str] = (),
    ) -> list[dict]:
        """All actionable queued Idea heads from one graph observation."""
        from .storage.idea_queue_reads import actionable
        return actionable(self.graph, repository_roots)

    def queued(self) -> list[dict]:
        """Newest 100 actionable queued Ideas."""
        return self.actionable()[:100]

    def raw_queued(self) -> list[dict]:
        # The eligibility snapshot already holds each head; re-reading
        # them cost one transaction per Idea.
        from .storage.idea_queue_reads import actionable_nodes
        heads = actionable_nodes(self.graph, ())[:100]
        return [raw_node(node) for node in sorted(heads, key=lambda node: node.id, reverse=True)]

    def resolve_lifecycle(self, idea_id: str) -> tuple[Node, set[str]]:
        """Resolve an Idea's complete supersession component and its head.

        Supersession edges point from the newer node to the older node.  The
        caller may name any historical lifecycle node; commands always act on
        the single current head.
        """
        from .storage.ideas import read_lifecycle
        return read_lifecycle(self.graph, idea_id)

    def lifecycle(self, idea_id: str) -> tuple[Node, Node, set[str]]:
        """Return the stable root, current head, and ids for an Idea chain."""
        from .storage.read_batch import prefetch
        head, lifecycle_ids = self.resolve_lifecycle(idea_id)
        prefetch(self.graph, nodes=lifecycle_ids,
                 neighbors=[(node_id, "supersedes", "out") for node_id in sorted(lifecycle_ids)])
        roots = []
        for node_id in lifecycle_ids:
            node = self.graph.require(node_id)
            older = [
                other for _, other in self.graph.neighbors(
                    node.id, edge_type="supersedes", direction="out")
                if other.id in lifecycle_ids
            ]
            if not older:
                roots.append(node)
        if len(roots) != 1:
            raise ServiceError("idea.lifecycle_conflict", idea_id)
        return roots[0], head, lifecycle_ids

    def append_revision(
        self, idea_id: str, *, expected_digest: str, payload: dict,
        actor: str = "brian", operation: str = "save",
        provenance: dict | None = None,
    ) -> tuple[Node, Node]:
        """Append one optimistic, immutable Work revision to an Idea chain."""
        from .storage.idea_planning_claims import revise
        return revise(self.graph, idea_id, expected_digest=expected_digest, payload=payload,
            actor=actor, operation=operation, provenance=provenance)

    def current_conversations(
        self, lifecycle_ids: set[str],
    ) -> list[Node]:
        """Current non-failed planning Conversations for an Idea lifecycle."""
        return idea_claims.current_idea_conversations(
            self.graph, lifecycle_ids)

    def has_live_mission_claim(self, lifecycle_ids: set[str]) -> bool:
        """Whether a Conversation on this lifecycle can still make progress."""
        def mission_state(mission_id: str) -> str | None:
            row = self._mission_row(mission_id)
            return str(row["state"]) if row is not None else None

        return idea_claims.has_live_mission_claim(
            self.graph, lifecycle_ids, mission_state)

    def record_failed_conversations(
        self, source_idea_id: str, *, planning_job_id: str | None,
        error: Exception, actor: str,
    ) -> None:
        """Supersede partial Conversations so history cannot retain authority."""
        code = str(getattr(error, "code", type(error).__name__))
        detail = str(getattr(error, "detail", code))[:1000]
        seen: set[str] = set()
        for _, node in self.graph.neighbors(
                source_idea_id, edge_type="derived_from", direction="in"):
            if node.type != "Conversation":
                continue
            for current in idea_claims.conversation_heads(self.graph, node):
                if (current.id in seen
                        or current.payload.get("status") == "failed"):
                    continue
                if (planning_job_id is not None
                        and current.provenance.get("planning_job")
                        != planning_job_id):
                    continue
                seen.add(current.id)
                failed = self.graph.put_node(
                    "Conversation", {
                        **dict(current.payload),
                        "status": "failed",
                        "planning_failure": {"code": code, "detail": detail},
                    },
                    {
                        "creator": actor,
                        **({"planning_job": planning_job_id}
                           if planning_job_id else {}),
                    },
                )
                self.graph.put_edge(failed.id, current.id, "supersedes")

    def has_active_planning_job(
        self, lifecycle_ids: set[str], *, exempt_job_id: str | None = None,
    ) -> bool:
        return self.active_planning_job_for(
            lifecycle_ids, exempt_job_id=exempt_job_id) is not None

    def active_planning_job_for(
        self, lifecycle_ids: set[str], *, exempt_job_id: str | None = None,
        association_type: str = "idea",
    ) -> dict | None:
        from .storage.ideas import read_active_job
        return read_active_job(self.graph, lifecycle_ids, exempt_job_id=exempt_job_id)

    def active_planning_job(self, idea_id: str) -> dict | None:
        """Return the active planning job anywhere in an Idea lifecycle."""
        _, _, lifecycle_ids = self.lifecycle(idea_id)
        return self.active_planning_job_for(lifecycle_ids)

    def assert_plannable(self, idea_id: str) -> Node:
        """Validate current lifecycle state inside the caller's transaction."""
        head, lifecycle_ids = self.resolve_lifecycle(idea_id)
        if head.payload.get("status") == "retired":
            raise ServiceError("queued_idea.retired", idea_id)
        if head.payload.get("status") != "queued":
            code = ("queued_idea.already_planned"
                    if head.payload.get("status") == "planning"
                    else "queued_idea.not_queued")
            raise ServiceError(code, idea_id)
        if self.has_live_mission_claim(lifecycle_ids):
            raise ServiceError("queued_idea.already_planned", idea_id)
        return head

    def retirement_suggestion_head(self, idea_id: str) -> Node | None:
        """Recheck the groomer's unclaimed head inside its writer transaction."""
        head, ids = self.resolve_lifecycle(idea_id)
        if head.id != idea_id or head.payload.get("status") != "queued":
            return None
        if self.active_planning_job_for(ids) is not None:
            return None
        if any(node.type == "Conversation" for _, node in self.graph.neighbors(
                head.id, edge_type="derived_from", direction="in")):
            return None
        return head

    def retire(
        self, idea_id: str, reason: str, *, actor: str = "agent",
        planning_job_id: str | None = None,
        evidence: list | None = None,
        authority_sha: str | None = None,
    ) -> dict:
        """Append a retired Idea head without changing lifecycle history.

        planning_job_id exempts that job's own claim from the active-
        planning guard, mirroring plan_queued_idea's existing exemption:
        a planning job settling its own ALREADY_SATISFIED outcome must be
        able to retire its origin idea while its selected planning attempt is
        is still running (retirement is recorded before the selected attempt
        flips to done, so a reader never observes a done job with an
        unretired idea). Every other caller leaves this unset and the guard applies
        exactly as before.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise ServiceError("idea.retire.reason_required")
        with self._retirement_transaction():
            head, lifecycle_ids = self.resolve_lifecycle(idea_id)
            if head.payload.get("status") == "retired":
                raise ServiceError("idea.already_retired", idea_id)
            if self.has_active_planning_job(
                    lifecycle_ids, exempt_job_id=planning_job_id):
                raise ServiceError("idea.planning_active", idea_id)
            if planning_job_id is None and self._settlement_active_job(lifecycle_ids, allow_branches=True):
                raise ServiceError("idea.planning_active", idea_id)
            if self.has_live_family_mission(lifecycle_ids, allow_branches=True):
                raise ServiceError("idea.mission_active", idea_id)
            return self._append_retirement(head, reason, actor, evidence, authority_sha)

    @contextmanager
    def _retirement_transaction(self):
        with self.graph.transaction():
            yield

    def _append_retirement(self, head, reason, actor, evidence=None, authority_sha=None):
        payload = {**dict(head.payload), "status": "retired",
                   "retirement_reason": reason.strip()}
        if evidence:
            payload["retirement_evidence"] = list(evidence)
        if authority_sha:
            payload["retirement_authority_sha"] = str(authority_sha)
        retired = self.graph.put_node(
            "Idea", payload, {"creator": actor},
        )
        self.graph.put_edge(retired.id, head.id, "supersedes")
        return raw_node(retired)

    @staticmethod
    def groomable(head, idea_id: str | None = None) -> bool:
        """A queued head grooming may retire: never one with open requirements."""
        return ((idea_id is None or head.id == idea_id)
                and head.payload.get("status") == "queued" and not remaining(head.payload))

    def _record_delivery(self, head, lifecycle_ids, mission_id, state):
        recorded = [self.graph.get(identity) for identity in sorted(lifecycle_ids)]
        earlier = next((node for node in recorded if node is not None
                        and node.payload.get("delivery_source_mission") == mission_id), None)
        if earlier is not None:
            # Close-out is re-delivered after a restart; the first record stands.
            return {**raw_node(earlier), "duplicate": True}
        if head.payload.get("status") == "retired":
            raise ServiceError("idea.already_retired", head.id)
        if head.payload.get("status") == "project":
            # A project's own scope lives in its children; a stray merge changes nothing.
            raise ServiceError("idea.is_project", head.id)
        if self.has_live_family_mission(lifecycle_ids, allow_branches=True):
            raise ServiceError("idea.mission_active", head.id)
        for conversation in self.current_conversations(lifecycle_ids):
            missions = [node for _, node in self.graph.neighbors(
                conversation.id, edge_type="proposes") if node.type == "Mission"]
            states = {self._mission_state(node.id) for node in missions}
            if missions and states <= FINAL_STATES and states & {"MERGED", "ALREADY_SATISFIED"}:
                settled = self.graph.put_node("Conversation", {
                    **dict(conversation.payload), "status": "delivered"}, {"creator": "agentos"})
                self.graph.put_edge(settled.id, conversation.id, "supersedes")
        if state["open"]:
            return self._append_requeue(head, mission_id, state)
        # The last delivery retires the Idea in the same revision as its final ledger.
        from .idea_requirements import requeue_payload
        payload = {**requeue_payload(head.payload, mission_id, state, status="retired"),
                   "retirement_reason": (
                       f"mission {mission_id} reached MERGED: all {len(state['requirements'])} "
                       "requirements delivered" + (f", {len(state['deferred'])} deferred"
                                                   if state.get("deferred") else "")),
                   "retirement_evidence": [f"merged mission {mission_id}"]}
        retired = self.graph.put_node("Idea", payload, {"creator": "agentos",
                                                        "source_mission": mission_id})
        self.graph.put_edge(retired.id, head.id, "supersedes")
        return {**raw_node(retired), "retired": True}

    def defer_requirements(self, idea_id: str, ids: list[str], reason: str, actor: str) -> dict:
        """Defer open requirements of a queued Idea, visibly and with a reason."""
        with self._retirement_transaction():
            head, lifecycle_ids = self.resolve_lifecycle(idea_id)
            return self._append_defer(head, ids, reason, actor, lifecycle_ids)

    def _append_defer(self, head, ids, reason, actor, lifecycle_ids):
        from .idea_requirements import defer_payload
        if head.payload.get("status") != "queued":
            raise ServiceError("idea.defer_requires_queued", head.payload.get("status"))
        if self.has_active_planning_job(lifecycle_ids):
            raise ServiceError("idea.planning_active", head.id)
        if self.has_live_family_mission(lifecycle_ids, allow_branches=True):
            raise ServiceError("idea.mission_active", head.id)
        try:
            payload = defer_payload(head.payload, list(ids or ()), reason, actor)
        except RequirementsError as exc:
            raise ServiceError("idea.requirements_invalid", exc.code) from None
        revision = self.graph.put_node("Idea", payload, {"creator": actor, "deferred_from": head.id})
        self.graph.put_edge(revision.id, head.id, "supersedes")
        if remaining(payload):
            return {"idea_id": revision.id, "retired": False, "open": payload["open_requirements"]}
        later = ", ".join(f"{item['id']} ({item['reason']})" for item in payload["deferred_requirements"])
        wording = ("Delivered except deferred requirements" if payload.get("delivered_requirements")
                   else "Closed: every requirement deferred")
        retired = self._append_retirement(revision, f"{wording}: {later}", actor)
        return {"idea_id": revision.id, "retired": True, "retired_id": retired["id"], "open": []}

    def _append_requeue(self, head, mission_id, state, *, status="queued"):
        from .idea_requirements import requeue_payload
        requeued = self.graph.put_node(
            "Idea", requeue_payload(head.payload, mission_id, state, status=status),
            {"creator": "agentos", "delivered_from": head.id,
             "source_mission": mission_id},
        )
        self.graph.put_edge(requeued.id, head.id, "supersedes")
        return raw_node(requeued)


    def _mission_state(self, mission_id: str) -> str | None:
        row = self._mission_row(mission_id)
        return str(row["state"]) if row is not None else None

    def _family_conversations(self, ids, *, allow_branches=False):
        """Walk the whole family; only retirement may tolerate branched revisions."""
        from .storage.read_batch import prefetch
        found = {}
        prefetch(self.graph, neighbors=[(identity, "derived_from", "in") for identity in sorted(ids)])
        pending = [node for identity in ids for _, node in self.graph.neighbors(
            identity, edge_type="derived_from", direction="in") if node.type == "Conversation"]
        while pending:
            # Inside a walk, each frontier's supersedes reads are one statement.
            prefetch(self.graph, neighbors=[(node.id, "supersedes", direction) for node in pending
                                            if node.id not in found for direction in ("in", "out")])
            node = pending.pop()
            if node.id in found:
                continue
            found[node.id] = node
            for direction in ("in", "out"):
                linked = [other for _, other in self.graph.neighbors(
                    node.id, edge_type="supersedes", direction=direction) if other.type == "Conversation"]
                if len(linked) > 1 and not allow_branches:
                    raise ServiceError("idea.lifecycle_conflict", node.id)
                pending.extend(linked)
        return list(found.values())

    def _family_missions(self, lifecycle_ids: set[str], *, allow_branches=False) -> list[Node]:
        from .storage.read_batch import prefetch
        missions = {}
        conversations = self._family_conversations(lifecycle_ids, allow_branches=allow_branches)
        prefetch(self.graph, neighbors=[(conversation.id, "proposes", "out") for conversation in conversations])
        for conversation in conversations:
            for _, mission in self.graph.neighbors(conversation.id, edge_type="proposes"):
                if mission.type == "Mission":
                    missions[mission.id] = mission
        return list(missions.values())

    def _family_mission_states(self, lifecycle_ids: set[str], *, allow_branches=False) -> dict[str, str | None]:
        """``{mission_id: state}`` for every mission this family ever
        claimed, plus every mission transitively reachable through a
        Mission `supersedes` chain from one of those claims."""
        states: dict[str, str | None] = {}
        for mission in self._family_missions(lifecycle_ids, allow_branches=allow_branches):
            candidates = {mission.id} | successor_missions(
                self.graph, {mission.id})
            for candidate_id in candidates:
                if candidate_id in states:
                    continue
                state = self._mission_state(candidate_id)
                states[candidate_id] = state
        return states

    def has_live_family_mission(self, lifecycle_ids: set[str], *, allow_branches=False) -> bool:
        for identity, state in self._family_mission_states(lifecycle_ids, allow_branches=allow_branches).items():
            if state == "FAILED":
                if not self._recovery_check(identity):
                    return True
            elif state is not None and state not in FINAL_STATES:
                return True
        return False

    def _settlement_active_job(self, ids, *, allow_branches=False):
        conversations = {node.id for node in self._family_conversations(ids, allow_branches=allow_branches)}
        return any(identities and self.active_planning_job_for(identities, association_type=kind)
                   for kind, identities in (("idea", ids), ("conversation", conversations),
                                            ("mission", set(self._family_mission_states(ids, allow_branches=allow_branches)))))

    def _pending_planning_reply(self, lifecycle_ids: set[str]) -> bool:
        """A current, non-failed planning Conversation that has not yet
        produced any Mission -- a revised reply is still in flight."""
        for conversation in self.current_conversations(lifecycle_ids):
            missions = [
                node for _, node in self.graph.neighbors(
                    conversation.id, edge_type="proposes", direction="out")
                if node.type == "Mission"
            ]
            if not missions:
                return True
        return False

    def _settlement_merged_replacement(self, root, head, lifecycle_ids, mission_id):
        repo = repository_root(head)
        owner = root.provenance.get("creator")
        if not repo or not owner:
            return None
        for node in sorted(self.graph.iter_type("Idea"),
                           key=lambda node: node.id, reverse=True):
            if (node.id <= max(root.id, mission_id) or node.payload.get("status") != "queued"
                    or node.provenance.get("creator") != owner
                    or repository_root(node) != repo
                    or node.payload.get("project_id") != head.payload.get("project_id")):
                continue
            if (node.id not in lifecycle_ids
                    and (not _request_key(head.payload.get("text"))
                         or _request_key(node.payload.get("text")) != _request_key(head.payload.get("text")))):
                continue
            _, ids = self.resolve_lifecycle(node.id)
            for mission in self._family_missions({identity for identity in ids if identity >= node.id}):
                if (self._mission_state(mission.id) == "MERGED"
                        and repository_root(mission) == repo
                        and mission.payload.get("project_id") == head.payload.get("project_id")):
                    return node
        return None

    def _release_settled_claims(self, lifecycle_ids, mission_id):
        for conversation in self.current_conversations(lifecycle_ids):
            missions = [node for _, node in self.graph.neighbors(
                conversation.id, edge_type="proposes") if node.type == "Mission"]
            if missions and all(self._mission_state(node.id) in {"FAILED", "CANCELLED"} for node in missions):
                failed = self.graph.put_node("Conversation", {
                    **dict(conversation.payload), "status": "failed",
                    "planning_failure": {"code": "idea.mission_settled", "detail": mission_id},
                }, {"creator": "agentos"})
                self.graph.put_edge(failed.id, conversation.id, "supersedes")

    def _settle_requeue(
        self, mission_id: str, head: Node, blocked_reason: str | None,
    ) -> dict:
        row = self._mission_row(mission_id)
        reason = str(row.get("blocked_reason") or blocked_reason or "no reason recorded").strip()[:500]
        payload = {
            **dict(head.payload), "status": "queued",
            "settlement_reason": reason,
            "settlement_source_mission": mission_id,
            "settlement_source_run": row.get("run_id"),
            "settlement_source_version": int(row.get("workflow_version", row.get("version")) or 0),
        }
        requeued = self.graph.put_node(
            "Idea", payload,
            {"creator": "agentos", "settled_from": head.id,
             "source_mission": mission_id},
        )
        self.graph.put_edge(requeued.id, head.id, "supersedes")
        return {"settled": "queued", "idea_id": head.id,
                "requeued_id": requeued.id, "mission_id": mission_id}

    def _settle_retire(
        self, mission_id: str, head: Node, replacement: Node,
    ) -> dict | None:
        evidence = [f"mission {mission_id} failed",
                    f"superseded by idea {replacement.id}"]
        retired = self._append_retirement(head, "mission_failed", "agentos", evidence)
        return {"settled": "retired", "idea_id": head.id,
                "retired_id": retired["id"], "mission_id": mission_id,
                "replacement_id": replacement.id}

    def _supersession(self, mission_id: str) -> tuple[str | None, str | None]:
        """``(disposition, reference)`` for a cancel's recorded successor.

        'merged' retires the origin Idea, 'live' leaves it unqueued, and None
        (no reference, a FAILED/CANCELLED successor, or one the graph does not
        know) keeps the ordinary requeue."""
        reference = MissionSettlementProjection(self.graph).superseded_by(mission_id)
        if not reference:
            return None, None
        node = self.graph.get(reference)
        if node is not None and node.type == "Mission":
            return _successor_disposition(self._mission_state(node.id)), reference
        return self._pull_request_disposition(reference), reference

    def _pull_request_disposition(self, url: str) -> str | None:
        if _select_bounded(self.graph, "Receipt", {"effect": "merge", "url": url}, 1):
            return "merged"
        states = {self._mission_state(str(pr.provenance.get("mission") or ""))
                  for pr in _select_bounded(self.graph, "PullRequest", {"url": url}, 20)}
        return "live" if states - {None, "FAILED", "CANCELLED"} else None

    def _successor_blocks(self, mission_id: str) -> bool:
        disposition, _ = self._supersession(mission_id)
        if disposition is not None:
            return disposition == "live"
        # A successor that itself ended without merging protects nothing.
        # Found live 2026-11-10: a cancelled successor kept its Idea in
        # planning for days.
        return any(not self._ended_unmerged(successor)
                   for successor in successor_missions(self.graph, {mission_id}))

    def _ended_unmerged(self, mission_id: str) -> bool:
        state = self._mission_state(mission_id)
        return state == "CANCELLED" or (
            state == "FAILED" and bool(self._recovery_check(mission_id)))

    def _settle_superseded(self, mission_id: str, head: Node, reference: str) -> dict:
        evidence = [f"mission {mission_id} cancelled", f"superseded by {reference}"]
        retired = self._append_retirement(head, "superseded", "agentos", evidence)
        return {"settled": "retired", "idea_id": head.id, "retired_id": retired["id"],
                "mission_id": mission_id, "superseded_by": reference}

    def unsettled_rows(self, rows) -> list[dict]:
        settled = self.settled_failures(rows)
        return [row for row in rows if row['mission_id'] not in settled]

    def settled_failures(self, rows) -> set[str]:
        """Batch lineage only within this board observation; preserve closure rules."""
        from .storage.idea_queue_reads import FailureOrigins
        failed = [row for row in rows if row['state'] == 'FAILED']
        if not failed:
            return set()
        origins = FailureOrigins(self.graph, [self.graph.require(row['mission_id']) for row in failed])
        return {row['mission_id'] for row in failed if self.failure_settled(row, origins=origins)}

    def failure_settled(self, row, *, origins=None) -> bool:
        if row["state"] != "FAILED":
            return False
        mission = self.graph.require(row["mission_id"])
        idea = resolve_origin_idea(origins if origins is not None else self.graph, mission)
        if idea is None:
            return False
        _, ids = self.resolve_lifecycle(idea.id)
        for identity in ids:
            node = self.graph.require(identity)
            if (node.payload.get("settlement_source_mission") == mission.id
                    and node.provenance.get("source_mission") == mission.id
                    and node.provenance.get("creator") == "agentos"
                    and node.provenance.get("settled_from") in ids
                    and node.payload.get("settlement_source_run") == row.get("run_id")
                    and node.payload.get("settlement_source_version") == int(row.get("workflow_version") or 0)):
                return True
        return False

    def _settlement_ready(self, mission_id, idea_id, *, expected_state,
                          expected_head, expected_digest):
        """``(root, head, ids)`` when the mission may settle its Idea now, else None."""
        root, head, ids = self.lifecycle(idea_id)
        # The recovery check is the expensive one; run it after the cheap facts.
        if ((head.id, head.digest) != (expected_head, expected_digest)
                or head.payload.get("status") != "planning"
                or self._mission_state(mission_id) != expected_state
                or expected_state not in {"FAILED", "CANCELLED"}
                or mission_id not in self._family_mission_states(ids)
                or self._successor_blocks(mission_id)
                or self._settlement_active_job(ids)
                or self._pending_planning_reply(ids)
                or self.has_live_family_mission(ids)
                or not self._recovery_check(mission_id)):
            return None
        return root, head, ids

    def _settle_current(self, mission_id, idea_id, *, expected_state,
                        expected_head, expected_digest, blocked_reason):
        ready = self._settlement_ready(mission_id, idea_id, expected_state=expected_state,
                                       expected_head=expected_head, expected_digest=expected_digest)
        if ready is None:
            return None
        root, head, ids = ready
        # A merged sibling delivered only part of an Idea with open
        # requirements, so the failed piece returns the Idea to the queue.
        open_scope = bool(remaining(head.payload))
        disposition, reference = (None, None) if open_scope else self._supersession(mission_id)
        replacement = (None if disposition == "merged" or open_scope
                       else self._settlement_merged_replacement(root, head, ids, mission_id))
        result = (self._settle_superseded(mission_id, head, reference) if disposition == "merged"
                  else self._settle_retire(mission_id, head, replacement) if replacement
                  else self._settle_requeue(mission_id, head, blocked_reason))
        if result:
            self._release_settled_claims(ids, mission_id)
        return result

    def settle_terminal_mission(self, mission_id, *, expected_state, blocked_reason,
                                expected_head=None, expected_digest=None):
        mission = self.graph.get(mission_id)
        idea = resolve_origin_idea(self.graph, mission) if mission else None
        if idea is None:
            return None
        observed, _ = self.resolve_lifecycle(idea.id)
        with self.graph.transaction():
            return self._settle_current(
                mission_id, idea.id, expected_state=expected_state,
                expected_head=expected_head or observed.id,
                expected_digest=expected_digest or observed.digest,
                blocked_reason=blocked_reason)


def _successor_disposition(state: str | None) -> str | None:
    if state == "MERGED":
        return "merged"
    return "live" if state is not None and state not in FINAL_STATES | {"FAILED"} else None
