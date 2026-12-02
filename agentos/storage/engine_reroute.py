"""Scoped recovery offers and atomic adoption of an explicitly rerouted Mission."""

import json
import math
from datetime import timezone

from agentos.graph import _node
from agentos.approval_binding import BINDING_FIELD
from agentos.mission import mission_digest
from .database import StorageError
from .graph import project_neighbors
from .workflow import creation_body, record_creation


def episode_matches(transaction, mission_id, expected):
    current = transaction.conn.execute(
        "SELECT state,version,updated_at FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
        (transaction.scope.workspace, transaction.project, mission_id)).fetchone()
    return bool(current and current["state"] == "APPROVED" and current["version"] == expected["workflow_version"]
                and current["updated_at"].astimezone(timezone.utc).isoformat(timespec="microseconds") == expected["updated_at"])


def decision_records(transaction, mission_id):
    """Bound the complete Decision/Answer relation inside the writer snapshot."""
    rows = []
    for _, decision in project_neighbors(transaction.conn, transaction.scope, transaction.project,
                                          mission_id, edge_type="decides", direction="in"):
        if decision.type != "Decision":
            continue
        answers = project_neighbors(transaction.conn, transaction.scope, transaction.project,
                                    decision.id, edge_type="answers", direction="in")
        for answer in [node for _, node in answers] or [None]:
            rows.append({"id": decision.id, "payload": json.dumps(dict(decision.payload)), "created_at": decision.created_at,
                         "answer_id": answer.id if answer else None,
                         "answer_payload": json.dumps(dict(answer.payload)) if answer else None,
                         "answer_created_at": answer.created_at if answer else None})

    return sorted(rows, key=lambda row: row["id"])


PAID_CHOICE = "reroute_paid"
_CONSENT_KEYS = frozenset({"decision_id", "reroute_episode", "engine", "route", "limit_usd"})


def _reroute_choice(decision_payload):
    """A paid or unknown-cost offer moves work only on the explicit consent choice."""
    return PAID_CHOICE if decision_payload.get("paid_switch") else "reroute"


def consent_bound(consent, decision_id, decision_payload):
    """Recorded consent names exactly this offer's engine, route and episode."""
    paid = decision_payload.get("paid_switch")
    limit = consent.get("limit_usd") if isinstance(consent, dict) else None
    return bool(isinstance(paid, dict) and isinstance(consent, dict) and set(consent) == _CONSENT_KEYS
                and consent["decision_id"] == decision_id
                and consent["reroute_episode"] == decision_payload.get("reroute_episode")
                and consent["engine"] == decision_payload.get("offered_engine") == paid.get("engine")
                and consent["route"] == paid.get("route")
                and isinstance(limit, (int, float)) and not isinstance(limit, bool)
                and math.isfinite(limit) and limit > 0)


def answer(graph, decision, mission_id, choice, approver, *, expected_version, episode, consent=None):
    with graph.transaction() as tx:
        recorded = tx.require(decision.id)
        original = tx.require(mission_id)
        if (recorded.type != "Decision" or recorded.payload.get("kind") != "engine_reroute"
                or recorded.digest != decision.digest or original.type != "Mission"
                or recorded.payload.get("original_mission_digest") != mission_digest(dict(original.payload))
                or recorded.payload.get("reroute_episode") != episode
                or choice not in {_reroute_choice(recorded.payload), "keep_waiting"}
                or not tx.has_asserted_edge(decision.id, mission_id, "decides")):
            raise StorageError("storage.reroute_decision_binding_mismatch")
        if not (consent_bound(consent, decision.id, recorded.payload)
                if choice == PAID_CHOICE else consent is None):
            raise StorageError("storage.reroute_consent_mismatch")
        current = tx.conn.execute("SELECT state,version,updated_at FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                                  (graph.scope.workspace, graph.project, mission_id)).fetchone()
        if current is None or current["state"] != "APPROVED" or current["version"] != expected_version:
            raise StorageError("storage.reroute_episode_changed")
        at = current["updated_at"].astimezone(timezone.utc).isoformat(timespec="microseconds")
        if episode != f"{mission_id}:{recorded.payload.get('blocked_engine')}:{at}":
            raise StorageError("storage.reroute_episode_changed")
        if project_neighbors(tx.conn, graph.scope, graph.project, decision.id, edge_type="answers", direction="in"):
            raise StorageError("storage.reroute_already_answered")
        payload = {"choice": choice, "approver": approver, "reroute_episode": episode,
                   "blocked_engine": recorded.payload.get("blocked_engine"),
                   "offered_engine": recorded.payload.get("offered_engine")}
        if consent is not None:
            payload["paid_switch_consent"] = dict(consent)
        result = tx.put_node("Answer", payload, {"creator": approver})
        tx.put_edge(result.id, decision.id, "answers")
        return result


def recorded_consent(graph, decision_id):
    """The paid-switch consent the owner's Answer recorded, for the successor event."""
    for _, node in graph.neighbors(decision_id, edge_type="answers", direction="in"):
        if node.type == "Answer" and node.payload.get("paid_switch_consent"):
            return {"paid_switch_consent": dict(node.payload["paid_switch_consent"])}
    return {}


def approval_matches(recorded, expected):
    """The recorded successor approval is the expected card.

    The card carries an approval binding issued at write time (issued_at,
    expires_at, the policy version), so a byte-equal comparison against a
    freshly built card never holds on a repeat call and a half-built successor
    could never be completed (storage.reroute_successor_incomplete on every
    retry, seen 2026-10-13). Compare everything else exactly and require both
    bindings to name the same action digest.
    """
    recorded, expected = dict(recorded), dict(expected)
    bound, wanted = recorded.pop(BINDING_FIELD, None), expected.pop(BINDING_FIELD, None)
    return (recorded == expected and isinstance(bound, dict) and isinstance(wanted, dict)
            and bool(bound.get("action_digest")) and bound.get("action_digest") == wanted.get("action_digest"))


def successor(graph, decision, mission_id, offered, approver, build, admit=None):
    """Exactly one complete successor per answered offer; rollback leaves none.

    A paid offer needs the Answer's consent bound to this Decision and episode,
    and ``admit`` rechecks that consent against the current route and policy
    before the successor is created.
    """
    with graph.transaction() as tx:
        recorded = tx.require(decision.id)
        original = tx.require(mission_id)
        if (recorded.type != "Decision" or recorded.payload.get("kind") != "engine_reroute" or original.type != "Mission"
                or recorded.digest != decision.digest
                or recorded.payload.get("original_mission_digest") != mission_digest(dict(original.payload))
                or recorded.payload.get("offered_engine") != offered
                or not tx.has_asserted_edge(decision.id, mission_id, "decides")):
            raise StorageError("storage.reroute_decision_binding_mismatch")
        answers = [node for _, node in project_neighbors(tx.conn, graph.scope, graph.project,
                   decision.id, edge_type="answers", direction="in") if node.type == "Answer"]
        if (len(answers) != 1 or answers[0].payload.get("choice") != _reroute_choice(recorded.payload)
                or answers[0].payload.get("offered_engine") != offered
                or answers[0].payload.get("approver") != approver
                or answers[0].payload.get("reroute_episode") != recorded.payload.get("reroute_episode")):
            raise StorageError("storage.reroute_answer_required")
        consent = answers[0].payload.get("paid_switch_consent")
        paid = _reroute_choice(recorded.payload) == PAID_CHOICE
        if not (consent_bound(consent, decision.id, recorded.payload) and admit is not None
                if paid else consent is None):
            raise StorageError("storage.reroute_consent_mismatch")
        rows = tx.conn.execute("SELECT * FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Mission' "
                               "AND convert_from(provenance,'UTF8')::jsonb->>'reroute_decision'=%s LIMIT 2",
                               (graph.scope.workspace, graph.project, decision.id)).fetchall()
        if len(rows) > 1:
            raise StorageError("storage.reroute_successor_ambiguous")
        if rows:
            result = _node(rows[0])
            expected, approval_payload = build(dict(original.payload))
            present = tx.conn.execute("SELECT 1 FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                                      (graph.scope.workspace, graph.project, result.id)).fetchone()
            if not present or result.provenance.get("rerouted_from") != mission_id or dict(result.payload) != expected:
                raise StorageError("storage.reroute_successor_incomplete")
            approvals = [node for _, node in project_neighbors(tx.conn, graph.scope, graph.project,
                         result.id, edge_type="decides", direction="in")
                         if node.type == "Decision" and node.provenance.get("reroute_decision") == decision.id]
            if len(approvals) != 1 or not approval_matches(approvals[0].payload, approval_payload):
                raise StorageError("storage.reroute_successor_incomplete")
            return result
        current = tx.conn.execute("SELECT state FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                                  (graph.scope.workspace, graph.project, mission_id)).fetchone()
        if current is None or current["state"] != "APPROVED":
            raise StorageError("storage.reroute_episode_changed")
        if paid:
            admit(dict(consent))
        payload, approval_payload = build(dict(original.payload))
        result = tx.put_node("Mission", payload, {"creator": approver, "reroute_decision": decision.id, "rerouted_from": mission_id})
        approval = tx.put_node("Decision", approval_payload, {"creator": "agentos", "reroute_decision": decision.id})
        tx.put_edge(approval.id, result.id, "decides")
        origin = tx.conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s AND stream=%s "
                                 "AND kind IN ('mission.created','mission.baseline') LIMIT 1",
                                 (graph.scope.workspace, graph.project, "mission:" + mission_id)).fetchone()
        if origin is None:
            raise StorageError("storage.mission_navigation_unavailable")
        conversation = json.loads(bytes(origin["body"]))["payload"]["navigation"]["conversation_id"]
        navigation = {"conversation_id": conversation, "decision_id": approval.id}
        if conversation is not None:
            if tx.require(conversation).type != "Conversation":
                raise StorageError("storage.mission_navigation_unavailable")
            tx.put_edge(conversation, result.id, "proposes")
        record_creation(tx.conn, graph.scope, graph.project, creation_body(graph.project, result.id, payload["goal"], navigation))
        return result
