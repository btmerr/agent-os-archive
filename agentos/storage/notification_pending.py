"""Scoped pending digest members, including all historical attempt evidence."""

from .query_pages import complete_rows
from .database import StorageError, require_project
from .query_documents import available


RECEIPTS = """
WITH receipts AS NOT MATERIALIZED (
 SELECT id, created_at, convert_from(payload,'UTF8')::jsonb AS p FROM graph_nodes
 WHERE workspace_id=%s AND project_id=%s AND type='Receipt'
)
"""


def receipt_source(tx, effects, channels):
    params = [tx.scope.workspace, tx.project]
    if not available(tx.conn, tx.scope, tx.project, 'Receipt'):
        return RECEIPTS, params
    params.extend((effects, channels))
    return ("WITH receipts AS NOT MATERIALIZED (SELECT id,created_at,query_payload AS p FROM graph_nodes "
        "WHERE workspace_id=%s AND project_id=%s AND type='Receipt' "
        "AND query_effect=ANY(ARRAY(SELECT md5(value) FROM unnest(%s::text[]) value)) "
        "AND query_channel=ANY(ARRAY(SELECT md5(value) FROM unnest(%s::text[]) value)))", params)


# The full-history relation: every queued, attempted and backed-off receipt.
HISTORY = """,
    queued AS (
      SELECT id,p,coalesce(nullif(p->>'member_id',''),
        coalesce(p->>'mission','') || ':' || coalesce(p->>'state','None') || ':' ||
        coalesce(p->>'transition','None')) AS member_id
      FROM receipts WHERE p->>'effect'='state_notification' AND p->>'channel'=%s
    ), attempted AS (
      SELECT coalesce(entry->>'member_id', CASE WHEN jsonb_typeof(entry)='string'
        THEN entry #>> '{}' END) AS member_id
      FROM receipts CROSS JOIN LATERAL jsonb_array_elements(coalesce(nullif(p->'members','null'),'[]')) entry
      WHERE p->>'effect' IN ('notification_digest_attempt','notification_digest') AND p->>'channel'=%s
      UNION
      SELECT q.member_id FROM queued q WHERE q.id<=(
        SELECT max(b.id) FROM receipts b WHERE b.p->>'effect'='notification_digest_backoff'
        AND b.p->>'channel'=%s)
    ),"""
ELIGIBLE = """ eligible AS (
      SELECT q.* FROM queued q WHERE NOT EXISTS (SELECT 1 FROM attempted a WHERE a.member_id=q.member_id)
      AND (coalesce(q.p->>'decision','')='' OR (
        EXISTS (SELECT 1 FROM graph_nodes d WHERE d.workspace_id=%s AND d.project_id=%s AND d.id=q.p->>'decision')
        AND NOT EXISTS (SELECT 1 FROM graph_edges e WHERE e.workspace_id=%s AND e.project_id=%s
          AND e.dst=q.p->>'decision' AND e.kind='asserted' AND e.type IN ('answers','supersedes'))))
      AND (coalesce(q.p->>'mission','')='' OR q.p->>'state' IS NULL OR q.p->>'state'='QUEUED'
        OR EXISTS (SELECT 1 FROM missions m WHERE m.workspace_id=%s AND m.project_id=%s
          AND m.id=q.p->>'mission' AND (m.state=q.p->>'state' OR (
            m.state=q.p #>> '{warning_binding,mission_state}' AND (
              (m.state='APPROVED' AND EXISTS (SELECT 1 FROM queue_entries qe WHERE qe.workspace_id=m.workspace_id
                AND qe.project_id=m.project_id AND qe.mission_id=m.id AND qe.entered_at IS NOT NULL
                AND qe.interval::text=q.p #>> '{warning_binding,queue_interval}')) OR
              (m.state<>'APPROVED' AND m.run_id IS NOT DISTINCT FROM (q.p #>> '{warning_binding,run_id}')
                AND (m.run_id IS NOT NULL OR m.updated_at=(q.p #>> '{warning_binding,updated_at}')::timestamptz)))))))
      AND (q.p->>'event_class' IS DISTINCT FROM 'live_regression' OR NOT EXISTS ({live_pass}))
    ), ranked AS (
      SELECT *, row_number() OVER (PARTITION BY coalesce(nullif(p->>'mission',''),''),
        CASE WHEN coalesce(p->>'mission','')='' THEN id ELSE '' END ORDER BY id DESC) AS rank
      FROM eligible
    ) SELECT id,p,member_id FROM ranked WHERE rank=1
      ORDER BY coalesce(nullif(p->>'enqueued_at',''),'0')::double precision,id
    """
ATTEMPTED = "NOT EXISTS (SELECT 1 FROM attempted a WHERE a.member_id=q.member_id)\n      AND "
# The version 32 path reads the decision and mission ids out first behind
# an OFFSET 0 fence, as STALE does below, so the node, edge and Mission
# lookups use their indexes. Under row security a JSON operator is not
# leakproof, so comparing an indexed id to one directly runs only after
# every row's policy check.
ELIGIBLE_FENCED = ELIGIBLE.replace(ATTEMPTED, '', 1)
for _before, _after in (
        ("FROM queued q WHERE", "FROM queued q CROSS JOIN LATERAL (SELECT q.p->>'decision' AS decision,\n"
         "        q.p->>'mission' AS mission OFFSET 0) f WHERE"),
        ("d.id=q.p->>'decision'", "d.id=f.decision"),
        ("e.dst=q.p->>'decision'", "e.dst=f.decision"),
        ("m.id=q.p->>'mission'", "m.id=f.mission")):
    assert ELIGIBLE_FENCED.count(_before) == 1, _before
    ELIGIBLE_FENCED = ELIGIBLE_FENCED.replace(_before, _after)
# Version 32 records queued members no attempt, outcome or backoff covers.
# The OFFSET 0 fence reads each recorded Receipt by key, so the candidates
# cost the unattempted members, not the channel history. The id is the
# record's own receipt_id (equal to the Receipt's id), so an ordered,
# limited read walks the record's primary key and stops at its limit.
UNATTEMPTED = """
WITH queued AS (
 SELECT u.receipt_id AS id,r.p,u.member_id FROM notification_unattempted u CROSS JOIN LATERAL (
  SELECT receipt.query_payload AS p FROM graph_nodes receipt WHERE receipt.workspace_id=u.workspace_id
  AND receipt.project_id=u.project_id AND receipt.id=u.receipt_id AND receipt.type='Receipt' OFFSET 0) r
 WHERE u.workspace_id=%s AND u.project_id=%s AND u.channel_key=md5(%s) AND u.channel=%s
),"""
# A later passing live probe clears a live regression. Decoding every newer
# Event's payload per queued member scanned the project's Event history
# (206k Events on the core, 2026-11-25); the stored documents reach only
# live.probe Events through the query_kind index. Both forms compare the
# same fields; the decoded one is kept for a project with any Event that has
# no stored document, and for the full-history fallback.
LIVE_PASS = {
    False: """
        SELECT 1 FROM graph_nodes newer WHERE newer.workspace_id=%s AND newer.project_id=%s
        AND newer.type='Event' AND newer.id>q.p #>> '{warning_binding,last_pass}'
        AND convert_from(newer.payload,'UTF8')::jsonb->>'kind'='live.probe'
        AND convert_from(newer.payload,'UTF8')::jsonb->>'mission_id'=q.p->>'mission'
        AND convert_from(newer.payload,'UTF8')::jsonb->>'criterion'=q.p #>> '{warning_binding,criterion}'
        AND convert_from(newer.payload,'UTF8')::jsonb->>'signal'='passed'
        AND convert_from(newer.provenance,'UTF8')::jsonb->>'creator'='agentos-live-proof'""",
    True: """
        SELECT 1 FROM graph_nodes newer WHERE newer.workspace_id=%s AND newer.project_id=%s
        AND newer.type='Event' AND newer.query_kind=md5('live.probe')
        AND newer.id>q.p #>> '{warning_binding,last_pass}'
        AND newer.query_payload->>'kind'='live.probe'
        AND newer.query_payload->>'mission_id'=q.p->>'mission'
        AND newer.query_payload->>'criterion'=q.p #>> '{warning_binding,criterion}'
        AND newer.query_payload->>'signal'='passed'
        AND newer.query_provenance->>'creator'='agentos-live-proof'""",
}


def live_pass(tx):
    return LIVE_PASS[available(tx.conn, tx.scope, tx.project, 'Event')]


# A member is stale only when the row its eligibility binds to exists and
# contradicts it; each clause negates one ELIGIBLE clause. An answers or
# supersedes edge is never retracted, and a cleared live regression keeps its
# later passing probe. A Mission that left the bound state or run is past that
# transition: a re-entry queues a new member that outranks this one. A
# missing Decision, Mission, queue entry or binding field proves nothing, and
# ranking suppression is not staleness, so those members stay queued.
# The decision, mission and state are read out of the stored document first,
# behind their own OFFSET 0 fence, so the edge and Mission lookups compare
# plain text. Under row security a JSON operator is not leakproof, so a
# condition containing one runs only after every row's policy check: the
# answers lookup then walked every answers and supersedes edge in the
# workspace per member (2.2M policy checks, 35.6 s for 500 apns members as
# the runtime role on the core, 2026-11-25) instead of the dst index.
# The reason is judged once per member behind an OFFSET 0 fence, in id
# order, so the limit ends the walk. Judging every member, then again for
# each returned row, then sorting read 42k buffers for 1,647 apns members
# (core, 2026-11-25).
STALE = """ stale AS (
      SELECT q.id,q.p,q.member_id,s.reason FROM queued q
      CROSS JOIN LATERAL (SELECT q.p->>'decision' AS decision, q.p->>'mission' AS mission,
        q.p->>'state' AS state OFFSET 0) f CROSS JOIN LATERAL (SELECT CASE
        WHEN coalesce(f.decision,'')<>'' AND EXISTS (SELECT 1 FROM graph_edges e
          WHERE e.workspace_id=%s AND e.project_id=%s AND e.dst=f.decision AND e.kind='asserted'
          AND e.type IN ('answers','supersedes')) THEN 'decision_resolved'
        WHEN coalesce(f.mission,'')<>'' AND f.state IS NOT NULL AND f.state<>'QUEUED'
          AND EXISTS (SELECT 1 FROM missions m WHERE m.workspace_id=%s AND m.project_id=%s
          AND m.id=f.mission AND m.state<>f.state AND (
            m.state IS DISTINCT FROM q.p #>> '{warning_binding,mission_state}' OR
            (m.state='APPROVED' AND EXISTS (SELECT 1 FROM queue_entries qe WHERE qe.workspace_id=m.workspace_id
              AND qe.project_id=m.project_id AND qe.mission_id=m.id
              AND qe.interval::text<>q.p #>> '{warning_binding,queue_interval}')) OR
            (m.state<>'APPROVED' AND (m.run_id IS DISTINCT FROM (q.p #>> '{warning_binding,run_id}')
              OR (m.run_id IS NULL AND m.updated_at<>(q.p #>> '{warning_binding,updated_at}')::timestamptz)))))
          THEN 'mission_binding_stale'
        WHEN q.p->>'event_class'='live_regression' AND EXISTS ({live_pass})
          THEN 'live_regression_cleared' END AS reason OFFSET 0) s
      WHERE {attempted}s.reason IS NOT NULL ORDER BY q.id LIMIT %s
    ) SELECT id,p,member_id,reason FROM stale ORDER BY id
    """
STALE_BATCH_LIMIT = 1000


def stale(tx, channel, limit):
    """At most ``limit`` unattempted members whose binding is proven stale, oldest first.

    The caller retires them with a withdrawal Receipt; the next batch is
    whatever this one leaves, so no member is read twice once recorded.
    """
    if type(limit) is not int or not 1 <= limit <= STALE_BATCH_LIMIT:
        raise ValueError('storage.invalid_page_size')
    require_project(tx.conn, tx.scope, tx.project)
    scope = (tx.scope.workspace, tx.project)
    if available(tx.conn, tx.scope, tx.project, 'Receipt'):
        query, params = UNATTEMPTED + STALE.replace('{attempted}', '', 1), (*scope, channel, channel)
        query = query.replace('{live_pass}', live_pass(tx), 1)
    else:
        query = RECEIPTS + HISTORY + STALE.replace('{attempted}', ATTEMPTED, 1).replace('{live_pass}', LIVE_PASS[False], 1)
        params = (*scope, channel, channel, channel)
    # prepare=False keeps every run an unnamed statement, so PostgreSQL plans
    # it for this project's values. A pooled connection prepares a statement
    # after five runs, and its generic plan is costed on other projects'
    # near-empty batches (2026-11-25: this read timed out on every driver
    # tick for the one project with a backlog). It runs once per tick.
    rows = tx.conn.execute(query, (*params, *scope, *scope, *scope, limit), prepare=False).fetchall()
    return [{"receipt_id": row["id"], "member_id": row["member_id"], "reason": row["reason"],
             **{key: row["p"].get(key) for key in ("mission", "state", "transition")}} for row in rows]


def pending(tx, channel):
    # Claims need the complete eligible relation. Cursor pages bound transfer;
    # durable delivery/attempt receipts are the continuation for bounded sends.
    # The newest channel backoff covers exactly the same queued IDs as any
    # historical backoff, without a full receipt scan for each queued member.
    # A Receipt without a query document is absent from the version 32
    # record, so then the full history is read with its original predicates.
    require_project(tx.conn, tx.scope, tx.project)
    scope = (tx.scope.workspace, tx.project)
    if available(tx.conn, tx.scope, tx.project, 'Receipt'):
        query, params = UNATTEMPTED + ELIGIBLE_FENCED, (*scope, channel, channel)
        query = query.replace('{live_pass}', live_pass(tx), 1)
    else:
        # The full-history fallback keeps its original text, byte for byte.
        query = RECEIPTS + HISTORY + ELIGIBLE.replace('{live_pass}', LIVE_PASS[False], 1)
        params = (*scope, channel, channel, channel)
    rows = list(complete_rows(tx.conn, query, (*params, *scope, *scope, *scope, *scope)))

    return [{"receipt_id": row["id"], "member_id": row["member_id"],
             **{key: row["p"].get(key) for key in ("mission", "state", "transition", "title", "body", "notification_payload")},
             "event_class": row["p"].get("event_class") or row["p"].get("state"),
             "enqueued_at": float(row["p"].get("enqueued_at") or 0.0)} for row in rows]


def scheduled(tx, channels, now):
    """Due schedules with all historical single/batch resolutions excluded.

    A resolution with a recipient resolves only that recipient's schedule.
    One without (every receipt before per-recipient delivery) resolves the
    Decision on its channel for everyone, as does any resolution of a
    schedule that has no recipient.
    """
    require_project(tx.conn, tx.scope, tx.project)
    source, params = receipt_source(tx, ['decision_push_scheduled', 'notification', 'notification_attempt',
        'decision_push_suppressed', 'approval_batch_attempt', 'approval_batch'], channels)
    # Every (channel, decision, recipient) a send, suppression or batch already
    # resolved, read once: a per-schedule NOT EXISTS over the receipts rescanned
    # them for each schedule (2026-11-03: 1,660 schedules, 1.8M row checks,
    # 3.7 s idle, statement timeouts every minute under gate load).
    # The three uncorrelated IN sets are hashed once. A single NOT EXISTS
    # with an OR across recipients could not hash, and the planner's low
    # row estimates chose a pair-by-pair loop: 4.8M comparisons, 1.7 s
    # (2026-11-26). Together the sets match a resolution by recipient,
    # by a resolution without one, or any resolution of a schedule without one.
    rows = list(complete_rows(tx.conn, source + """,
      resolved AS MATERIALIZED (
        SELECT r.p->>'channel' AS channel, r.p->>'decision' AS decision, r.p->'recipient' AS recipient
        FROM receipts r WHERE r.p->>'effect' IN ('notification','notification_attempt','decision_push_suppressed')
        AND r.p->>'channel'=ANY(%s)
        UNION
        SELECT r.p->>'channel', member->>'decision', r.p->'recipient' FROM receipts r
        CROSS JOIN LATERAL jsonb_array_elements(coalesce(nullif(r.p->'members','null'),'[]')) member
        WHERE r.p->>'effect' IN ('approval_batch_attempt','approval_batch') AND r.p->>'channel'=ANY(%s)
      )
      SELECT s.id FROM receipts s WHERE s.p->>'effect'='decision_push_scheduled'
      AND jsonb_typeof(s.p->'fire_at')='number' AND (s.p->>'fire_at')::double precision<=%s
      AND s.p->>'channel'=ANY(%s)
      AND NOT coalesce((s.p->>'channel',s.p->>'decision') IN (SELECT channel,decision FROM resolved
        WHERE recipient IS NULL AND channel IS NOT NULL AND decision IS NOT NULL),false)
      AND NOT coalesce((s.p->>'channel',s.p->>'decision',s.p->'recipient') IN (SELECT channel,decision,recipient
        FROM resolved WHERE recipient IS NOT NULL AND channel IS NOT NULL AND decision IS NOT NULL),false)
      AND NOT (s.p->'recipient' IS NULL AND coalesce((s.p->>'channel',s.p->>'decision') IN (SELECT channel,decision
        FROM resolved WHERE channel IS NOT NULL AND decision IS NOT NULL),false))
      ORDER BY (s.p->>'fire_at')::double precision,s.id
      """, (*params, channels, channels, now, channels)))

    return [tx.require(row["id"]) for row in rows]
