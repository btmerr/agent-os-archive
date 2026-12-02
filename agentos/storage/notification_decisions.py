"""Scoped, atomic Decision routing into hold-down schedules or routine digests."""

import json

from .database import StorageError, writer_snapshot
from .graph import GraphStore
from .delivery_attempts import epoch
from .notification_pending import pending, receipt_source
from .query_documents import available


def recent_ack(tx, decision, now, window):
    title = str(decision.payload.get("title") or "")
    if not title:
        return False
    # Decoding every Decision payload took 2.0 s on the core and held the
    # commit-order lock (2026-11-10); the stored documents answer in 0.4 s.
    decision_doc, answer_doc = (
        f"{alias}.query_payload" if available(tx.conn, tx.scope, tx.project, node_type)
        else f"convert_from({alias}.payload,'UTF8')::jsonb" for alias, node_type in (("d", "Decision"), ("a", "Answer")))
    # The version 37 title digest finds the same-titled Decisions through an
    # index instead of comparing every Decision's title (329 ms, 2026-11-25).
    narrow = "AND d.query_title=md5(%s) " if decision_doc == "d.query_payload" and "\x00" not in title else ""
    return tx.conn.execute("SELECT 1 FROM graph_nodes d JOIN graph_edges e ON e.workspace_id=d.workspace_id "
        "AND e.project_id=d.project_id AND e.dst=d.id AND e.type='answers' AND e.kind='asserted' "
        "JOIN graph_nodes a ON a.workspace_id=e.workspace_id AND a.project_id=e.project_id AND a.id=e.src "
        "WHERE d.workspace_id=%s AND d.project_id=%s AND d.type='Decision' AND d.id<>%s "
        + narrow + f"AND {decision_doc}->>'title'=%s AND a.type='Answer' "
        f"AND {answer_doc}->>'choice'='acknowledge' "
        "AND greatest(0,%s-extract(epoch from a.created_at::timestamptz))<%s LIMIT 1",
        (tx.scope.workspace, tx.project, decision.id, *([title] if narrow else []), title, now, window)).fetchone() is not None


def attempt_count(tx, channel, now, window, recipient=None):
    """Decisions pushed or scheduled on the channel within the window.

    With ``recipient``, only that recipient's facts and Decision-wide ones
    count, so another person's pushes never spend this person's budget.
    """
    # The indexed effect and channel columns read 0.15 s where decoding every
    # Receipt took 1.7 s under the commit-order lock (core, 2026-11-10).
    source, params = receipt_source(tx, [
        'decision_push_scheduled', 'notification', 'notification_attempt', 'decision_push_suppressed',
        'approval_batch_attempt', 'approval_batch'], [channel])
    narrowing, scope = (("", ()) if recipient is None else
                        ("\n        AND (recipient IS NULL OR recipient=%s::jsonb)", (json.dumps(recipient),)))
    row = tx.conn.execute(source + """,
      facts AS (
        SELECT p->>'decision' AS decision, coalesce(p->'attempted_at',p->'scheduled_at') AS stamp, created_at,
          p->'recipient' AS recipient
        FROM receipts WHERE p->>'channel'=%s AND p->>'effect' IN (
          'decision_push_scheduled','notification','notification_attempt','decision_push_suppressed')
        UNION ALL
        SELECT member->>'decision',coalesce(p->'attempted_at',p->'flushed_at'),created_at,p->'recipient'
        FROM receipts CROSS JOIN LATERAL jsonb_array_elements(coalesce(nullif(p->'members','null'),'[]')) member
        WHERE p->>'channel'=%s AND p->>'effect' IN ('approval_batch_attempt','approval_batch')
      ), timed AS (
        SELECT decision, recipient, CASE WHEN jsonb_typeof(stamp)='number' THEN (stamp #>> '{}')::double precision
          ELSE extract(epoch from created_at::timestamptz) END AS at FROM facts
      ) SELECT count(DISTINCT decision) AS n FROM timed
        WHERE coalesce(decision,'')<>'' AND %s-at>=0 AND %s-at<%s""" + narrowing + """
      """, (*params, channel, channel, now, now, window, *scope)).fetchone()
    return row["n"]


def plan(tx, notifier, decision, now, tier, channel, recipients):
    """``(current, payloads, digest channel or None)`` to record, or None when nothing is owed."""
    from agentos.attention import (DECISION_RERAISE_WINDOW_SECONDS, DECISION_PUSH_BUDGET,
                                   DECISION_PUSH_BUDGET_WINDOW_SECONDS)
    from agentos.notification_decision import scheduled, queued
    if epoch(tx)["epoch"] != notifier._notification_epoch:
        raise StorageError("storage.notification_worker_fenced")
    current = tx.require(decision.id)
    if current.type != "Decision" or current.digest != decision.digest:
        raise StorageError("storage.notification_decision_mismatch")
    prior = tx.conn.execute("SELECT 1 FROM graph_nodes r JOIN graph_edges e "
        "ON e.workspace_id=r.workspace_id AND e.project_id=r.project_id AND e.src=r.id "
        "WHERE r.workspace_id=%s AND r.project_id=%s AND e.dst=%s "
        "AND e.type='receipt_of' AND e.kind='asserted' AND ("
        "convert_from(r.payload,'UTF8')::jsonb->>'effect'='notification' OR "
        "convert_from(r.payload,'UTF8')::jsonb->>'decision'=%s) LIMIT 1",
        (tx.scope.workspace, tx.project, decision.id, decision.id)).fetchone()
    if prior:
        return None
    payloads = []
    if channel is not None and not recent_ack(tx, current, now, DECISION_RERAISE_WINDOW_SECONDS):
        delay = notifier._hold_down_seconds(tier)

        def within_budget(recipient=None):
            return attempt_count(tx, channel.channel_id, now, DECISION_PUSH_BUDGET_WINDOW_SECONDS,
                                 recipient) < DECISION_PUSH_BUDGET
        # Each recipient is scheduled at their own quiet-hours boundary
        # unless their own rolling budget is spent.
        if recipients:
            payloads = [scheduled(current, channel, now, tier, delay,
                                  operational_path=channel.operational_path, **recipient)
                        for recipient in recipients if within_budget(recipient)]
        elif within_budget():
            payloads = [scheduled(current, channel, now, tier, delay)]
    if payloads:
        return current, payloads, None
    channels = notifier._digest_channels()
    if not channels:
        return None
    return current, [queued(current, channels[0], now)], channels[0]


def enqueue(notifier, decision, now):
    from agentos.attention import notification_tier_for_decision, TIER_FYI, policy_mod
    from agentos.notification_decision import recipient_scoped
    graph = notifier.graph
    # A recipient-scoped channel names its recipients outside the writer
    # transaction: each is checked under its own principal's access.
    tier = notification_tier_for_decision(decision)
    immediate = notifier._immediate_channels() if tier != TIER_FYI else []
    channel = immediate[0] if immediate else None
    recipients = channel.recipients() if channel is not None and recipient_scoped(channel) else []
    # The routing reads (prior receipt, recent acknowledgement, push budget)
    # took 0.4 s idle on the core (2026-11-25) under the commit-order lock.
    # They read only this project's graph, so they run in a snapshot. The
    # token is read before the snapshot: unchanged under the lock, the
    # snapshot saw every commit and its plan is what the lock would read;
    # otherwise the lock plans again. Receipts are append-only, so a
    # Decision the snapshot finds routed stays routed.
    before = graph.project_mutation_token()
    with writer_snapshot(graph.database, graph.scope, graph.project) as conn:
        planned = plan(GraphStore(conn, graph.scope, graph.project, project_only=True),
                       notifier, decision, now, tier, channel, recipients)
    if planned is None:
        return
    with graph.transaction() as tx:
        if graph.project_mutation_token() != before:
            planned = plan(tx, notifier, decision, now, tier, channel, recipients)
            if planned is None:
                return
        elif epoch(tx)["epoch"] != notifier._notification_epoch:
            raise StorageError("storage.notification_worker_fenced")
        current, payloads, channel = planned
        for payload in payloads:
            receipt = tx.put_node("Receipt", payload, {"creator": "agentos"})
            tx.put_edge(receipt.id, current.id, "receipt_of")
    if channel is None:
        return
    # The digest-size check reads every unattempted member of the channel and
    # can pass the 5 s statement timeout under load. Inside the transaction it
    # held the commit-order lock that long and rolled the queued decision
    # back (2026-11-25: a 5.25 s rolled-back hold every few seconds). The
    # committed snapshot sees this receipt, so the answer is the same.
    with writer_snapshot(graph.database, graph.scope, graph.project) as conn:
        members = pending(GraphStore(conn, graph.scope, graph.project, project_only=True), channel.channel_id)
    if len(members) >= policy_mod.get_int("notify.digest_max_count"):
        notifier._flush_channel(channel, None, now, None)
