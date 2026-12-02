"""Advisory warnings bound to the current queue interval, run, or open Decision."""

from datetime import timezone

from agentos.notification_state import queued_state
from .database import StorageError, writer_snapshot
from .graph import GraphStore
from .notification_delivery import epoch
from .notification_pending import pending


def binding(tx, anchor, note):
    if anchor.type == "Decision":
        if (note["state"] != "DECISION_UNANSWERED" or note["event_class"] != "decision_reminder"
                or note["transition"] != f"decision:{anchor.id}"):
            raise StorageError("storage.notification_warning_mismatch")
        options = anchor.payload.get("options")
        if not isinstance(options, list) or not any(isinstance(option, str) and option.strip() for option in options):
            return None
        closed = tx.conn.execute("SELECT 1 FROM graph_edges WHERE workspace_id=%s AND project_id=%s AND dst=%s "
            "AND type IN ('answers','supersedes') AND kind='asserted' LIMIT 1", (tx.scope.workspace, tx.project, anchor.id)).fetchone()
        return None if closed else {"decision": anchor.id}
    if anchor.type != "Mission" or note["event_class"] not in {
            "mission_overdue", "mission_queued", "draft_aging", "live_regression", "workflow_effect_failed"}:
        raise StorageError("storage.notification_warning_mismatch")
    row = tx.conn.execute("SELECT m.state,m.run_id,m.updated_at,q.interval,q.entered_at FROM missions m "
        "LEFT JOIN queue_entries q ON q.workspace_id=m.workspace_id AND q.project_id=m.project_id AND q.mission_id=m.id "
        "WHERE m.workspace_id=%s AND m.project_id=%s AND m.id=%s", (tx.scope.workspace, tx.project, anchor.id)).fetchone()
    if row is None:
        return None
    if note["event_class"] == "workflow_effect_failed":
        failed = tx.conn.execute("SELECT receipt_id FROM effects WHERE workspace_id=%s AND project_id=%s "
            "AND mission_id=%s AND id::text=%s AND state IN ('failed','ambiguous') AND receipt_id IS NOT NULL",
            (tx.scope.workspace, tx.project, anchor.id, str(note["transition"]))).fetchone()
        receipt = tx.get(failed["receipt_id"]) if failed else None
        if (note["state"] != "WORKFLOW_EFFECT_FAILED" or receipt is None or receipt.type != "Receipt"
                or receipt.payload.get("effect") != "workflow_effect_failure"
                or receipt.payload.get("effect_id") != note["transition"]
                or receipt.payload.get("mission") != anchor.id):
            return None
        return {"mission_state": row["state"], "run_id": row["run_id"],
                "updated_at": row["updated_at"].isoformat(), "failure_receipt": receipt.id}
    if note['event_class'] == 'draft_aging':
        thresholds = {'aging-24h': 86400, 'aging-72h': 259200, 'aging-7d': 604800}
        age = tx.conn.execute('SELECT extract(epoch FROM clock_timestamp()-%s::timestamptz) AS age',
                              (row['updated_at'],)).fetchone()['age']
        if (row['state'] != 'DRAFT_READY' or note['state'] != 'DRAFT_READY'
                or note['transition'] not in thresholds or age < thresholds[note['transition']]):
            return None
        return {'mission_state': row['state'], 'run_id': row['run_id'], 'updated_at': row['updated_at'].isoformat()}
    if note['event_class'] == 'live_regression':
        from agentos.live_proof import ACTOR
        criterion, _, prior_id = str(note['transition']).rpartition(':')
        prior = tx.get(prior_id)
        if (row['state'] != 'MERGED' or note['state'] is not None or prior is None
                or prior.type != 'Event' or prior.provenance.get('creator') != ACTOR
                or any(prior.payload.get(k) != v for k, v in {'kind': 'live.probe',
                    'mission_id': anchor.id, 'criterion': criterion, 'signal': 'passed'}.items())):
            return None
        from .query_documents import literal_clause
        latest = tx.conn.execute("SELECT id,convert_from(payload,'UTF8')::jsonb->>'signal' AS signal "
            "FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Event' "
            + literal_clause(tx.conn, tx.scope, tx.project, 'Event', 'kind', 'live.probe')
            + "AND convert_from(payload,'UTF8')::jsonb->>'kind'='live.probe' "
            "AND convert_from(payload,'UTF8')::jsonb->>'mission_id'=%s "
            "AND convert_from(payload,'UTF8')::jsonb->>'criterion'=%s "
            "AND convert_from(provenance,'UTF8')::jsonb->>'creator'=%s ORDER BY id DESC LIMIT 1",
            (tx.scope.workspace, tx.project, anchor.id, criterion, ACTOR)).fetchone()
        if not latest or latest['signal'] != 'failed' or latest['id'] <= prior_id:
            return None
        return {'mission_state': 'MERGED', 'last_pass': prior_id, 'criterion': criterion, 'failed_observation': latest['id']}
    if row["state"] not in {"APPROVED", "RUNNING", "VERIFYING", "REVIEWING", "WAITING"}:
        return None
    if note["event_class"] == "mission_queued":
        if (row["state"] != "APPROVED" or row["entered_at"] is None
                or note["state"] != "QUEUED" or note["transition"] != row["interval"]):
            return None
        return {"mission_state": "APPROVED", "queue_interval": row["interval"]}
    updated = row["updated_at"].astimezone(timezone.utc).isoformat(timespec="microseconds")
    transition = f"{row['state']}:{row['interval']}" if row["state"] == "APPROVED" else f"{row['state']}:{row['run_id'] or updated}"
    if (note["state"] != f"OVERDUE_{row['state']}" or note["transition"] != transition
            or row["state"] == "APPROVED" and row["entered_at"] is None):
        return None
    return {"mission_state": row["state"], "run_id": row["run_id"], "updated_at": updated,
            "queue_interval": row["interval"] if row["state"] == "APPROVED" else None}


def due(tx, notifier, anchor, note, channel, current=None, *, fenced=False):
    """The current anchor and its warning binding when a warning is still owed.

    ``fenced`` means the caller already checked the worker epoch in ``tx``.
    """
    if not fenced and epoch(tx)["epoch"] != notifier._notification_epoch:
        raise StorageError("storage.notification_worker_fenced")
    current = current if current is not None and current.id == anchor.id else tx.require(anchor.id)
    if current.digest != anchor.digest:
        raise StorageError("storage.notification_target_mismatch")
    observed = binding(tx, current, note)
    if observed is None:
        return None
    prior = tx.conn.execute("SELECT 1 FROM graph_nodes n JOIN graph_edges e "
        "ON e.workspace_id=n.workspace_id AND e.project_id=n.project_id AND e.src=n.id "
        "WHERE n.workspace_id=%s AND n.project_id=%s AND n.type='Receipt' AND e.dst=%s "
        "AND e.type='receipt_of' AND e.kind='asserted' AND convert_from(n.payload,'UTF8')::jsonb->>'effect'='state_notification' "
        "AND convert_from(n.payload,'UTF8')::jsonb->>'channel'=%s AND convert_from(n.payload,'UTF8')::jsonb->>'state' IS NOT DISTINCT FROM %s "
        "AND convert_from(n.payload,'UTF8')::jsonb->>'transition'=%s LIMIT 1",
        (tx.scope.workspace, tx.project, anchor.id, channel.channel_id, note["state"], str(note["transition"]))).fetchone()
    return None if prior else (current, observed)


def enqueue(notifier, anchor, note, channel):
    from agentos.attention import policy_mod
    graph = notifier.graph
    # Most ticks find the warning not due or already sent. Check under a
    # snapshot so those ticks never queue for the commit-order lock or hold
    # it across the payload scans above.
    with writer_snapshot(graph.database, graph.scope, graph.project) as conn:
        if due(GraphStore(conn, graph.scope, graph.project, project_only=True), notifier, anchor, note, channel) is None:
            return False
    with graph.transaction() as tx:
        owed = due(tx, notifier, anchor, note, channel)
        if owed is None:
            return False
        current, observed = owed
        payload = queued_state(current, note, channel.channel_id, float(notifier._now()))
        payload["warning_binding"] = observed
        if current.type == "Decision":
            payload.update(mission=None, decision=current.id)
            payload["notification_payload"].update(mission=None, decision=current.id)
        receipt = tx.put_node("Receipt", payload, {"creator": "agentos"})
        tx.put_edge(receipt.id, current.id, "receipt_of")
    # The digest-size check reads every unattempted member of the channel. It
    # usually takes 10 ms but spikes past the 5 s statement timeout under
    # load; inside the transaction it held the commit-order lock that long
    # and rolled the warning back (2026-11-24/25: 266 holds, all rolled
    # back, one Build dispatch refused). The committed snapshot sees this
    # receipt, so the answer is the same.
    with writer_snapshot(graph.database, graph.scope, graph.project) as conn:
        members = pending(GraphStore(conn, graph.scope, graph.project, project_only=True), channel.channel_id)
    return len(members) >= policy_mod.get_int("notify.digest_max_count")


def owed(notifier, warnings):
    """The ``(anchor, note)`` pairs some channel still owes, from one snapshot.

    A watchdog tick re-offers every overdue Decision and Mission, and nearly
    all were warned already. Deciding that in one snapshot with one batched
    anchor read replaces a transaction and a node fetch per anchor; enqueue
    still re-checks each remaining pair before it records anything.
    """
    channels = notifier._digest_channels()
    if not channels or not warnings:
        return []
    graph = notifier.graph
    with writer_snapshot(graph.database, graph.scope, graph.project) as conn:
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        if epoch(tx)["epoch"] != notifier._notification_epoch:
            raise StorageError("storage.notification_worker_fenced")
        current = tx.get_many(anchor.id for anchor, _ in warnings)
        return [(anchor, note) for anchor, note in warnings if any(due(
            tx, notifier, anchor, note, channel, current.get(anchor.id), fenced=True) is not None for channel in channels)]


def notify(notifier, anchor, note):
    for channel in notifier._digest_channels():
        if enqueue(notifier, anchor, note, channel):
            notifier._flush_channel(channel, None, float(notifier._now()), None)
