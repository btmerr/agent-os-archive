"""Recoverable conversation navigation bindings, not execution authority."""

import json

from .graph import GraphError


KINDS = ("conversation.bound", "conversation.baseline")


def find_root(revision, parents, *, limit=10000):
    """Walk one asserted Conversation lineage; never return a truncated root."""
    seen, current = set(), revision
    for _ in range(limit):
        if current in seen:
            raise GraphError("conversation.lineage_cycle")
        seen.add(current)
        older = parents(current)
        if not older:
            return current
        if len(older) != 1:
            raise GraphError("conversation.lineage_ambiguous")
        current = older[0]
    raise GraphError("conversation.lineage_limit")


def root(conn, revision):
    def parents(identity):
        node = conn.execute("SELECT type FROM nodes WHERE id=?", (identity,)).fetchone()
        if node is None or node["type"] != "Conversation":
            raise GraphError("conversation.lineage_node_invalid")
        return [row[0] for row in conn.execute("SELECT DISTINCT dst FROM edges WHERE src=? AND type='supersedes' "
                                              "AND kind='asserted' LIMIT 2", (identity,))]
    return find_root(revision, parents)


def _record(tx, kind, prior, current, revision):
    event = tx.put_node("Event", {"schema": "agentos.conversation-history.v1", "kind": kind,
                                  "revision_id": revision, "prior": prior, "current": current},
                        {"creator": "agentos.conversation", "conversation": current["conversation_root"]})
    tx.put_edge(revision or current["conversation_root"], event.id, "produced")


def bind(tx, conversation_root, revision, mission, at):
    """Caller owns the graph/mission transaction. Return the previous binding."""
    conn = tx.connection
    if root(conn, revision) != conversation_root:
        raise GraphError("conversation.root_mismatch")
    if mission is not None and conn.execute(
        "SELECT 1 FROM nodes n JOIN edges e ON e.dst=n.id WHERE n.id=? AND n.type='Mission' "
        "AND e.src=? AND e.type='proposes' AND e.kind='asserted' LIMIT 1", (mission, revision)).fetchone() is None:
        raise GraphError("conversation.proposal_binding_missing")
    value = conn.execute("SELECT * FROM conversations WHERE conversation_root=?", (conversation_root,)).fetchone()
    prior = dict(value) if value else None
    current = {"conversation_root": conversation_root, "mission_id": mission, "updated_at": at}
    conn.execute("INSERT INTO conversations(conversation_root,mission_id,updated_at) VALUES(?,?,?) "
                 "ON CONFLICT(conversation_root) DO UPDATE SET mission_id=excluded.mission_id,updated_at=excluded.updated_at",
                 (conversation_root, mission, at))
    _record(tx, "conversation.bound", prior, current, revision)
    return prior


def apply_fact(state, payload):
    prior, current = payload.get("prior"), payload.get("current")
    fields = {"conversation_root", "mission_id", "updated_at"}
    if (payload.get("schema") != "agentos.conversation-history.v1" or payload.get("kind") not in KINDS
            or payload.get("kind") == "conversation.bound" and (
                not isinstance(payload.get("revision_id"), str) or not payload["revision_id"])
            or payload.get("kind") == "conversation.baseline" and payload.get("revision_id") is not None
            or not isinstance(current, dict) or set(current) != fields):
        raise GraphError("conversation.history_invalid")
    identity = current["conversation_root"]
    for row in (prior, current):
        if row is not None and (not isinstance(row, dict) or set(row) != fields
                or row["conversation_root"] != identity or not isinstance(identity, str) or not identity
                or not isinstance(row["updated_at"], str) or not row["updated_at"]
                or row["mission_id"] is not None and not isinstance(row["mission_id"], str)):
            raise GraphError("conversation.history_invalid")
    if identity in state and state[identity] != prior:
        raise GraphError("conversation.history_prior_mismatch")
    if payload["kind"] == "conversation.baseline" and (identity in state or prior is not None):
        raise GraphError("conversation.history_baseline_repeated")
    state[identity] = current


def comparison(conn):
    state = {}
    for row in conn.execute("SELECT payload FROM nodes WHERE type='Event' AND json_extract(payload,'$.kind') IN (?,?) ORDER BY rowid", KINDS):
        apply_fact(state, json.loads(row["payload"]))
    actual = {row["conversation_root"]: dict(row) for row in conn.execute("SELECT * FROM conversations")}
    uncovered = sorted(actual.keys() - state.keys())
    drift = sorted(key for key in state if state[key] != actual.get(key))
    return {"equal": not uncovered and not drift, "uncovered_rows": uncovered, "mismatched_rows": drift,
            "recorded_rows": len(state), "current_rows": len(actual)}


def baseline(graph):
    """Explicit migration action. Preserve legacy rows, including unknown revision."""
    with graph.transaction() as tx:
        if not graph.verify_integrity()["healthy"]:
            raise GraphError("conversation.history_graph_unhealthy")
        result = comparison(tx.connection)
        if result["mismatched_rows"]:
            raise GraphError("conversation.history_projection_mismatch")
        for identity in result["uncovered_rows"]:
            if root(tx.connection, identity) != identity:
                raise GraphError("conversation.legacy_root_mismatch")
            current = dict(tx.execute("SELECT * FROM conversations WHERE conversation_root=?", (identity,)).fetchone())
            # The root is the known anchor, not a claim about the latest revision.
            _record(tx, "conversation.baseline", None, current, None)
        return {"baselined_rows": len(result["uncovered_rows"]), **comparison(tx.connection)}
