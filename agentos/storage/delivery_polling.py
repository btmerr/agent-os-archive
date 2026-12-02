"""Scoped native polling timestamps and cooldown evidence; never retry authority."""

import json
import re

from agentos.ids import content_digest
from .database import StorageError, require_project
from .delivery_settlement import record_binding, related
from .graph import GraphStore
from .ideas import require_complete
from .journal import append, envelopes

POLL, COOLDOWN = "github.poll_completed", "github.cooldown_observed"


def stream(project, kind, payload):
    identity = [payload["repository"], payload["number"]] if kind == POLL else [payload["run_id"], payload["stage"]]
    return f"{kind}:{project}:{content_digest(identity)}"


def latest(conn, scope, project, kind, identity):
    row = conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s AND stream=%s "
        "ORDER BY version DESC LIMIT 1", (scope.workspace, project, stream(project, kind, identity))).fetchone()
    fact = json.loads(bytes(row["body"])) if row else None
    if fact is not None and fact["kind"] != kind:
        raise StorageError("storage.github_observation_history_mismatch")
    return fact


def validated(kind, payload):
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    if len(raw.encode("utf-8")) > 1024 * 1024:
        raise ValueError("storage.github_observation_too_large")
    frozen = json.loads(raw)
    required = {"mission_id", "run_id"}
    if kind == POLL:
        required |= {"pr_id", "repository", "number", "observed_at", "base_commit"}
        if (type(frozen["number"]) is not int or frozen["number"] <= 0 or type(frozen["observed_at"]) is not int
                or not isinstance(frozen["repository"], str) or not frozen["repository"]
                or frozen["base_commit"] is not None and re.fullmatch(r"[0-9a-fA-F]{40}", frozen["base_commit"]) is None):
            raise ValueError("storage.github_poll_invalid")
    elif kind == COOLDOWN:
        required |= {"stage", "reset_epoch", "quota", "delegated_by"}
        if (type(frozen["reset_epoch"]) is not int or not isinstance(frozen["quota"], dict)
                or not isinstance(frozen["stage"], str) or not 1 <= len(frozen["stage"]) <= 128
                or frozen["delegated_by"] is not None and not isinstance(frozen["delegated_by"], str)):
            raise ValueError("storage.github_cooldown_invalid")
    else:
        raise ValueError("storage.github_observation_kind_invalid")
    if set(frozen) != required or any(not isinstance(frozen[key], str) or not frozen[key] for key in ("mission_id", "run_id")):
        raise ValueError("storage.github_observation_invalid")
    return frozen


def record(tx, kind, payload):
    payload = validated(kind, payload)
    previous = latest(tx.conn, tx.scope, tx.project, kind, payload)
    # Two completed reads in the same second are distinct observations. Their
    # commit order must show whether a success came after a cooldown.
    return append(tx.conn, tx.scope, tx.project, stream=stream(tx.project, kind, payload),
        version=previous["version"] + 1 if previous else 0, kind=kind, payload=payload)


def poll_state(graph, run_id, pr_record):
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        require_project(conn, graph.scope, graph.project)
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        record_binding(tx, run_id, pr_record)
        retained = conn.execute("SELECT not_before FROM github_deferrals WHERE workspace_id=%s AND run_id=%s AND stage='observation'",
                                (graph.scope.workspace, run_id)).fetchone()
        # An old hold is preserved evidence, not permission to resume when its
        # clock expires. Reconciliation must explicitly resolve it first.
        if retained is not None:
            deferred = {"not_before": retained["not_before"], "reconciliation_required": True}
        else:
            cooldown = latest(conn, graph.scope, graph.project, COOLDOWN, {"run_id": run_id, "stage": "observation"})
            deferred = {"not_before": cooldown["payload"]["reset_epoch"]} if cooldown else None
        previous = latest(conn, graph.scope, graph.project, POLL, {"repository": pr_record.repository, "number": pr_record.number})
        if retained is None and cooldown and previous and previous["position"] > cooldown["position"]:
            deferred = None
        return deferred, previous["payload"] if previous else None


def cooldown_window(graph, run_id, stage):
    """The recorded GitHub quota window for one run+stage, or None.

    An imported hold is preserved evidence and wins; otherwise the newest
    native cooldown observation names the window.
    """
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        require_project(conn, graph.scope, graph.project)
        retained = conn.execute("SELECT not_before FROM github_deferrals WHERE workspace_id=%s AND run_id=%s AND stage=%s",
                                (graph.scope.workspace, run_id, stage)).fetchone()
        if retained is not None:
            return int(retained["not_before"])
        cooldown = latest(conn, graph.scope, graph.project, COOLDOWN, {"run_id": run_id, "stage": stage})
        return int(cooldown["payload"]["reset_epoch"]) if cooldown else None


def database_epoch(conn):
    return conn.execute("SELECT floor(extract(epoch FROM clock_timestamp()))::bigint AS epoch").fetchone()["epoch"]


def poll_completed(graph, run_id, pr_record, base_commit):
    with graph.transaction() as tx:
        mission, run, pr = record_binding(tx, run_id, pr_record)
        now = database_epoch(tx.conn)
        return record(tx, POLL, {"mission_id": mission.id, "run_id": run.id, "pr_id": pr.id,
            "repository": pr_record.repository, "number": pr_record.number, "observed_at": now, "base_commit": base_commit})


def defer(graph, mission_id, run_id, *, stage, reset_epoch, quota, delegated_by):
    payload = validated(COOLDOWN, {"mission_id": mission_id, "run_id": run_id, "stage": stage,
                                  "reset_epoch": reset_epoch, "quota": quota, "delegated_by": delegated_by})
    with graph.transaction() as tx:
        require_complete(tx)
        run = tx.require(run_id)
        missions = related(tx, run_id, "executed_as", "in")
        if (run.type != "Run" or len(missions) != 1 or missions[0].type != "Mission"
                or missions[0].id != mission_id or run.provenance.get("mission") != mission_id):
            raise StorageError("storage.delivery_binding_mismatch")
        return record(tx, COOLDOWN, payload)


def verify(conn, workspace):
    counts = {}
    for kind in (POLL, COOLDOWN):
        heads = {}
        for fact in envelopes(conn, workspace, kind):
            payload = validated(kind, fact["payload"])
            identity = stream(fact["project"], kind, payload)
            if fact["stream"] != identity or fact["version"] != heads.get(identity, -1) + 1:
                raise StorageError("storage.github_observation_history_mismatch")
            heads[identity] = fact["version"]
        counts[kind] = sum(version + 1 for version in heads.values())
    return {"equal": True, "polls": counts[POLL], "cooldowns": counts[COOLDOWN]}
