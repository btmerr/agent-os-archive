"""Transactional queue lifecycle facts, preserving legacy intervals and times.

The existing table stays authoritative until a baseline/comparison covers
every legacy row. History capture is not permission to discard that table.
"""

import json

from .graph import GraphError


KINDS = ("queue.entered", "queue.left", "queue.baseline")


def _record(graph, tx, kind, prior, current):
    mission_id = current["mission_id"]
    event = tx.put_node("Event", {"schema": "agentos.queue-history.v1", "kind": kind,
                                 "mission": mission_id, "prior": prior, "current": current},
                        {"creator": "agentos.queue", "mission": mission_id})
    if graph.get(mission_id) is not None:
        tx.put_edge(mission_id, event.id, "produced")


def enter(graph, mission_id, at):
    """Return the new notification interval, or None when already waiting."""
    if not isinstance(mission_id, str) or not mission_id or not isinstance(at, str) or not at:
        raise GraphError("queue.entry_invalid")
    return graph.enter_queue(mission_id, at)


def leave(graph, mission_id):
    """Close one interval, retaining its number; repeated departures add no facts."""
    return graph.leave_queue(mission_id)


def _valid_row(row, mission):
    return (isinstance(row, dict) and set(row) == {"mission_id", "entered_at", "interval"}
            and row["mission_id"] == mission and type(row["interval"]) is int and row["interval"] >= 0
            and (row["entered_at"] is None or isinstance(row["entered_at"], str)))


def replay(conn):
    """Cold recovery read in the caller's stable snapshot; no queue or dispatch writes."""
    state = {}
    rows = conn.execute("SELECT payload FROM nodes WHERE type='Event' AND "
                        "json_extract(payload,'$.kind') IN (?,?,?) ORDER BY rowid", KINDS)
    for row in rows:
        apply_fact(state, json.loads(row["payload"]))
    return state


def apply_fact(state, payload):
    """Same queue state rules for legacy graph facts and the native journal."""
    prior, current = payload.get("prior"), payload.get("current")
    mission, kind = payload.get("mission"), payload.get("kind")
    if (payload.get("schema") != "agentos.queue-history.v1" or not isinstance(mission, str) or not mission
            or not _valid_row(current, mission) or prior is not None and not _valid_row(prior, mission)
            or kind not in KINDS):
        raise GraphError("queue.history_invalid")
    previous = state.get(mission)
    if previous is not None and previous != prior:
        raise GraphError("queue.history_prior_mismatch")
    if kind == "queue.baseline":
        if previous is not None or prior is not None:
            raise GraphError("queue.history_baseline_repeated")
    elif kind == "queue.entered":
        if (prior is not None and prior.get("entered_at") or not current.get("entered_at")
                or current["interval"] != (int(prior["interval"] or 0) + 1 if prior else 1)):
            raise GraphError("queue.history_enter_invalid")
    elif (not prior or prior.get("entered_at") is None or current.get("entered_at") is not None
          or current["interval"] != prior["interval"]):
        raise GraphError("queue.history_leave_invalid")
    state[mission] = current


def comparison(conn):
    """Distinguish missing legacy facts from drift; neither is silently repaired."""
    expected = replay(conn)
    actual = {row["mission_id"]: dict(row) for row in conn.execute(
        "SELECT mission_id,entered_at,interval FROM mission_queue ORDER BY mission_id")}
    missing = sorted(actual.keys() - expected.keys())
    different = sorted(key for key in expected if expected[key] != actual.get(key))
    return {"equal": not missing and not different, "uncovered_legacy_rows": missing,
            "mismatched_rows": different, "recorded_rows": len(expected), "operational_rows": len(actual)}


def baseline(graph):
    """Explicit migration action: record only uncovered rows, never replace history."""
    with graph.transaction() as tx:
        if not graph.verify_integrity()["healthy"]:
            raise GraphError("queue.history_graph_unhealthy")
        result = comparison(tx.connection)
        if result["mismatched_rows"]:
            raise GraphError("queue.history_projection_mismatch")
        for mission_id in result["uncovered_legacy_rows"]:
            row = tx.execute("SELECT mission_id,entered_at,interval FROM mission_queue WHERE mission_id=?", (mission_id,)).fetchone()
            _record(graph, tx, "queue.baseline", None, dict(row))
        return {"baselined_rows": len(result["uncovered_legacy_rows"]), **comparison(tx.connection)}
