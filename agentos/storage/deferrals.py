"""Read GitHub quota holds and record their owner Decisions; never claim, release, or replay."""

import json

from agentos.ids import utc_now
from .query_pages import complete_rows
from .database import StorageError, require_project, validate_pair_page
from .journal import envelopes


FIELDS = "run_id,stage,mission_id,not_before,delegated_by,status,source_position"


def pending_reconciliation(graph, now):
    # Imported holds remain fenced evidence until an owner reconciles them.
    # A startup tick may report them but cannot adopt old claims or replay work.
    # A read-only tick: a snapshot read never joins the queue of short
    # writers on the workspace commit-order lock (2026-09-25).
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        rows = list(complete_rows(conn, 'SELECT run_id,stage FROM github_deferrals WHERE workspace_id=%s '
            'AND project_id=%s AND not_before<=%s ORDER BY not_before,run_id,stage ',
            (graph.scope.workspace, graph.project, now)))

        return [dict(row, outcome='reconciliation_required') for row in rows]


QUOTA_KIND = "github_quota_recovery"
COOLDOWN = "github.cooldown_observed"


def episode(hold):
    return f"{hold['run_id']}:{hold['stage']}:{int(hold['not_before'])}"


def quota_decisions(conn, scope, project, *, episode_id=None):
    """Each recorded quota Decision's episode and whether an Answer settles it."""
    from .query_documents import literal_clause
    query = ("SELECT d.id, convert_from(d.payload,'UTF8')::jsonb->>'quota_episode' AS episode, EXISTS("
        "SELECT 1 FROM graph_edges e JOIN graph_nodes a ON a.workspace_id=e.workspace_id AND a.id=e.src "
        "WHERE e.workspace_id=d.workspace_id AND e.dst=d.id AND e.type='answers' AND a.type='Answer') AS answered "
        "FROM graph_nodes d WHERE d.workspace_id=%s AND d.project_id=%s AND d.type='Decision' "
        + literal_clause(conn, scope, project, "Decision", "kind", QUOTA_KIND, alias="d.")
        + "AND convert_from(d.payload,'UTF8')::jsonb->>'kind'=%s")
    parameters = [scope.workspace, project, QUOTA_KIND]
    if episode_id is not None:
        query += " AND convert_from(d.payload,'UTF8')::jsonb->>'quota_episode'=%s"
        parameters.append(episode_id)
    return conn.execute(query + " ORDER BY d.created_at,d.id", parameters).fetchall()


def holds_in(conn, scope, project):
    """Imported rows, then the newest native cooldown per run and stage.

    An imported hold is preserved evidence and wins for its run and stage,
    as it does for the recorded cooldown window.
    """
    holds = {}
    for row in conn.execute("SELECT run_id,stage,mission_id,not_before,delegated_by FROM github_deferrals "
            "WHERE workspace_id=%s AND project_id=%s", (scope.workspace, project)).fetchall():
        holds[(row["run_id"], row["stage"])] = dict(row, not_before=int(row["not_before"]), source="imported")
    for row in conn.execute("SELECT DISTINCT ON (stream) body FROM journal WHERE workspace_id=%s "
            "AND project_id=%s AND kind=%s ORDER BY stream,version DESC", (scope.workspace, project, COOLDOWN)):
        payload = json.loads(bytes(row["body"]))["payload"]
        holds.setdefault((payload["run_id"], payload["stage"]), {
            "run_id": payload["run_id"], "stage": payload["stage"], "mission_id": payload["mission_id"],
            "not_before": int(payload["reset_epoch"]), "delegated_by": payload["delegated_by"], "source": "native"})
    return list(holds.values())


def open_holds(graph):
    """Holds whose episode has no answered quota Decision, with their count and earliest time."""
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        decisions = {}
        for row in quota_decisions(conn, graph.scope, graph.project):
            known = decisions.setdefault(row["episode"], {"answered": False, "decision_id": None})
            known["answered"] = known["answered"] or row["answered"]
            if not row["answered"] and known["decision_id"] is None:
                known["decision_id"] = row["id"]
        holds = []
        for hold in holds_in(conn, graph.scope, graph.project):
            recorded = decisions.get(episode(hold), {"answered": False, "decision_id": None})
            if not recorded["answered"]:
                holds.append(dict(hold, episode=episode(hold), decision_id=recorded["decision_id"]))
    holds.sort(key=lambda hold: (hold["not_before"], hold["run_id"], hold["stage"]))
    return {"holds": holds, "count": len(holds), "next_retry_at": holds[0]["not_before"] if holds else None}


def offer(graph, hold, *, observed_at):
    """Record one owner Decision for a due hold's episode; it runs no GitHub action."""
    from agentos.delivery_cards import quota_payload
    with graph.transaction() as tx:
        prior = quota_decisions(tx.conn, tx.scope, tx.project, episode_id=episode(hold))
        if prior:
            return tx.require(prior[0]["id"]), False
        mission = tx.require(hold["mission_id"])
        payload = quota_payload(mission, hold, episode=episode(hold), observed_at=observed_at)
        decision = tx.put_node("Decision", payload, {"creator": "agentos", "mission": mission.id})
        tx.put_edge(decision.id, mission.id, "decides")
        event = tx.put_node("Event", {"kind": "github.quota_recovery_requested", "at": utc_now(),
            "decision_id": decision.id, "stage": hold["stage"], "not_before": hold["not_before"],
            "episode": payload["quota_episode"], "automatic_action": False}, {"creator": "agentos"})
        tx.put_edge(hold["run_id"], event.id, "produced")
        return decision, True


def normalized(row):
    """Keep source epochs and delegation exactly; old claims are archive evidence."""
    if (set(row) != {"run_id", "stage", "mission_id", "not_before", "delegated_by", "claimed_at"}
            or any(not isinstance(row[field], str) or not row[field] for field in ("run_id", "stage", "mission_id"))
            or row["delegated_by"] is not None and not isinstance(row["delegated_by"], str)
            or any(type(row[field]) is not int or not -(2**63) <= row[field] < 2**63
                   for field in ("not_before", "claimed_at") if field == "not_before" or row[field] is not None)):
        raise StorageError("storage.legacy_deferral_row_invalid")
    return {key: value for key, value in row.items() if key != "claimed_at"} | {"status": "reconciliation_required"}


class DeferralStore:
    def __init__(self, database):
        self.database = database

    def page(self, scope, project, *, after=None, limit=100):
        validate_pair_page(after, limit, error="storage.invalid_deferral_page")
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project)
            query = f"SELECT {FIELDS} FROM github_deferrals WHERE workspace_id=%s AND project_id=%s"
            parameters = [scope.workspace, project]
            if after is not None:
                query += " AND (run_id,stage)>(%s,%s)"
                parameters.extend(after)
            rows = conn.execute(query + " ORDER BY run_id,stage LIMIT %s", (*parameters, limit + 1)).fetchall()
            items = rows[:limit]
            return {"items": items, "next_after": [items[-1]["run_id"], items[-1]["stage"]] if len(rows) > limit else None}


def verify(conn, workspace, blobs):
    """Compare retained rows, exact source archives, and the adoption receipt."""
    from psycopg.rows import dict_row

    expected = {}
    for fact in envelopes(conn, workspace, "github_deferral.baseline"):
        payload = fact["payload"]
        archive = blobs.read_json(payload["legacy_ref"])
        current = normalized(archive["row"])
        key = (current["run_id"], current["stage"])
        if (archive["schema"] != "agentos.legacy-github-deferral.v1"
                or archive["project"] != fact["project"] or current != payload["current"]
                or fact["version"] != 0 or key in expected):
            raise StorageError("storage.legacy_deferral_archive_mismatch")
        expected[key] = {**current, "project_id": fact["project"], "source_position": fact["position"]}
    imports = list(envelopes(conn, workspace, "github_deferrals.imported"))
    if len(imports) > 1 or expected and not imports or imports and imports[0]["payload"]["rows"] != len(expected):
        raise StorageError("storage.legacy_deferral_receipt_mismatch")
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(f"SELECT project_id,{FIELDS} FROM agentos.github_deferrals WHERE workspace_id=%s", (workspace,))
        actual = {(row["run_id"], row["stage"]): dict(row) | {"project_id": str(row["project_id"])} for row in rows}
    differences = sorted(key for key in expected.keys() | actual.keys() if expected.get(key) != actual.get(key))
    return {"equal": not differences, "rows": len(actual), "difference_count": len(differences),
            "differences": [list(key) for key in differences[:100]], "archives_verified": len(expected)}
