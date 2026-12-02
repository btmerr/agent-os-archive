"""Read-side trace from accepted Mission criteria to recorded evidence.

The projection is deliberately conservative: mission-level proof never
becomes criterion-level proof unless an existing artifact names that exact
criterion. Missing links stay visible and no graph artifact is written.
"""

from __future__ import annotations

import warnings
from collections import OrderedDict
from collections.abc import Mapping
from threading import Lock
from typing import Any


WORK_LIFECYCLE_EDGES = frozenset({"derived_from", "supersedes", "proposes"})
_WORK_LINEAGE_NODE_TYPES = frozenset({"Idea", "Conversation", "Mission"})
_MISSING = object()


class WorkMembershipDataHealthWarning(RuntimeWarning):
    """A binding disagrees with lifecycle-edge lineage."""


_WARNED: OrderedDict = OrderedDict()
_WARNED_LOCK = Lock()
_WARNED_LIMIT = 4096


def warn_membership_once(key: tuple, message: str, *, stacklevel: int = 3) -> bool:
    """Warn once per process for one node's binding conflict.

    Work and trace reads repeat the same projection many times; a warning on
    every read flooded the logs (#1241). ``key`` names the node and both
    resolved Ideas, so a changed conflict warns again. The memory is bounded.
    """
    with _WARNED_LOCK:
        if key in _WARNED:
            return False
        _WARNED[key] = None
        if len(_WARNED) > _WARNED_LIMIT:
            _WARNED.popitem(last=False)
    warnings.warn(message, WorkMembershipDataHealthWarning, stacklevel=stacklevel)
    return True


def _text(value: object) -> str | None:
    text = str(value or "").strip()
    return text or None


def _node_text(node) -> str | None:
    payload = node.payload
    for key in ("statement", "text", "goal", "title", "request"):
        if text := _text(payload.get(key)):
            return text
    revision = payload.get("work_revision")
    if isinstance(revision, Mapping):
        note = revision.get("note")
        if isinstance(note, Mapping):
            return _text(note.get("draft_question"))
    return None


def select_planning_conversation(candidates, head_of):
    """Select the newest proposer, then its current Conversation head."""
    selected = max(candidates, key=lambda node: node.id, default=None)
    return head_of(selected) if selected is not None else None


def resolve_planning_conversation(graph, mission):
    """Resolve the newest proposer head, then recorded provenance."""
    candidates = [
        node for _, node in graph.neighbors(
            mission.id, edge_type="proposes", direction="in")
        if node.type == "Conversation"
    ]
    if selected := select_planning_conversation(
            candidates, lambda node: graph.head_of(node.id)):
        return selected
    candidate_id = mission.provenance.get("conversation")
    node = graph.get(candidate_id) if isinstance(candidate_id, str) else None
    return graph.head_of(node.id) if node and node.type == "Conversation" else None


def _conversation_revisions(graph, conversation) -> list:
    if conversation is None:
        return []
    found, frontier = {}, [conversation]
    while frontier:
        current = frontier.pop()
        if current.id in found:
            continue
        found[current.id] = current
        for direction in ("in", "out"):
            frontier.extend(
                linked for _, linked in graph.neighbors(
                    current.id, edge_type="supersedes", direction=direction)
                if linked.type == "Conversation"
            )
    return sorted(found.values(), key=lambda node: node.id)


def resolve_conversation_idea(graph, conversation):
    """Canonical conversation -> origin-idea resolver.

    Prefers the exact Idea revision recorded in the conversation's own
    ``work_binding.revision_id``; falls back to the ``derived_from`` edge
    recorded on the root revision of the conversation — that edge lives on
    the ROOT, written before any superseding revision existed, so the full
    supersession chain is walked, root revision first.
    """
    if conversation is None:
        return None
    binding = conversation.payload.get("work_binding")
    binding = binding if isinstance(binding, Mapping) else {}
    revision_id = str(binding.get("revision_id") or "")
    bound = graph.get(revision_id) if revision_id else None
    if bound is not None and bound.type == "Idea":
        return bound
    return _legacy_conversation_idea(graph, conversation)


def _legacy_conversation_idea(graph, conversation):
    """Resolve historical conversation lineage without binding fields."""
    if conversation is None:
        return None
    for revision in _conversation_revisions(graph, conversation):
        ideas = sorted((
            linked for _, linked in graph.neighbors(
                revision.id, edge_type="derived_from", direction="out")
            if linked.type == "Idea"
        ), key=lambda node: node.id)
        if ideas:
            return ideas[-1]
    return None


def _idea_ref_id(value: object) -> str | None:
    text = _text(value)
    if text is None:
        return None
    return text[len("idea-"):] if text.startswith("idea-") else text


def resolve_work_root(
    graph, ref: object, *, snapshot_nodes: Mapping[str, Any] | None = None,
    snapshot_older: Mapping[str, list[str]] | None = None,
):
    """Resolve a binding reference to its stable Idea-root Work."""
    idea_id = _idea_ref_id(ref)
    if idea_id is None:
        return None
    node = (
        snapshot_nodes.get(idea_id)
        if snapshot_nodes is not None else graph.get(idea_id)
    )
    if node is None or node.type != "Idea":
        return None
    seen, current = set(), node
    while current.id not in seen:
        seen.add(current.id)
        if snapshot_nodes is None or snapshot_older is None:
            older = sorted((
                other for _, other in graph.neighbors(
                    current.id, edge_type="supersedes", direction="out")
                if other.type == "Idea"
            ), key=lambda candidate: candidate.id)
        else:
            older = sorted((
                snapshot_nodes[node_id]
                for node_id in snapshot_older.get(current.id, [])
                if node_id in snapshot_nodes
                and snapshot_nodes[node_id].type == "Idea"
            ), key=lambda candidate: candidate.id)
        if not older:
            break
        current = older[0]
    return current


def resolve_bound_work_root(
    graph, node, *, snapshot_nodes: Mapping[str, Any] | None = None,
    snapshot_older: Mapping[str, list[str]] | None = None,
):
    binding = node.payload.get("work_binding")
    ref = binding.get("work_id") if isinstance(binding, Mapping) else None
    return resolve_work_root(
        graph, ref, snapshot_nodes=snapshot_nodes,
        snapshot_older=snapshot_older)


def select_legacy_work_root(nodes, older, newer):
    """Select one stable Idea root from one lifecycle component."""
    nodes = {node.id: node for node in nodes}
    ideas = [node for node in nodes.values() if node.type == "Idea"]
    roots = [node for node in ideas if not older.get(node.id)]
    def active(root):
        seen = set()
        while newer.get(root.id):
            if root.id in seen:
                from .graph import GraphError
                raise GraphError('graph.supersedes_cycle', root.id)
            seen.add(root.id)
            root = nodes[sorted(newer[root.id])[-1]]
        return root.payload.get("status") != "retired"
    active_roots = [root for root in roots if active(root)]
    return min(active_roots or roots, key=lambda idea: (idea.created_at, idea.id), default=None)


def build_legacy_work_membership(nodes, edges):
    """Build the one bindingless component and stable-root authority."""
    nodes = {node.id: node for node in nodes}
    parent = {node_id: node_id for node_id in nodes}

    def find(node_id):
        root = node_id
        while parent[root] != root:
            root = parent[root]
        while parent[node_id] != root:
            parent[node_id], node_id = root, parent[node_id]
        return root

    older, newer = {}, {}
    for src, dst, edge_type in edges:
        if src not in nodes or dst not in nodes:
            continue
        component, other = find(src), find(dst)
        if component != other:
            parent[other] = component
        if edge_type == "supersedes" and nodes[src].type == nodes[dst].type:
            older.setdefault(src, []).append(dst)
            newer.setdefault(dst, []).append(src)
    members = {}
    for node in nodes.values():
        members.setdefault(find(node.id), []).append(node)
    roots = {component: root for component, component_nodes in members.items()
             if (root := select_legacy_work_root(
                 component_nodes, older, newer)) is not None}
    return {"find": find, "older": older, "newer": newer, "roots": roots,
            "members": members}


def _legacy_work_facts(graph, node):
    seen, frontier, nodes, edges = set(), [node], {}, set()
    while frontier:
        current = frontier.pop()
        if current.id in seen or current.type not in _WORK_LINEAGE_NODE_TYPES:
            continue
        seen.add(current.id)
        nodes[current.id] = current
        for direction in ("in", "out"):
            for edge, linked in graph.neighbors(current.id, direction=direction):
                if (edge.type in WORK_LIFECYCLE_EDGES
                        and linked.type in _WORK_LINEAGE_NODE_TYPES):
                    edges.add((edge.src, edge.dst, edge.type))
                    if linked.id not in seen:
                        frontier.append(linked)
    membership = build_legacy_work_membership(nodes.values(), edges)
    component = membership["find"](node.id)
    return membership["roots"].get(component)


def resolve_work_membership(
    graph, node, *, conversation=None, snapshot_nodes=None,
    snapshot_older=None, legacy_root=_MISSING,
):
    """The one binding-first Work-membership authority for product readers."""
    bound = resolve_bound_work_root(
        graph, node, snapshot_nodes=snapshot_nodes,
        snapshot_older=snapshot_older)
    binding_owner = node if bound is not None else None
    if bound is None and node.type == "Mission" and conversation is not None:
        bound = resolve_bound_work_root(
            graph, conversation, snapshot_nodes=snapshot_nodes,
            snapshot_older=snapshot_older)
        binding_owner = conversation if bound is not None else None
    if legacy_root is _MISSING:
        legacy = _legacy_work_facts(graph, node)
    else:
        legacy = legacy_root
    conflict = (legacy if legacy is not None and bound is not None
                and legacy.id != bound.id else None)
    return {"root": bound or legacy, "binding": bound,
            "binding_owner": binding_owner, "legacy": legacy,
            "conflict": conflict}


def resolve_work_origin_idea(graph, mission):
    """Read-only Work projection: binding authority, then one lineage rule."""
    conversation = resolve_planning_conversation(graph, mission)
    return resolve_work_membership(
        graph, mission, conversation=conversation)["root"]


def _warn_if_binding_conflicts_with_lineage(graph, mission, conversation):
    """Report - never silently resolve - a Mission binding that disagrees
    with what its planning lineage would otherwise identify as the Work."""
    resolution = resolve_work_membership(
        graph, mission, conversation=conversation)
    bound_root, conflict = resolution["binding"], resolution["conflict"]
    if bound_root is None or conflict is None:
        return
    owner = resolution["binding_owner"]
    warn_membership_once(
        ("Mission", mission.id, owner.id, bound_root.id, conflict.id),
        f"product projection data health: Mission {mission.id} "
        f"inherits {owner.type} {owner.id} work_binding resolving to "
        f"idea-{bound_root.id} but its "
        f"planning lineage resolves to idea-{conflict.id}; the "
        "binding remains authoritative")


def resolve_origin_idea(graph, mission):
    """Keep exact-revision semantics for non-product consumers."""
    payload = mission.payload
    binding = payload.get("work_binding")
    bound_id = binding.get("work_id") if isinstance(binding, Mapping) else None
    bound_id = (bound_id or payload.get("source_work_id")
                or payload.get("work_id") or payload.get("idea_id"))
    bound = graph.get(bound_id) if isinstance(bound_id, str) else None
    if bound and bound.type == "Idea":
        return bound
    return resolve_conversation_idea(
        graph, resolve_planning_conversation(graph, mission))


def _standing_goal(graph, idea):
    if idea is None:
        return None
    actions = graph.events_matching(
        kind="operator_brain.action", action="submit_idea",
        result_contains=idea.id, limit=100)
    for action in actions:
        for _, source in graph.neighbors(
                action.id, edge_type="derived_from", direction="out"):
            goal_id = source.payload.get("standing_intent_id")
            if source.type == "Decision" and not goal_id:
                decision_event_id = source.payload.get("decision_event_id")
                decision_event = graph.get(decision_event_id) \
                    if isinstance(decision_event_id, str) else None
                goal_id = decision_event.payload.get("standing_intent_id") \
                    if decision_event else None
            goal = graph.get(goal_id) if isinstance(goal_id, str) else None
            if (goal and goal.type == "Memory"
                    and "standing-intent" in (goal.payload.get("tags") or [])):
                return goal
    return None


def _reference(graph, node_id: str, *, role: str, label: str) -> dict[str, Any]:
    node = graph.get(node_id)
    return {
        "id": node_id,
        "type": node.type if node else "Unknown",
        "role": role,
        "label": label,
        "href": f"/operator#node-{node_id}",
        "native_deep_link": f"agentos://node/{node_id}",
    }


def _claim(receipt: Mapping[str, Any], name: str) -> dict[str, Any]:
    claims = receipt.get("claims")
    raw = claims.get(name) if isinstance(claims, Mapping) else None
    status = raw.get("status") if isinstance(raw, Mapping) else None
    refs = raw.get("evidence_refs") if isinstance(raw, Mapping) else None
    return {
        "status": status if status in {
            "confirmed", "failed", "not_recorded", "not_applicable",
        } else "not_recorded",
        "evidence_refs": [str(ref) for ref in refs or [] if _text(ref)],
    }


def _approved_idea(graph, mission, conversation):
    """Work identity is stable; interpretation belongs to its approved revision."""
    root = resolve_work_origin_idea(graph, mission)
    for source in (mission, conversation):
        binding = source.payload.get("work_binding") if source else None
        if isinstance(binding, Mapping) and binding.get("revision_id"):
            revision = graph.get(binding["revision_id"])
            revision_root = resolve_work_root(graph, binding["revision_id"])
            return revision if (revision and root and revision_root
                                and revision_root.id == root.id) else None
    legacy = resolve_conversation_idea(graph, conversation)
    legacy_root = resolve_work_root(graph, legacy.id) if legacy else None
    return legacy if legacy_root and root and legacy_root.id == root.id else root


def _recorded_conversation(graph, mission):
    candidates = [node for _, node in graph.neighbors(
        mission.id, edge_type="proposes", direction="in") if node.type == "Conversation"]
    if candidates:
        return max(candidates, key=lambda node: node.id)
    node_id = mission.provenance.get("conversation")
    node = graph.get(node_id) if isinstance(node_id, str) else None
    return node if node and node.type == "Conversation" else None


def _observed_files(graph, receipt, certificate):
    """Read the immutable manifest, never the condensed show() evidence summary."""
    from .manifest import ManifestError, validate_manifest
    binding = certificate.get("candidate_binding") or {}
    refs = list(dict.fromkeys(_claim(receipt, "candidate")["evidence_refs"]
                            + _claim(receipt, "verified")["evidence_refs"]))
    for ref in reversed(refs):
        node = graph.get(ref)
        payload = node.payload if node else {}
        manifest = payload.get("manifest")
        if (not isinstance(manifest, dict)
                or payload.get("head_commit") != binding.get("candidate_head")
                or payload.get("manifest_digest") != binding.get("manifest_digest")):
            continue
        try:
            validate_manifest(manifest, payload["manifest_digest"],
                              base_commit=payload.get("base_commit"),
                              head_commit=binding.get("candidate_head"))
        except (ManifestError, TypeError, ValueError):
            continue
        return {"status": "recorded", "observed_files": list(dict.fromkeys(
            path for entry in manifest["entries"]
            for path in (entry["old_path"], entry["new_path"]) if path)),
            "evidence_ref": ref}
    return {"status": "not_recorded", "observed_files": [], "evidence_ref": None}


def _criterion_row(graph, mission, detail, row, index, affected, requirement):
    classification = row.get("classification", "unobserved")
    labels = {"verified": "Verified by check", "review-supported": "Supported by review",
              "owner-observed": "Confirmed by owner", "violated": "Required check failed",
              "invalidated": "Evidence is stale", "unobserved": "Evidence missing"}
    proof = row.get("required_proof_type", "review")
    if proof == 'browser' and classification == 'verified':
        labels['verified'] = 'Observed in browser'
    supported = classification in {"verified", "review-supported", "owner-observed"}
    status = "supported" if supported else "failed" if classification == "violated" else "missing_evidence"
    refs = row.get("evidence_refs") or []
    claim = {"status": "confirmed" if supported else "failed" if status == "failed" else "not_recorded",
             "evidence_refs": refs}
    names = {"command": "test or command", "review": "independent review",
             "browser": "browser observation", "device": "device observation",
             "owner": "owner confirmation", "live": "live check"}
    reason = (f"This criterion requires {names.get(proof, proof)}. "
              + ("The recorded check failed." if classification == "violated" else
                 "The evidence does not match the current result; check it again." if classification == "invalidated"
                 else "No current evidence is recorded."))
    claims = {name: {"status": "not_applicable", "evidence_refs": []}
              for name in ("verification", "review", "outcome")}
    claims["outcome"] = claim
    claims["review" if proof == "review" else "verification"] = claim
    return {"id": f"{mission.id}:criterion:{index}", "number": index,
            "criterion": row["criterion"], "status": status,
            "classification": classification, "label": labels.get(classification, "Evidence missing"),
            "required_proof_type": proof, "required": row.get("required", True),
            "proof_requirement": requirement,
            "coverage_scope": "criterion" if refs else "none",
            "accepted_via": {"mission_id": mission.id, "mission_digest": detail.get("mission_digest"),
                             "base_commit": (mission.payload.get("repository") or {}).get("base_commit")},
            "affected": affected, "claims": claims,
            "criterion_evidence_refs": [_reference(graph, ref, role="criterion_evidence",
                                                    label=names.get(proof, proof).capitalize()) for ref in refs],
            "mission_evidence_refs": [], "missing_links": [] if supported else [reason]}


def project_intent_trace(graph, mission_id: str, detail: Mapping[str, Any]) -> dict:
    """Project criterion traceability from immutable graph and receipt facts."""
    from .result_acceptance import view as acceptance_view
    from .completion_view import followup
    mission = graph.require(mission_id)
    conversation = _recorded_conversation(graph, mission)
    idea = _approved_idea(graph, mission, conversation)
    _warn_if_binding_conflicts_with_lineage(graph, mission, conversation)
    current_idea = graph.head_of(idea.id) if idea else None
    standing_goal = _standing_goal(graph, idea)
    source = idea or standing_goal or conversation
    source_text = _node_text(source) if source else None
    accepted_goal = _text(mission.payload.get("goal"))
    source_refs = []
    for node, role, label in (
        (standing_goal, "standing_goal", "Standing goal"),
        (idea, "work", "Source Work"),
        (conversation, "planning", "Planning conversation"),
    ):
        if node:
            source_refs.append(_reference(
                graph, node.id, role=role, label=label))

    if source_text is None:
        delta = {"status": "not_recorded", "source_text": None,
                 "accepted_goal": accepted_goal}
    elif " ".join(source_text.split()) == " ".join((accepted_goal or "").split()):
        delta = {"status": "unchanged", "source_text": source_text,
                 "accepted_goal": accepted_goal}
    else:
        delta = {"status": "changed", "source_text": source_text,
                 "accepted_goal": accepted_goal}
    if idea and current_idea and current_idea.id != idea.id:
        delta["source_revision"] = {
            "status": "superseded", "recorded_id": idea.id,
            "current_id": current_idea.id,
        }

    receipt_value = detail.get("outcome_receipt")
    receipt = receipt_value if isinstance(receipt_value, Mapping) else {}
    certificate = receipt.get("completion_certificate") or {}
    if not certificate:
        from .bundles import collect_mission_bundle
        from .outcome import completion_certificate
        certificate = completion_certificate(graph, collect_mission_bundle(graph, mission_id))
    planned_paths = [
        str(path) for path in mission.payload.get("writable_paths") or []
        if _text(path)
    ]
    affected = {"planned_paths": planned_paths, **_observed_files(graph, receipt, certificate)}
    from .criterion_proof import requirements
    proof_plan = {row['criterion']: row for row in requirements(mission.payload)}
    rows = [_criterion_row(graph, mission, detail, row, index, affected, proof_plan.get(row['criterion']))
            for index, row in enumerate(certificate.get("criteria") or [], 1)]

    missing = []
    if not source_refs:
        missing.append("recorded intent source")
    if not rows:
        missing.append("accepted success criteria")
    missing.extend(gap for row in rows if row["required"] for gap in row["missing_links"])
    if certificate.get("blocking_review_refs"):
        missing.append("Independent review rejected this result.")
    delivery_remaining = (receipt.get('requested_delivery') or {}).get('remaining', [])
    if (receipt.get('requested_delivery') or {}).get('endpoint') != 'pull_request':
        missing.extend('Requested delivery: ' + item for item in delivery_remaining)
    else:
        delivery_remaining = []
    superseded_by = detail.get("superseded_by")
    status = (
        "superseded" if superseded_by
        else "complete" if certificate.get("complete") is True and not delivery_remaining
        else "incomplete"
    )
    return {
        "version": 2,
        "mission_id": mission_id,
        "status": status,
        "superseded_by": superseded_by,
        "source_refs": source_refs,
        "interpretation_delta": delta,
        "criteria": rows,
        "affected": affected,
        "delivery": {key: _claim(receipt, key) for key in ("merged", "deployed")},
        "owner_acceptance": acceptance_view(mission, receipt, detail.get("mission_digest")),
        "verification_followup": followup(mission, receipt),
        "missing_links": list(dict.fromkeys(missing)),
    }


__all__ = [
    "project_intent_trace", "resolve_bound_work_root", "resolve_conversation_idea",
    "resolve_origin_idea", "resolve_planning_conversation",
    "resolve_work_origin_idea", "resolve_work_root",
    "WorkMembershipDataHealthWarning",
]
