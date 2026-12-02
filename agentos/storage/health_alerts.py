"""Native canary episode selection and atomic engine-alert identity."""

from .database import StorageError, require_project, writer_snapshot
from .graph import EventFolds, GraphStore
from .notification_delivery import epoch

_EPISODES = EventFolds()


def episode(tx, engine, auth_shaped, *, marker=False):
    # Every Driver tick asks for every engine's episode, but canary history
    # grows only when a canary runs. Reuse the selection until an
    # engine.canary Event is appended (1.24 M full selections, 2,628 s of
    # database time in 43 h, 2026-10-08).
    return _EPISODES.read(tx, "engine.canary", (engine, auth_shaped),
                          lambda: _select(tx, engine, auth_shaped), before=marker)


def _select(tx, engine, auth_shaped):
    from .query_documents import available
    # Indexed kind/engine discriminators narrow the scan before the exact JSON
    # checks; decoding every Event payload timed out under load (2026-09-14).
    indexed = available(tx.conn, tx.scope, tx.project, "Event")
    document = "query_payload" if indexed else "convert_from(payload,'UTF8')::jsonb"
    narrowing = ("AND query_kind=md5('engine.canary') AND query_engine=md5(%s) " if indexed else "")
    row = tx.conn.execute(f"""
      WITH observations AS (
        SELECT id,{document} AS p FROM graph_nodes
        WHERE workspace_id=%s AND project_id=%s AND type='Event' {narrowing}
          AND {document}->>'kind'='engine.canary'
          AND {document}->>'engine'=%s
      ), last_pass AS (SELECT max(id) AS id FROM observations WHERE p->'passed'='true'::jsonb)
      SELECT p,(SELECT id FROM last_pass) AS last_pass,
        (SELECT id FROM observations WHERE p->'passed'='false'::jsonb
          AND id>coalesce((SELECT id FROM last_pass),'') ORDER BY id LIMIT 1) AS first_failure
      FROM observations ORDER BY id DESC LIMIT 1
      """, (tx.scope.workspace, tx.project, *([engine] if indexed else []), engine)).fetchone()
    if (row is None or row["p"].get("passed") is True or row["first_failure"] is None
            or row["last_pass"] is None and not auth_shaped(row["p"])):
        return None
    return row["first_failure"], row["p"]


def current(service, engine):
    return current_all(service, (engine,))[engine]


def current_all(service, engines):
    """``{engine: episode or None}`` from one snapshot and one canary marker."""
    graph = service.graph
    if not engines:
        return {}
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        require_project(conn, graph.scope, graph.project)
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        marker = EventFolds.marker(tx, "engine.canary")
        return {engine: episode(tx, engine, service._canary_auth_shaped, marker=marker) for engine in engines}


def existing(tx, service, engine, expected_episode):
    """``(observed, alert id or None)`` for a current episode; None when it has ended."""
    if epoch(tx)["epoch"] != service.notifier._notification_epoch:
        raise StorageError("storage.notification_worker_fenced")
    observed = episode(tx, engine, service._canary_auth_shaped)
    if observed is None or observed[0] != expected_episode:
        return None
    from .query_documents import literal_clause
    row = tx.conn.execute("SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Event' "
        + literal_clause(tx.conn, tx.scope, tx.project, 'Event', 'kind', 'engine.unhealthy')
        + "AND convert_from(payload,'UTF8')::jsonb->>'kind'='engine.unhealthy' "
        "AND convert_from(payload,'UTF8')::jsonb->>'engine'=%s "
        "AND convert_from(payload,'UTF8')::jsonb->>'episode'=%s ORDER BY id LIMIT 1",
        (tx.scope.workspace, tx.project, engine, expected_episode)).fetchone()
    return observed, row["id"] if row else None


def notify(service, engine, expected_episode):
    from agentos.notification_state import engine_alert
    graph = service.graph
    # An unhealthy engine stays unhealthy for many ticks and its alert already
    # exists. Find that under a snapshot, without the commit-order lock.
    with writer_snapshot(graph.database, graph.scope, graph.project) as conn:
        snapshot = GraphStore(conn, graph.scope, graph.project, project_only=True)
        found = existing(snapshot, service, engine, expected_episode)
        if found is None:
            return
        alert = snapshot.require(found[1]) if found[1] else None
    if alert is None:
        with graph.transaction() as tx:
            found = existing(tx, service, engine, expected_episode)
            if found is None:
                return
            observed, alert_id = found
            alert = tx.require(alert_id) if alert_id else tx.put_node("Event",
                engine_alert(engine, expected_episode, observed[1], service._engine_remediation(engine)), {"creator": "agentos"})
    service.notifier.notify(alert)
