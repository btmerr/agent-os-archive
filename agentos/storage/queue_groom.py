"""Scoped grooming heartbeats with one graph Receipt per changed outcome.

A changed outcome appends one journal row and one Receipt. An unchanged one
only updates the project's row in queue_groom_heartbeat (schema version 39).
Before 2026-11-26 every observation appended a journal row: 161,963 rows on
the live core, about 2,495 per idle day, nearly all unchanged.
"""

from datetime import datetime
import json

from agentos.ids import content_digest
from .database import StorageError, require_job_renewal, require_project
from .journal import append, envelopes

FIELDS = frozenset({"retired", "suggested", "deferred", "kept", "withdrawn", "degraded"})
#: Added 2026-11-06: Ideas held because requirements remain open. Observations
#: recorded before then lack it and must still verify.
OPTIONAL_FIELDS = frozenset({"held"})
KIND = "queue.groom_observed"


def _observation(outcome, observed_at):
    if (not isinstance(outcome, dict) or not FIELDS <= set(outcome) <= FIELDS | OPTIONAL_FIELDS
            or any(not isinstance(items, list) for items in outcome.values())):
        raise ValueError("storage.queue_groom_outcome_invalid")
    raw = json.dumps(outcome, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    if len(raw.encode("utf-8")) > 4 * 1024 * 1024:
        raise ValueError("storage.queue_groom_outcome_too_large")
    if not isinstance(observed_at, str) or len(observed_at) > 64 or datetime.fromisoformat(
            observed_at.replace("Z", "+00:00")).utcoffset() is None:
        raise ValueError("storage.queue_groom_time_invalid")
    frozen = json.loads(raw)
    return {"observed_at": observed_at, "outcome": frozen, "fingerprint": content_digest(frozen)}


def _heartbeat_consistent(beat, event):
    """The heartbeat names the newest journal row and is never behind it."""
    payload = event["payload"]
    return ((beat["source_position"], beat["fingerprint"], beat["receipt_id"])
            == (event["position"], payload["fingerprint"], payload["receipt_id"])
            and (beat["version"] > event["version"]
                 or beat["version"] == event["version"] and beat["observed_at"] == payload["observed_at"]))


def _latest(conn, scope, project, *, lock=False):
    """The newest observation: the heartbeat when it is newer, else the newest journal row.

    With lock, the heartbeat row stays locked until commit. An unchanged
    observation updates that row without the commit-order lock, so a changed
    one must hold it to read a version no one else can advance.
    """
    row = conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s AND stream=%s "
                       "ORDER BY version DESC LIMIT 1", (scope.workspace, project, f"queue-groom:{project}")).fetchone()
    event = json.loads(bytes(row["body"])) if row else None
    beat = conn.execute("SELECT observed_at,fingerprint,receipt_id,version,source_position FROM queue_groom_heartbeat "
                        "WHERE workspace_id=%s AND project_id=%s" + (" FOR UPDATE" if lock else ""),
                        (scope.workspace, project)).fetchone()
    if (event is not None and event["kind"] != KIND or event is None and beat is not None
            or beat is not None and not _heartbeat_consistent(beat, event)):
        raise StorageError("storage.queue_groom_history_mismatch")
    if event is None:
        return None
    shown = {**event["payload"], "version": event["version"], "source_position": event["position"]}
    if beat is None or beat["version"] == event["version"]:
        return shown
    return {**shown, "observed_at": beat["observed_at"], "changed": False, "version": beat["version"]}


def latest(graph):
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        require_project(conn, graph.scope, graph.project)
        return _latest(conn, graph.scope, graph.project)


def record(graph, outcome, observed_at):
    observation = _observation(outcome, observed_at)
    with graph.database.transaction(graph.scope) as conn:
        # Unchanged outcome: advance the heartbeat only. This takes the row
        # lock and not the commit-order lock, so it never queues behind other
        # journal writers. The fingerprint test re-runs on the row a
        # concurrent changed outcome committed.
        require_job_renewal(conn, graph.scope, graph.project)
        beat = conn.execute("UPDATE queue_groom_heartbeat SET observed_at=%s,version=version+1 "
                            "WHERE workspace_id=%s AND project_id=%s AND fingerprint=%s "
                            "RETURNING receipt_id,version,source_position",
                            (observed_at, graph.scope.workspace, graph.project, observation["fingerprint"])).fetchone()
    if beat is not None:
        return {**observation, "receipt_id": beat["receipt_id"], "changed": False,
                "version": beat["version"], "source_position": beat["source_position"]}
    with graph.transaction() as tx:
        # The commit-order lock, then the heartbeat row lock: independent
        # groomers agree on the preceding observation.
        previous = _latest(tx.conn, graph.scope, graph.project, lock=True)
        changed = previous is None or previous["fingerprint"] != observation["fingerprint"]
        version = previous["version"] + 1 if previous else 0
        if changed:
            receipt = tx.put_node("Receipt", {"effect": "queue_groom_sweep", "at": observed_at,
                "fingerprint": observation["fingerprint"], **observation["outcome"]}, {"creator": "agentos"})
            receipt_id = receipt.id
            position = append(tx.conn, graph.scope, graph.project, stream=f"queue-groom:{graph.project}",
                              version=version, kind=KIND, payload={**observation, "receipt_id": receipt_id, "changed": True})
        else:
            # A project last seen before version 39 has no heartbeat yet.
            receipt_id, position = previous["receipt_id"], previous["source_position"]
        tx.conn.execute("INSERT INTO queue_groom_heartbeat(workspace_id,project_id,observed_at,fingerprint,receipt_id,"
                        "version,source_position) VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (workspace_id,project_id) "
                        "DO UPDATE SET observed_at=EXCLUDED.observed_at,fingerprint=EXCLUDED.fingerprint,"
                        "receipt_id=EXCLUDED.receipt_id,version=EXCLUDED.version,source_position=EXCLUDED.source_position",
                        (graph.scope.workspace, graph.project, observed_at, observation["fingerprint"], receipt_id,
                         version, position))
        return {**observation, "receipt_id": receipt_id, "changed": changed, "version": version, "source_position": position}


def _version_follows(event, previous, changed):
    """Each row follows the last by one. Since version 39 a changed row may skip
    the versions of the unchanged observations that only moved the heartbeat."""
    if previous is None:
        return event["version"] == 0
    return event["version"] == previous["version"] + 1 or changed and event["version"] > previous["version"]


def verify(conn, workspace):
    heads, receipts, observations = {}, set(), 0
    for event in envelopes(conn, workspace, KIND):
        project, body = event["project"], event["payload"]
        previous = heads.get(project)
        observation = _observation(body["outcome"], body["observed_at"])
        changed = previous is None or previous["payload"]["fingerprint"] != observation["fingerprint"]
        if (event["stream"] != f"queue-groom:{project}" or not _version_follows(event, previous, changed)
                or type(body["changed"]) is not bool
                or body != {**observation, "receipt_id": body["receipt_id"], "changed": changed}
                or not changed and body["receipt_id"] != previous["payload"]["receipt_id"]):
            raise StorageError("storage.queue_groom_history_mismatch")
        if changed:
            if body["receipt_id"] in receipts:
                raise StorageError("storage.queue_groom_history_mismatch")
            row = conn.execute("SELECT payload,provenance FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s "
                               "AND id=%s AND type='Receipt'", (workspace, project, body["receipt_id"])).fetchone()
            expected = {"effect": "queue_groom_sweep", "at": body["observed_at"],
                        "fingerprint": body["fingerprint"], **body["outcome"]}
            if row is None or json.loads(bytes(row[0])) != expected or json.loads(bytes(row[1])).get("creator") != "agentos":
                raise StorageError("storage.queue_groom_receipt_mismatch")
            receipts.add(body["receipt_id"])
        heads[project], observations = event, observations + 1
    # A database restored from before version 39 has no heartbeat table, and
    # no heartbeat rows can exist there (2026-11-26: the rollback restore test
    # verified a version-38 checkpoint and failed on the missing table).
    present = conn.execute("SELECT to_regclass('agentos.queue_groom_heartbeat') IS NOT NULL").fetchone()[0]
    beats = conn.execute("SELECT project_id,observed_at,fingerprint,receipt_id,version,source_position "
                         "FROM agentos.queue_groom_heartbeat WHERE workspace_id=%s",
                         (workspace,)).fetchall() if present else []
    for project, *values in beats:
        beat = dict(zip(("observed_at", "fingerprint", "receipt_id", "version", "source_position"), values))
        head = heads.get(str(project))
        if head is None or not _heartbeat_consistent(beat, head):
            raise StorageError("storage.queue_groom_heartbeat_mismatch")
        _observation(head["payload"]["outcome"], beat["observed_at"])
    return {"equal": True, "projects": len(heads), "observations": observations, "changed_receipts": len(receipts),
            "heartbeats": len(beats)}
