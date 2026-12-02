"""Product-facing Work projections over the append-only Agent OS graph.

A Work keeps the stable identity of its root Idea. Saved Work revisions are
successor Idea nodes linked with ``supersedes``; planning and Builds continue
through the existing Idea -> Conversation -> Mission lineage.
"""

from __future__ import annotations

import base64
import binascii
import heapq
import json
from itertools import islice

from .attention import build_notification_payload
from .graph import Node
from .intent_trace import (
    WORK_LIFECYCLE_EDGES, build_legacy_work_membership,
    resolve_work_membership, resolve_work_root,
    select_planning_conversation, warn_membership_once,
)
from .memory import prior_art
from .product_copy import consumer_title
from . import product_core
from .product_core import ProductError
from .projections import MissionSettlementProjection
from .service import MissionService, ServiceError

WORK_DEFAULT_LIMIT = product_core.DEFAULT_LIMIT
WORK_MAX_LIMIT = product_core.MAX_LIMIT
WORK_CURSOR_MAX_LENGTH = 2048

_WORK_LINEAGE_NODE_TYPES = {"Idea", "Conversation", "Mission"}
_ACTIONABLE_BUILD_STATES = frozenset({
    "building", "needs_you", "ready_to_review",
})


def _canvas_items(canvas: dict) -> dict[str, dict]:
    return {item["id"]: item for item in canvas["items"]}


def _changed_canvas_ids(before: dict, after: dict) -> set[str]:
    return {key for key in before.keys() | after.keys()
            if before.get(key) != after.get(key)}


def _canvas_changes(document: dict, previous: dict | None) -> dict:
    changes = {
        "previous_revision_number": None,
        "moved": [], "added": [], "removed": [], "annotated": [],
    }
    if previous is None:
        return changes
    before = _canvas_items(previous["canvas"])
    after = _canvas_items(document["canvas"])
    shared = before.keys() & after.keys()
    changes.update({
        "previous_revision_number": previous.get("number", 1),
        "added": sorted(after.keys() - before.keys()),
        "removed": sorted(before.keys() - after.keys()),
        "moved": sorted(key for key in shared if
                        (before[key]["x"], before[key]["y"]) !=
                        (after[key]["x"], after[key]["y"])),
        "annotated": sorted(key for key in shared if
                            before[key].get("note") != after[key].get("note")),
    })
    return changes


class WorkProductError(ProductError):
    pass


def _text(value: object, limit: int, fallback: str = "") -> str:
    value = str(value or "").strip()
    return value[:limit] if value else fallback


def _repository(root: object = "", slug: object = "") -> dict[str, str | None]:
    return product_core.repository(root, slug)


def _work_id(kind: str, node_id: str) -> str:
    return f"{kind}-{node_id}"


def _parse_work_id(work_id: str) -> tuple[str, str]:
    for kind in ("idea", "conversation", "build"):
        prefix = f"{kind}-"
        if work_id.startswith(prefix) and len(work_id) > len(prefix):
            return kind, work_id[len(prefix):]
    raise WorkProductError("work.not_found", "Work does not exist")


def _build_status(
    row: dict, open_decision: dict | None = None,
) -> tuple[str, str]:
    """Project one Mission row with the resolved shared attention fact."""
    if row.get('publication_pending'):
        return 'ready_to_review', product_core.BUILD_STATE_LABELS['ready_to_review']
    state = str(row.get("state") or "")
    displayed = str(row.get("displayed_state") or state)
    key = product_core.build_state(
        raw_state=state, displayed_state=displayed,
        merged=row.get("merged") is True, open_decision=open_decision)
    return key, product_core.BUILD_STATE_LABELS[key]


def _related_build_priority(row: dict) -> tuple[bool, str, str]:
    """Prefer the latest actionable Build, with a stable latest fallback."""
    return (
        str(row.get("status") or "") in _ACTIONABLE_BUILD_STATES,
        str(row.get("updated_at") or ""),
        str(row.get("build_id") or ""),
    )


def _current_related_build(builds: list[dict]) -> dict | None:
    return max(builds, key=_related_build_priority, default=None)


class WorkProduct:
    """Bounded stable Work projection and append-only revision facade."""

    def __init__(self, service: MissionService):
        self.service, self.graph = service, service.graph
        self._settlement: MissionSettlementProjection | None = None
        self._work_settlements = {}

    @staticmethod
    def parse_limit(value: object = None) -> int:
        return product_core.parse_limit(
            value, error=WorkProductError, code="work.limit_invalid",
            default=WORK_DEFAULT_LIMIT, maximum=WORK_MAX_LIMIT)

    @staticmethod
    def _parse_cursor(value: object = None) -> dict | None:
        if value is None:
            return None
        if (not isinstance(value, str) or not value
                or len(value) > WORK_CURSOR_MAX_LENGTH):
            raise WorkProductError(
                "work.cursor_invalid", "cursor is invalid")
        try:
            padding = "=" * (-len(value) % 4)
            raw = base64.b64decode(
                (value + padding).encode(), altchars=b"-_", validate=True)
            if len(raw) > WORK_CURSOR_MAX_LENGTH:
                raise ValueError
            payload = json.loads(raw)
            if (not isinstance(payload, dict)
                    or set(payload) != {
                        "v", "snapshot_node_rowid", "snapshot_edge_id",
                        "updated_at", "work_id",
                    }
                    or payload["v"] != 2
                    or not isinstance(payload["snapshot_node_rowid"], int)
                    or payload["snapshot_node_rowid"] < 0
                    or not isinstance(payload["snapshot_edge_id"], int)
                    or payload["snapshot_edge_id"] < 0
                    or not isinstance(payload["updated_at"], str)
                    or not payload["updated_at"]
                    or not isinstance(payload["work_id"], str)
                    or not payload["work_id"]):
                raise ValueError
            return payload
        except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError,
                binascii.Error):
            raise WorkProductError(
                "work.cursor_invalid", "cursor is invalid") from None

    @staticmethod
    def _cursor(candidate: dict, snapshot: dict) -> str:
        payload = json.dumps({
            "v": 2,
            **snapshot,
            "updated_at": candidate["updated_at"],
            "work_id": candidate["work_id"],
        }, separators=(",", ":"), sort_keys=True).encode()
        return base64.urlsafe_b64encode(payload).decode().rstrip("=")

    def list(self, *, limit: object = None, cursor: object = None) -> dict:
        limit = self.parse_limit(limit)
        parsed_cursor = self._parse_cursor(cursor)
        decisions = self._resolved_open_decisions()
        snapshot = (
            {
                "snapshot_node_rowid":
                    parsed_cursor["snapshot_node_rowid"],
                "snapshot_edge_id": parsed_cursor["snapshot_edge_id"],
            }
            if parsed_cursor is not None else self._snapshot()
        )
        cursor_key = (
            (parsed_cursor["updated_at"], parsed_cursor["work_id"])
            if parsed_cursor is not None else None
        )
        candidates, total, context = self._list_candidates(
            limit, cursor_key=cursor_key, snapshot=snapshot)
        context["open_decisions"] = decisions
        rows = [self._project_candidate(candidate, context)
                for candidate in candidates[:limit]]
        has_more = len(candidates) > limit
        pagination = {
            "limit": limit, "returned": len(rows),
            "total": total, "truncated": total > len(rows),
        }
        if has_more and rows:
            pagination["next_cursor"] = self._cursor(
                candidates[limit - 1], snapshot)
        return {
            "work": rows,
            "pagination": pagination,
        }

    def _snapshot(self) -> dict:
        from .storage.work_reads import snapshot
        return snapshot(self.graph)

    def _work_graph(self, snapshot: dict, *, native_facts=None) -> dict:
        """Build the shared binding-first, snapshot-bounded membership map."""
        from .storage.work_reads import facts
        node_rows, lifecycle_edges, mission_event_activity = (
            native_facts if native_facts is not None else facts(self.graph, snapshot, WORK_LIFECYCLE_EDGES))
        snapshot_nodes = [
            Node(
                id=row["id"], type=row["type"],
                schema_version=row["schema_version"],
                payload=json.loads(row["payload"]),
                provenance=json.loads(row["provenance"]),
                digest=row["digest"], created_at=row["created_at"],
            )
            for row in node_rows
        ]
        ideas = [node for node in snapshot_nodes if node.type == "Idea"]
        conversations = [
            node for node in snapshot_nodes if node.type == "Conversation"]
        missions = [
            node for node in snapshot_nodes if node.type == "Mission"]
        nodes = {
            node.id: node for node in (*ideas, *conversations, *missions)}
        # Operational rows do not determine membership or cursor order.
        # Load them only after selecting the visible Work references.
        row_by_mission = {}
        edge_facts = [(str(edge["src"]), str(edge["dst"]), str(edge["type"]))
                      for edge in lifecycle_edges]
        membership = build_legacy_work_membership(nodes.values(), edge_facts)
        find = membership["find"]
        older, newer = membership["older"], membership["newer"]
        roots_by_component = membership["roots"]

        def chain_base(node_id: str) -> str:
            seen, current = set(), node_id
            while older.get(current) and current not in seen:
                seen.add(current)
                current = sorted(older[current])[0]
            return current

        def chain_head(node_id: str) -> str:
            seen, current = set(), node_id
            while newer.get(current) and current not in seen:
                seen.add(current)
                current = sorted(newer[current])[-1]
            return current

        comp_has_idea = {find(idea.id) for idea in ideas}
        comp_has_mission = set()
        for mission in missions:
            comp_has_mission.add(find(mission.id))

        conversation_activity: dict[str, str] = {}
        for node in conversations:
            root_id = chain_base(node.id)
            if node.created_at > conversation_activity.get(root_id, ""):
                conversation_activity[root_id] = node.created_at

        def node_activity(node: Node) -> str:
            if node.type == "Mission":
                return max(
                    node.created_at,
                    mission_event_activity.get(node.id, ""),
                )
            if node.type == "Conversation":
                return conversation_activity.get(
                    chain_base(node.id), node.created_at)
            return node.created_at

        proposers: dict[str, list[str]] = {}
        for src, dst, edge_type in edge_facts:
            if edge_type != "proposes":
                continue
            if nodes.get(src) is not None and nodes[src].type == "Conversation":
                proposers.setdefault(dst, []).append(src)
            elif nodes.get(dst) is not None and nodes[dst].type == "Conversation":
                proposers.setdefault(src, []).append(dst)

        target_by_node: dict[str, str] = {}
        binding_nodes = set()
        for node in (*conversations, *missions):
            candidates = [nodes[node_id] for node_id in proposers.get(node.id, [])]
            if node.type == "Mission" and not candidates:
                candidate_id = node.provenance.get("conversation")
                candidate = nodes.get(candidate_id)
                if candidate is not None and candidate.type == "Conversation":
                    candidates = [candidate]
            conversation = select_planning_conversation(
                candidates, lambda candidate: nodes[chain_head(candidate.id)])
            component = find(node.id)
            legacy = roots_by_component.get(component)
            resolution = resolve_work_membership(
                self.graph, node, conversation=conversation,
                snapshot_nodes=nodes, snapshot_older=older,
                legacy_root=legacy)
            root, bound = resolution["root"], resolution["binding"]
            if root is None or root.id not in nodes:
                continue
            target_by_node[node.id] = root.id
            if bound is not None:
                binding_nodes.add(node.id)
            conflict = resolution["conflict"]
            if bound is None or conflict is None:
                continue
            owner = resolution["binding_owner"]
            warn_membership_once(
                (node.type, node.id, owner.id, bound.id, conflict.id),
                f"product projection data health: {node.type} {node.id} "
                f"uses {owner.type} {owner.id} work_binding resolving to "
                f"idea-{bound.id} but its "
                f"lifecycle edges resolve to idea-{conflict.id}; "
                "the binding remains authoritative")
        comp_activity: dict[str, str] = {}
        bound_activity: dict[str, str] = {}
        for node in nodes.values():
            if node.type == "Conversation" and node.payload.get("status") == "failed":
                continue
            stamp = node_activity(node)
            target_id = target_by_node.get(node.id)
            bucket = bound_activity if node.id in binding_nodes else comp_activity
            key = target_id if node.id in binding_nodes else find(node.id)
            if stamp > bucket.get(key, ""):
                bucket[key] = stamp

        members_by_root = {}
        for node in (*conversations, *missions):
            target = target_by_node.get(node.id)
            if target is not None and not newer.get(node.id) and not (
                    node.type == 'Conversation' and node.payload.get('status') == 'failed'):
                members_by_root.setdefault((target, node.type), []).append(node)
        for members in members_by_root.values():
            members.sort(key=lambda node: node.id)
        return {
            "nodes": nodes, "ideas": ideas, "conversations": conversations,
            "members_by_root": members_by_root,
            "missions": missions, "find": find, "older": older,
            "chain_base": chain_base, "chain_head": chain_head,
            "newer": newer, "node_activity": node_activity,
            "comp_has_idea": comp_has_idea,
            "comp_has_mission": comp_has_mission,
            "target_by_node": target_by_node,
            "binding_nodes": binding_nodes,
            "comp_activity": comp_activity,
            "bound_activity": bound_activity,
            "roots_by_component": roots_by_component,
            "row_by_mission": row_by_mission,
            "conversation_activity": conversation_activity,
        }

    def _members(self, g: dict, root: Node, wanted: str) -> list[Node]:
        """Return current members assigned by the shared resolver."""
        if 'members_by_root' in g:
            return g['members_by_root'].get((root.id, wanted), [])
        pool = g["conversations"] if wanted == "Conversation" else g["missions"]
        newer, target_by_node = g["newer"], g["target_by_node"]
        members = []
        for node in pool:
            if newer.get(node.id):
                continue
            if wanted == "Conversation" and node.payload.get("status") == "failed":
                continue
            if target_by_node.get(node.id) == root.id:
                members.append(node)
        return sorted(members, key=lambda node: node.id)

    def _list_candidates(
        self, limit: int, *, cursor_key: tuple[str, str] | None = None,
        snapshot: dict | None = None,
        prepared: dict | None = None, load_rows: bool = True,
    ) -> tuple[list[dict], int, dict]:
        """Rank bounded Work references under one graph snapshot."""
        snapshot = snapshot or self._snapshot()
        if prepared is None:
            from .storage.work_observation import select
            candidates, total, context = select(self, snapshot, limit, cursor_key)
            self._hydrate_work_rows(candidates[:limit], context)
            return candidates, total, context
        g = prepared
        nodes, find = g["nodes"], g["find"]
        older, chain_head = g["older"], g["chain_head"]
        comp_has_idea, comp_has_mission = g["comp_has_idea"], g["comp_has_mission"]
        target_by_node, comp_activity = g["target_by_node"], g["comp_activity"]
        bound_activity = g["bound_activity"]
        conversation_activity = g["conversation_activity"]
        node_activity = g["node_activity"]

        idea_roots = {root.id: root for root in g["roots_by_component"].values()}
        idea_roots.update({root_id: nodes[root_id]
                           for root_id in target_by_node.values()})
        idea_roots = [root for root in idea_roots.values()
                      if nodes[chain_head(root.id)].payload.get("status") != "retired"]
        def root_activity(root):
            fallback = g["roots_by_component"].get(find(root.id))
            lineage = (comp_activity.get(find(root.id), root.created_at)
                       if fallback is not None and fallback.id == root.id
                       else root.created_at)
            return max(lineage, bound_activity.get(root.id, ""))
        root_stream = sorted(
            ((root_activity(root),
              _work_id("idea", root.id), "idea", root.id)
             for root in idea_roots),
            key=lambda entry: (entry[0], entry[1]), reverse=True)

        conversation_roots = [
            node for node in g["conversations"] if not older.get(node.id)]
        conv_stream = []
        for root in conversation_roots:
            component = find(root.id)
            head = nodes[chain_head(root.id)]
            if (root.id in target_by_node or head.id in target_by_node
                    or component in comp_has_idea
                    or component in comp_has_mission):
                continue
            conv_stream.append((
                conversation_activity.get(root.id, head.created_at),
                _work_id("conversation", head.id),
                "conversation", head.id))
        conv_stream.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)

        # Rank by append-only Mission/Event activity rather than the mutable
        # operational timestamp so a cursor can replay the exact snapshot.
        mission_stream = [
            (node_activity(mission), _work_id("build", mission.id),
             "build", mission.id)
            for mission in g["missions"]
            if mission.id not in target_by_node
            and find(mission.id) not in comp_has_idea
        ]
        mission_stream.sort(
            key=lambda entry: (entry[0], entry[1]), reverse=True)

        total = len(idea_roots) + len(conv_stream) + len(mission_stream)
        if cursor_key is not None:
            root_stream = [
                row for row in root_stream if (row[0], row[1]) < cursor_key]
            conv_stream = [
                row for row in conv_stream if (row[0], row[1]) < cursor_key]
            mission_stream = [
                row for row in mission_stream if (row[0], row[1]) < cursor_key]
        merged = heapq.merge(
            root_stream, conv_stream, mission_stream, reverse=True)
        candidates = [
            {"kind": kind, "id": ref_id, "work_id": work_id,
             "updated_at": stamp}
            for stamp, work_id, kind, ref_id in islice(merged, limit + 1)
        ]
        context = {"row_by_mission": g["row_by_mission"], "graph": g}
        if load_rows:
            self._hydrate_work_rows(candidates[:limit], context)
        return candidates, total, context

    def _hydrate_work_rows(self, candidates, context):
        from .storage.work_reads import mission_rows as native_rows
        from .storage.summary_reads import facts
        g = context['graph']
        selected = set()
        for candidate in candidates:
            if candidate['kind'] == 'build':
                selected.add(candidate['id'])
            elif candidate['kind'] == 'idea':
                selected.update(node.id for node in self._members(g, g['nodes'][candidate['id']], 'Mission'))
        rows = native_rows(self.graph, sorted(selected))
        context['row_by_mission'] = {row['mission_id']: row for row in rows}
        rows.extend(dict(mission_id=identity, state=None, run_id=None) for identity in selected
                    if identity not in context['row_by_mission'])
        for offset in range(0, len(rows), 1000):
            self._work_settlements.update({identity: value['settlement']
                for identity, value in facts(self.graph, rows[offset:offset+1000]).items()})

    def _project_candidate(self, candidate: dict, context: dict) -> dict:
        """Materialize one selected candidate into its summary row."""
        node = context['graph']['nodes'].get(candidate['id']) or self.graph.require(candidate["id"])
        if candidate["kind"] == "idea":
            return self._root_summary(candidate, context, root=node)
        if candidate["kind"] == "conversation":
            turns = list(node.payload.get("turns") or [])
            item = {
                "conversation_id": node.id,
                "idea": str(turns[0].get("text") or "") if turns else "",
                "updated_at": candidate["updated_at"],
            }
            return self._conversation_summary(item, node=node)
        row = self._mission_status_row(node, context["row_by_mission"])
        row["repository"] = node.payload.get("repository") or {}
        return self._build_summary(row, context["open_decisions"])

    def _root_summary(
        self, candidate: dict, context: dict, *, root: Node,
    ) -> dict:
        """Bounded Idea-root list row without detail-only services."""
        g = context["graph"]
        head = g["nodes"][g["chain_head"](root.id)]
        member_conversations = self._members(g, root, "Conversation")
        revision_node = self._bound_revision(g, member_conversations, root)
        if revision_node is None and head.payload.get("status") == "planning":
            predecessors = [g["nodes"][node_id]
                            for node_id in g["older"].get(head.id, [])
                            if g["nodes"][node_id].type == "Idea"]
            revision_node = predecessors[0] if len(predecessors) == 1 else head
        revision_node = revision_node or head
        result = self._idea_detail(
            revision_node, stable_work_id=candidate["work_id"])
        row_by_mission = context["row_by_mission"]
        missions = [
            mission for mission in self._members(g, root, "Mission")
            if mission.id in row_by_mission
        ]
        conversations = member_conversations
        related_builds = sorted(
            (self._build_ref(
                self._mission_status_row(mission, row_by_mission),
                context["open_decisions"])
             for mission in missions),
            key=_related_build_priority, reverse=True)
        selected_build = _current_related_build(related_builds)
        if selected_build:
            result["status"] = selected_build["status"]
            result["status_label"] = selected_build["status_label"]
            if selected_build.get("attention"):
                result["attention"] = selected_build["attention"]
        elif conversations:
            result.update({
                "status": "planning", "status_label": "Getting ready",
                "source_ref": self._source_ref(
                    "conversation", conversations[-1]),
            })
        elif (head.payload.get("status") == "planning"
              or self.service.active_idea_planning_job(root.id) is not None):
            result.update({
                "status": "planning", "status_label": "Getting ready"})
        result["updated_at"] = candidate["updated_at"]
        result["related_builds"] = related_builds
        return self._summary(result)

    def _mission_status_row(self, mission: Node, row_by_mission: dict) -> dict:
        """The summary status facts of one Mission without `service.show`."""
        row = row_by_mission.get(mission.id) or {}
        settlement = self._work_settlements.get(mission.id)
        if settlement is None:
            settlement = self._settlement_projection().settlement(
                mission.id, row.get("state"), row.get("run_id"))
        from .build_delivery import endpoint
        publication_pending = settlement.merged and endpoint(mission.payload) == 'live' and not self.service._receipt_for(row.get('run_id'), 'deploy')
        return {
            'publication_pending': publication_pending,
            "mission_id": mission.id,
            "goal": mission.payload.get("goal"),
            "state": row.get("state"),
            "displayed_state": settlement.displayed_state,
            "merged": settlement.merged,
            "decision_id": row.get("decision_id"),
            "updated_at": row.get("updated_at"),
        }

    def _settlement_projection(self) -> MissionSettlementProjection:
        if self._settlement is None:
            self._settlement = MissionSettlementProjection(self.graph)
        return self._settlement

    def get(self, work_id: str) -> dict:
        kind, node_id = _parse_work_id(work_id)
        node = self.graph.get(node_id)
        expected = {
            "idea": "Idea", "conversation": "Conversation", "build": "Mission",
        }[kind]
        if node is None or node.type != expected:
            raise WorkProductError("work.not_found", "Work does not exist")
        if kind == "conversation":
            return self._conversation_detail(node)
        decisions = self._resolved_open_decisions()
        if kind == "idea":
            try:
                root, _, _ = self.service.idea_lifecycle(node.id)
            except ServiceError:
                raise WorkProductError(
                    "work.not_found", "Work does not exist") from None
            return self._root_detail(root, decisions)
        return self._build_detail(node, decisions)

    @staticmethod
    def creation_document(text: object, tags: object = None) -> dict:
        """The exact saved document, also used to bind delegated creation."""
        clean_text = str(text or "").strip()
        normalized_tags = list(tags or []) if isinstance(tags, (list, tuple)) else tags
        return {
            "schema_version": 1,
            "number": 1,
            "title": _text(clean_text, 160, "Untitled Work"),
            "note": {
                "sections": [{
                    "heading": "What we’re working on",
                    "body": clean_text,
                }],
                "draft_question": "",
            },
            "canvas": {"view": "note", "items": []},
            "constraints": [str(tag) for tag in normalized_tags or []],
            "accepted_suggestions": [],
            "references": [],
        }

    def create(self, *, text: object, repo_root: object,
               actor: object = "brian", tags: object = None) -> dict:
        document = self.creation_document(text, tags)
        raw = self.service.queue_idea(
            self._planning_text(document), str(repo_root or ""),
            str(actor or "brian"), tags=tags, work_revision=document)
        return self.get(_work_id("idea", str(raw["id"])))

    def revise(
        self, work_id: str, *, base_revision_digest: object,
        title: object = None, content: object = None, actor: object = "brian",
    ) -> dict:
        root, head = self._mutable_head(work_id)
        document = self._document(head)
        if title is not None:
            document["title"] = _text(title, 160, "Untitled Work")
        if content is not None:
            if not isinstance(content, dict):
                raise WorkProductError(
                    "work.content_invalid", "content must be an object")
            note = dict(document.get("note") or {})
            if "sections" in content:
                note["sections"] = self._normalized_sections(
                    content.get("sections"))
            if "draft_question" in content:
                note["draft_question"] = _text(
                    content.get("draft_question"), 10_000)
            document["note"] = note
            if "canvas" in content:
                document["canvas"] = self._normalized_canvas(
                    content.get("canvas"))
        base_revision_digest = self._merge_canvas_save(
            head, document, base_revision_digest, title, content)
        document["number"] = int(document.get("number") or 1) + 1
        payload = {
            **dict(head.payload),
            "text": self._planning_text(document),
            "work_revision": document,
            "status": "queued",
        }
        try:
            self.service.append_idea_revision(
                root.id, expected_digest=str(base_revision_digest or ""),
                payload=payload, actor=str(actor or "brian"), operation="save")
        except ServiceError as exc:
            self._raise_service(exc)
        return self.get(_work_id("idea", root.id))

    def accept_suggestion(
        self, work_id: str, suggestion_id: str, *,
        base_revision_digest: object, actor: object = "brian",
    ) -> dict:
        root, head = self._mutable_head(work_id)
        suggestion = next(
            (row for row in self._suggestions(head)
             if row["id"] == suggestion_id), None)
        if suggestion is None:
            raise WorkProductError(
                "work.suggestion_not_found", "Suggestion is not available")
        document = self._document(head)
        accepted = list(document.get("accepted_suggestions") or [])
        if not any(row.get("id") == suggestion_id for row in accepted):
            accepted.append({
                "id": suggestion["id"],
                "text": suggestion["text"],
                "source_ref": suggestion["source_ref"],
                "anchor": suggestion["anchor"],
            })
        document["accepted_suggestions"] = accepted
        document["number"] = int(document.get("number") or 1) + 1
        payload = {
            **dict(head.payload),
            "text": self._planning_text(document),
            "work_revision": document,
            "status": "queued",
        }
        try:
            self.service.append_idea_revision(
                root.id, expected_digest=str(base_revision_digest or ""),
                payload=payload, actor=str(actor or "brian"),
                operation="accept_suggestion",
                provenance={"suggestion_source": suggestion["source_ref"]["id"]})
        except ServiceError as exc:
            self._raise_service(exc)
        return {"work": self.get(_work_id("idea", root.id)),
                "undo_available": True}

    def undo(
        self, work_id: str, *, base_revision_digest: object,
        actor: object = "brian",
    ) -> dict:
        root, head = self._mutable_head(work_id)
        predecessor = self._predecessor(head)
        canvas_only = self._canvas_only_save(head, predecessor)
        if (predecessor is None or not (
                canvas_only
                or head.provenance.get("work_operation") == "accept_suggestion")):
            raise WorkProductError(
                "work.undo_unavailable", "There is no unambiguous revision to restore")
        restored = self._document(predecessor)
        current = self._document(head)
        if canvas_only:
            restored = {**current, "canvas": restored["canvas"]}
        restored["number"] = int(current.get("number") or 1) + 1
        payload = {
            **dict(head.payload),
            "text": self._planning_text(restored),
            "work_revision": restored,
            "status": "queued",
        }
        try:
            self.service.append_idea_revision(
                root.id, expected_digest=str(base_revision_digest or ""),
                payload=payload, actor=str(actor or "brian"), operation="undo",
                provenance={"reverts": head.id})
        except ServiceError as exc:
            self._raise_service(exc)
        return self.get(_work_id("idea", root.id))

    def handle_target(
        self, work_id: str, *, revision_digest: object = None,
    ) -> dict:
        kind, node_id = _parse_work_id(work_id)
        if kind != "idea":
            detail = self.get(work_id)
            builds = list(detail.get("related_builds") or [])
            if build := _current_related_build(builds):
                return {"kind": "build", "build": build}
            raise WorkProductError(
                "work.handle_not_actionable", "This Work has no available action")
        try:
            root, head, _ = self.service.idea_lifecycle(node_id)
        except ServiceError as exc:
            if exc.code in {"idea.not_found", "idea.wrong_type"}:
                raise WorkProductError(
                    "work.not_found", "Work does not exist") from None
            raise
        detail = self._root_detail(root, self._resolved_open_decisions())
        builds = list(detail.get("related_builds") or [])
        if build := _current_related_build(builds):
            return {"kind": "build", "build": build}
        active_job = self.service.active_idea_planning_job(root.id)
        if active_job is not None:
            return {
                "kind": "planning", "conversation_id": None,
                "job_id": active_job["job_id"],
                "work_id": _work_id("idea", root.id),
            }
        conversations = self._members(
            self._work_graph(self._snapshot()), root, "Conversation")
        if conversations:
            current = max(conversations, key=lambda node: node.id)
            return {"kind": "planning", "conversation_id": current.id,
                    "work_id": _work_id("idea", root.id)}
        expected = str(revision_digest or "")
        if not expected or expected != head.digest:
            raise WorkProductError("work.revision_conflict", {
                "revision_id": head.id, "revision_digest": head.digest,
                "number": self._document(head).get("number", 1),
            })
        if head.payload.get("status") != "queued":
            raise WorkProductError(
                "work.handle_not_actionable", "This Work has no available action")
        return {
            "kind": "plan_queued_idea", "idea_id": head.id,
            "work_id": _work_id("idea", root.id),
            "revision": {
                "id": head.id, "digest": head.digest,
                "number": self._document(head).get("number", 1),
            },
        }

    def work_binding(self, idea_id: str) -> dict:
        root, head, _ = self.service.idea_lifecycle(idea_id)
        return {
            "work_id": _work_id("idea", root.id),
            "revision_id": head.id,
            "revision_digest": head.digest,
        }

    def _mutable_head(self, work_id: str) -> tuple[Node, Node]:
        kind, node_id = _parse_work_id(work_id)
        if kind != "idea":
            raise WorkProductError("work.read_only", "Only Idea-backed Work is editable")
        node = self.graph.get(node_id)
        if node is None or node.type != "Idea":
            raise WorkProductError("work.not_found", "Work does not exist")
        try:
            root, head, _ = self.service.idea_lifecycle(node.id)
        except ServiceError as exc:
            self._raise_service(exc)
        return root, head

    def _idea_roots(self) -> list[Node]:
        roots = []
        for node in self.graph.iter_type("Idea"):
            older = [
                other for _, other in self.graph.neighbors(
                    node.id, edge_type="supersedes", direction="out")
                if other.type == "Idea"
            ]
            if not older:
                roots.append(node)
        return roots

    def _root_detail(
        self, root: Node, decisions: dict[str, dict],
    ) -> dict:
        from .storage.work_observation import context
        g = context(self, self._snapshot())
        head = g["nodes"][g["chain_head"](root.id)]
        conversations = self._members(g, root, "Conversation")
        revision_node = self._bound_revision(g, conversations, root)
        if revision_node is None and head.payload.get("status") == "planning":
            predecessors = [g["nodes"][node_id]
                            for node_id in g["older"].get(head.id, [])
                            if g["nodes"][node_id].type == "Idea"]
            revision_node = predecessors[0] if len(predecessors) == 1 else head
        revision_node = revision_node or head
        result = self._idea_detail(
            revision_node, stable_work_id=_work_id("idea", root.id))
        member_missions = self._members(g, root, "Mission")
        related_builds = self._related_builds(member_missions, decisions)
        selected_build = _current_related_build(related_builds)
        if selected_build:
            for key in ("status", "status_label", "updated_at"):
                result[key] = selected_build[key]
        elif conversations:
            result.update({
                "status": "planning", "status_label": "Getting ready",
                "updated_at": conversations[-1].created_at,
                "source_ref": self._source_ref("conversation", conversations[-1]),
            })
        elif (head.payload.get("status") == "planning"
              or self.service.active_idea_planning_job(root.id) is not None):
            result.update({
                "status": "planning", "status_label": "Getting ready",
                "updated_at": head.created_at,
            })
        result["related_builds"] = related_builds
        result["suggestions"] = (
            self._suggestions(head, exclude_ids={
                mission.id for mission in member_missions
            }) if result["status"] == "note" else [])
        result["undo_available"] = (
            result["status"] == "note"
            and head.provenance.get("work_operation") == "accept_suggestion")
        result["canvas_undo_available"] = (
            result["status"] == "note"
            and self._canvas_only_save(head, self._predecessor(head)))
        result["handoff"] = {
            "eligible": result["status"] == "note",
            "revision": result["revision"],
            "repository": result["repository"],
            "constraints": list(result["content"].get("constraints") or []),
            "accepted_suggestions": list(
                result["content"].get("accepted_suggestions") or []),
            "references": list(result["content"].get("references") or []),
        }
        return result

    def _bound_revision(
        self, g: dict, conversations: list[Node], root: Node,
    ) -> Node | None:
        """A displayed revision that belongs to the authoritative Work."""
        for conversation in reversed(conversations):
            binding = conversation.payload.get("work_binding")
            revision_id = (
                binding.get("revision_id") if isinstance(binding, dict)
                else None)
            revision = g["nodes"].get(revision_id)
            if revision is not None and revision.type == "Idea":
                revision_root = resolve_work_root(
                    self.graph, revision.id, snapshot_nodes=g["nodes"],
                    snapshot_older=g["older"])
                if revision_root is not None and revision_root.id == root.id:
                    return revision
            if (revision is not None and revision.type == "Idea"
                    and g["find"](revision.id) == g["find"](root.id)):
                return revision
            if g["target_by_node"].get(conversation.id) == root.id:
                return g["nodes"][g["chain_head"](root.id)]
        return None

    @staticmethod
    def _summary(detail: dict) -> dict:
        return {
            key: detail[key] for key in (
                "work_id", "title", "repository", "status", "status_label",
                "updated_at", "source_ref", "related_builds", "revision")
        }

    @staticmethod
    def _source_ref(kind: str, node: Node) -> dict[str, str]:
        return {"id": node.id, "kind": kind}

    def _idea_summary(
        self, item: dict, *, node: Node | None = None,
        stable_work_id: str | None = None,
    ) -> dict:
        node = node or self.graph.require(str(item["idea_id"]))
        return {
            "work_id": stable_work_id or _work_id("idea", node.id),
            "title": consumer_title(
                item.get("text"), fallback="Untitled Work"),
            "repository": _repository(item.get("repository_root")),
            "status": "note", "status_label": "Note",
            "updated_at": node.created_at,
            "source_ref": self._source_ref("idea", node),
            "related_builds": [],
        }

    def _conversation_summary(
        self, item: dict, *, node: Node | None = None,
    ) -> dict:
        node = node or self.graph.require(str(item["conversation_id"]))
        return {
            "work_id": _work_id("conversation", node.id),
            "title": consumer_title(
                item.get("idea"), fallback="Untitled Work"),
            "repository": self._repository_for(node),
            "status": "planning", "status_label": "Getting ready",
            "updated_at": str(item.get("updated_at") or node.created_at),
            "source_ref": self._source_ref("conversation", node),
            "related_builds": [],
        }

    def _build_summary(
        self, item: dict, decisions: dict[str, dict],
    ) -> dict:
        node = self.graph.require(str(item["mission_id"]))
        decision = decisions.get(str(item["mission_id"]))
        status, label = _build_status(item, decision)
        attention = self._attention_payload(item, decision)
        repository = item.get("repository") or {}
        return {
            "work_id": _work_id("build", node.id),
            "title": consumer_title(
                item.get("goal"), fallback="Untitled Work"),
            "repository": _repository(
                repository.get("root"), repository.get("slug")),
            "status": status, "status_label": label,
            "updated_at": str(item.get("updated_at") or node.created_at),
            "source_ref": self._source_ref("build", node),
            "related_builds": [self._build_ref(item, decisions)],
            **({"attention": attention} if attention else {}),
        }

    def _attention_payload(
        self, row: dict, decision: dict | None,
    ) -> dict | None:
        """Expose one live semantic notification contract per attention episode."""
        if decision is None:
            return None
        payload = decision
        evidence = payload.get("evidence_pack") or {}
        return build_notification_payload(
            action="Review the decision",
            reason=payload.get("why_now") or payload.get("question"),
            consequence=(
                "Work on the affected goal remains blocked until it is resolved."
            ),
            recommendation=(
                evidence.get("action") or "Review the evidence and choose."
            ),
            affected_goal=(
                payload.get("mission_goal") or row.get("goal")
                or payload.get("title")
            ),
            controls=("Review", "Revise", "Defer"),
            title=payload.get("title") or "Agent OS decision",
            episode_id=str(payload["decision_id"]),
            build_id=_work_id("build", str(row["mission_id"])),
        )

    def _idea_detail(
        self, node: Node, *, stable_work_id: str | None = None,
    ) -> dict:
        payload = dict(node.payload)
        document = self._document(node)
        predecessor = self._predecessor(node)
        result = self._idea_summary({
            "idea_id": node.id,
            "text": document["title"],
            "repository_root": payload.get("repository_root"),
        }, node=node, stable_work_id=stable_work_id)
        if isinstance(payload.get("work_revision"), dict):
            result["title"] = consumer_title(
                document["title"], fallback="Untitled Work", limit=160,
                authored=True)
        result["revision"] = {
            "id": node.id, "digest": node.digest,
            "number": document.get("number", 1),
            "updated_at": node.created_at,
        }
        result["content"] = {
            "format": "note",
            "sections": list((document.get("note") or {}).get("sections") or []),
            "draft_question": str(
                (document.get("note") or {}).get("draft_question") or ""),
            "canvas": dict(document.get("canvas") or {
                "view": "note", "items": []}),
            "canvas_changes": _canvas_changes(
                document, self._document(predecessor) if predecessor else None),
            "constraints": list(document.get("constraints") or []),
            "accepted_suggestions": list(
                document.get("accepted_suggestions") or []),
            "references": list(document.get("references") or []),
        }
        if (result["status"] == "note"
                and result["content"]["canvas"].get("view") == "canvas"):
            result["status_label"] = "Canvas"
        return result

    def _conversation_detail(self, node: Node) -> dict:
        turns = list(node.payload.get("turns") or [])
        opening = next((_text(turn.get("text"), 10_000)
                        for turn in turns if turn.get("role") != "oracle"), "")
        latest = next((_text(turn.get("text"), 10_000)
                       for turn in reversed(turns)
                       if turn.get("role") == "oracle"), "")
        result = {
            **self._conversation_summary({
                "conversation_id": node.id, "idea": opening,
                "updated_at": node.created_at,
            }, node=node),
            "content": {
                "format": "note",
                "sections": [
                    {"heading": "What we’re working on",
                     "body": opening or "This Work has no description."},
                    {"heading": "Latest suggestion",
                     "body": latest or "No suggestion has been recorded yet."},
                    {"heading": "What must stay true", "items": [
                        "The recorded planning conversation remains authoritative."]},
                ],
            },
        }
        binding = node.payload.get("work_binding")
        if isinstance(binding, dict):
            result["work_binding"] = dict(binding)
        return result

    def _build_detail(self, node: Node, decisions: dict[str, dict]) -> dict:
        try:
            detail = self.service.show(node.id)
        except (KeyError, ServiceError):
            raise WorkProductError(
                "work.not_found", "Work does not exist") from None
        row = {
            "mission_id": node.id, "goal": detail.get("goal"),
            "repository": node.payload.get("repository") or {},
            "state": detail.get("state"),
            "displayed_state": detail.get("displayed_state"),
            "merged": detail.get("merged"),
            "decision_id": detail.get("decision_id"),
            "updated_at": detail.get("updated_at"),
        }
        result = self._build_summary(row, decisions)
        sentence = {
            "building": "Agent OS is handling this Work.",
            "needs_you": "Agent OS needs your choice before it can continue.",
            "ready_to_review": "The result is ready for you to review.",
            "finished": "This Work is finished.",
            "couldnt_finish": "Agent OS couldn’t finish this Work.",
            "stopped": "This Work was stopped.",
        }[result["status"]]
        if result["status"] == "finished":
            from .completion_view import summary
            completion = summary(detail.get("outcome_receipt"))
            if completion:
                sentence = completion["summary"]
        result["content"] = {
            "format": "note",
            "sections": [
                {"heading": "What we’re working on",
                 "body": _text(detail.get("goal"), 10_000,
                               "This Work has no description.")},
                {"heading": "What’s happening", "body": sentence},
                {"heading": "What must stay true", "items": [
                    "The recorded result remains the source of truth."]},
            ],
        }
        binding = node.payload.get("work_binding")
        if isinstance(binding, dict):
            result["work_binding"] = dict(binding)
        return result

    def _connected_nodes(self, start: Node, wanted: str):
        seen, frontier = {start.id}, [start]
        while frontier:
            current = frontier.pop(0)
            if current.type == wanted:
                yield current
            for direction in ("in", "out"):
                for edge, neighbor in self.graph.neighbors(
                        current.id, direction=direction):
                    if (edge.type in WORK_LIFECYCLE_EDGES
                            and neighbor.type in _WORK_LINEAGE_NODE_TYPES
                            and neighbor.id not in seen):
                        seen.add(neighbor.id)
                        frontier.append(neighbor)

    def _repository_for(self, node: Node) -> dict[str, str]:
        idea = resolve_work_membership(self.graph, node)["root"]
        if idea:
            return _repository(idea.payload.get("repository_root"))
        repository = node.payload.get("repository") or {}
        return (_repository(repository.get("root"), repository.get("slug"))
                if isinstance(repository, dict) else _repository())

    def _related_builds(
        self, missions: list[Node], decisions: dict[str, dict],
    ) -> list[dict]:
        from .storage.work_reads import mission_rows
        selected = mission_rows(self.graph, [node.id for node in missions])
        row_by_mission = {
            row["mission_id"]: row
            for row in selected
        }
        rows = []
        for mission in missions:
            if mission.id not in row_by_mission:
                continue
            rows.append(self._build_ref(
                self._mission_status_row(mission, row_by_mission), decisions))
        return sorted(rows, key=_related_build_priority, reverse=True)

    def _build_ref(self, row: dict, decisions: dict[str, dict]) -> dict:
        decision = decisions.get(str(row["mission_id"]))
        status, label = _build_status(row, decision)
        attention = self._attention_payload(row, decision)
        result = {
            "build_id": _work_id("build", str(row["mission_id"])),
            "title": consumer_title(
                row.get("goal"), fallback="Untitled Work"),
            "status": status, "status_label": label,
            "updated_at": str(row.get("updated_at") or ""),
        }
        if attention:
            result["attention"] = attention
        return result

    def _resolved_open_decisions(self) -> dict[str, dict]:
        """Resolve the request's live attention authority exactly once."""
        return dict(product_core.resolve_open_decisions(
            self.service.open_decisions(),
            is_superseded=lambda decision_id: bool(self.graph.neighbors(
                decision_id, edge_type="supersedes", direction="in")),
        ))

    def _suggestions(
        self, node: Node, *, exclude_ids: set[str] | None = None,
    ) -> list[dict]:
        document = self._document(node)
        accepted = {
            str(row.get("id")) for row in
            document.get("accepted_suggestions") or []
        }
        entries = prior_art(
            self.graph, text=self._planning_text(document),
            repo_root=str(node.payload.get("repository_root") or ""),
            exclude_ids=frozenset(exclude_ids or ()), limit=3)
        out = []
        for entry in entries:
            mission = self.graph.get(str(entry.get("mission_id") or ""))
            if mission is None:
                continue
            suggestion_id = f"prior-art-{mission.id}"
            if suggestion_id in accepted:
                continue
            goal = _text(entry.get("goal"), 120, "Earlier related work")
            blockers = list(entry.get("blockers") or [])
            if blockers:
                suggestion = f"Keep this earlier blocker in scope: {blockers[0]}"
            elif entry.get("outcome") == "MERGED":
                suggestion = f"Reuse what held in the finished Build: {goal}"
            else:
                suggestion = f"Compare this Work with the related Build: {goal}"
            out.append({
                "id": suggestion_id,
                "text": suggestion,
                "question_prompt": f'What from “{goal}” should constrain this Work?',
                "anchor": "what-must-stay-true",
                "source_ref": {
                    "id": mission.id, "type": "Mission",
                    "digest": mission.digest,
                },
            })
        return out

    def _document(self, node: Node) -> dict:
        payload = dict(node.payload)
        raw = payload.get("work_revision")
        if isinstance(raw, dict):
            document = {
                **dict(raw),
                "note": dict(raw.get("note") or {}),
                "canvas": dict(raw.get("canvas") or {}),
                "constraints": list(raw.get("constraints") or []),
                "accepted_suggestions": [
                    dict(row) for row in raw.get("accepted_suggestions") or []
                    if isinstance(row, dict)
                ],
                "references": [
                    dict(row) for row in raw.get("references") or []
                    if isinstance(row, dict)
                ],
            }
            document["note"]["sections"] = self._normalized_sections(
                document["note"].get("sections"))
            document["note"]["draft_question"] = _text(
                document["note"].get("draft_question"), 10_000)
            document["canvas"] = self._normalized_canvas(
                document.get("canvas"))
            return document
        text = _text(payload.get("text"), 10_000, "This Work has no description.")
        return {
            "schema_version": 1, "number": 1,
            "title": _text(text, 160, "Untitled Work"),
            "note": {
                "sections": [{"heading": "What we’re working on", "body": text}],
                "draft_question": "",
            },
            "canvas": {"view": "note", "items": []},
            "constraints": [_text(tag, 120)
                            for tag in payload.get("tags") or []],
            "accepted_suggestions": [], "references": [],
        }

    def _predecessor(self, node: Node) -> Node | None:
        predecessors = [
            other for _, other in self.graph.neighbors(
                node.id, edge_type="supersedes", direction="out")
            if other.type == "Idea"
        ]
        return predecessors[0] if len(predecessors) == 1 else None

    def _canvas_only_save(self, node: Node, predecessor: Node | None) -> bool:
        if predecessor is None or node.provenance.get("work_operation") != "save":
            return False
        current, previous = self._document(node), self._document(predecessor)
        ignored = {"number", "canvas"}
        return (current["canvas"] != previous["canvas"]
                and {key: value for key, value in current.items() if key not in ignored}
                == {key: value for key, value in previous.items() if key not in ignored})

    def _canvas_merge_base(self, head: Node, digest: str) -> Node | None:
        node = head
        for _ in range(50):
            if node.digest == digest:
                return node
            node = self._predecessor(node)
            if node is None:
                break
        return None

    def _merge_canvas_save(
        self, head: Node, document: dict, digest: object,
        title: object, content: object,
    ) -> str:
        expected = str(digest or "")
        if (expected == head.digest or title is not None
                or not isinstance(content, dict) or set(content) != {"canvas"}):
            return expected
        base = self._canvas_merge_base(head, expected)
        if base is None:
            return expected
        document["canvas"] = self._merged_canvas(base, head, document["canvas"])
        return head.digest

    def _merged_canvas(self, base: Node, head: Node, canvas: dict) -> dict:
        base_canvas = self._document(base)["canvas"]
        head_canvas = self._document(head)["canvas"]
        before, current = _canvas_items(base_canvas), _canvas_items(head_canvas)
        client = _canvas_items(canvas)
        changed = _changed_canvas_ids(before, client)
        if changed & _changed_canvas_ids(before, current):
            raise WorkProductError("work.revision_conflict", {
                "revision_id": head.id, "revision_digest": head.digest,
            })
        for key in sorted(changed):
            if key in client:
                current[key] = client[key]
            else:
                current.pop(key, None)
        view = canvas["view"]
        if view == base_canvas["view"]:
            view = head_canvas["view"]
        return self._normalized_canvas({
            "view": view, "items": list(current.values()),
        })

    @staticmethod
    def _canvas_note(raw: dict) -> dict:
        if "note" not in raw:
            return {}
        note = raw["note"]
        if not isinstance(note, str) or len(note.strip()) > 500:
            raise WorkProductError(
                "work.canvas_invalid", "canvas item note must be text of at most 500 characters")
        return {"note": note.strip()}

    @staticmethod
    def _normalized_canvas(value: object) -> dict:
        if value is None:
            return {"view": "note", "items": []}
        if not isinstance(value, dict):
            raise WorkProductError(
                "work.canvas_invalid", "canvas must be an object")
        view = str(value.get("view") or "note")
        if view not in {"note", "canvas"}:
            raise WorkProductError(
                "work.canvas_invalid", "canvas view must be note or canvas")
        raw_items = value.get("items") or []
        if not isinstance(raw_items, list) or len(raw_items) > 100:
            raise WorkProductError(
                "work.canvas_invalid", "canvas items must be a bounded list")
        items = []
        seen = set()
        for raw in raw_items:
            if not isinstance(raw, dict):
                raise WorkProductError(
                    "work.canvas_invalid", "canvas item must be an object")
            item_id = _text(raw.get("id"), 120)
            if not item_id or item_id in seen:
                raise WorkProductError(
                    "work.canvas_invalid", "canvas item ids must be unique")
            seen.add(item_id)
            try:
                x, y = int(raw.get("x", 0)), int(raw.get("y", 0))
            except (TypeError, ValueError):
                raise WorkProductError(
                    "work.canvas_invalid", "canvas positions must be integers") from None
            items.append({
                "id": item_id,
                "x": max(0, min(x, 1600)),
                "y": max(0, min(y, 1600)),
                **WorkProduct._canvas_note(raw),
            })
        return {"view": view, "items": items}

    @staticmethod
    def _normalized_sections(value: object) -> list[dict]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise WorkProductError(
                "work.sections_invalid", "sections must be a list")
        sections = []
        for row in value[:50]:
            if not isinstance(row, dict):
                raise WorkProductError(
                    "work.sections_invalid", "each section must be an object")
            heading = _text(row.get("heading"), 240)
            if not heading:
                raise WorkProductError(
                    "work.sections_invalid", "each section needs a heading")
            section = {"heading": heading}
            if row.get("body") is not None:
                section["body"] = _text(row.get("body"), 10_000)
            else:
                section["items"] = [
                    _text(item, 1000) for item in row.get("items") or []
                    if _text(item, 1000)
                ]
            sections.append(section)
        return sections

    @staticmethod
    def _planning_text(document: dict) -> str:
        chunks = [_text(document.get("title"), 160)]
        note = document.get("note") or {}
        for section in note.get("sections") or []:
            chunks.append(_text(section.get("heading"), 240))
            chunks.append(_text(section.get("body"), 10_000))
            chunks.extend(_text(item, 1000) for item in section.get("items") or [])
        chunks.append(_text(note.get("draft_question"), 10_000))
        chunks.extend(_text(value, 1000)
                      for value in document.get("constraints") or [])
        chunks.extend(_text(row.get("text"), 1000)
                      for row in document.get("accepted_suggestions") or [])
        return "\n\n".join(chunk for chunk in chunks if chunk)[:20_000]

    @staticmethod
    def _raise_service(exc: ServiceError):
        if exc.code in {"work.revision_conflict", "work.read_only",
                        "work.repository_immutable"}:
            raise WorkProductError(exc.code, exc.detail) from None
        raise exc
