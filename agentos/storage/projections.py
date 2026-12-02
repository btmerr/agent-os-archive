"""Versioned, incremental read generations; replay never touches effect claims."""

import time
from uuid import UUID, uuid4

from .database import StorageError, require_project
from .journal import verified_envelope
from .mission_blockers import FIELDS as _FIELDS, KIND as BLOCKER, replay as replay_blocker


VERSION = 3


def start(conn, workspace):
    generation = uuid4()
    with conn.transaction():
        conn.execute("INSERT INTO agentos.projection_generations(workspace_id,id,version,state) "
                     "VALUES(%s,%s,%s,'building')", (workspace, generation, VERSION))
    return generation


def catch_up(conn, workspace, generation, *, batch_size=1000):
    """Bounded batch and checkpoint commit together; duplicate delivery is harmless."""
    if type(batch_size) is not int or not 1 <= batch_size <= 10000:
        raise ValueError("storage.invalid_projection_batch")
    try:
        return _batch(conn, workspace, generation, batch_size)
    except Exception:
        # Separate transaction after rollback. Store a stable code, never SQL or
        # payload text. The last successfully applied position stays unchanged.
        with conn.transaction():
            conn.execute("UPDATE agentos.projection_generations SET error='projection_batch_failed' "
                         "WHERE workspace_id=%s AND id=%s", (workspace, generation))
        raise


def _batch(conn, workspace, generation, batch_size):
    from psycopg.types.json import Jsonb

    with conn.transaction():
        current = conn.execute("SELECT position,version,state,hash FROM agentos.projection_generations "
                               "WHERE workspace_id=%s AND id=%s FOR UPDATE", (workspace, generation)).fetchone()
        if current is None or current[1] != VERSION or current[2] == "retired":
            raise StorageError("storage.projection_unavailable")
        rows = conn.execute("SELECT position,id,project_id,principal_id,stream,version,kind,body,hash,recorded_at "
                            "FROM agentos.journal "
                            "WHERE workspace_id=%s AND position>%s ORDER BY position LIMIT %s",
                            (workspace, current[0], batch_size)).fetchall()
        position, digest = current[0], current[3]
        for row in rows:
            envelope = verified_envelope(workspace, row, position + 1, digest)
            position, digest = row[0], row[8]
            project, kind = row[2], row[6]
            if current[2] != "active":
                # Live writes keep an active generation current; replaying an
                # older boundary over it would undo later facts.
                replay_brain(conn, workspace, project, generation, kind, envelope["payload"], position)
            if kind not in {"mission.created", "mission.transitioned", "mission.baseline", BLOCKER}:
                continue
            payload = envelope["payload"]
            if payload["project_id"] != str(project):
                raise StorageError("storage.workflow_history_envelope_mismatch")
            body = {name: payload[name] for name in _FIELDS}
            prior = conn.execute("SELECT body,source_position FROM agentos.mission_views "
                                 "WHERE workspace_id=%s AND generation_id=%s AND mission_id=%s",
                                 (workspace, generation, body["mission_id"])).fetchone()
            from .workflow_history import check_version
            if kind == BLOCKER:
                replay_blocker(payload, dict(prior[0], source_position=prior[1]) if prior else None)
            else:
                check_version(kind, body["version"], prior[0]["version"] if prior else None)
            conn.execute("INSERT INTO agentos.mission_views VALUES(%s,%s,%s,%s,%s,%s) "
                         "ON CONFLICT(workspace_id,generation_id,mission_id) DO UPDATE SET "
                         "body=EXCLUDED.body,source_position=EXCLUDED.source_position",
                         (workspace, generation, body["mission_id"], project, Jsonb(body), position))
        conn.execute("UPDATE agentos.projection_generations SET position=%s,hash=%s,error=NULL "
                     "WHERE workspace_id=%s AND id=%s", (position, digest, workspace, generation))
        return {"applied": len(rows), "position": position}


def activate(conn, workspace, generation, *, dry_run=False, expected_head=None):
    """Short writer barrier: only a caught-up generation can replace readers."""
    with conn.transaction(force_rollback=dry_run):
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        different = conn.execute("""
            WITH expected AS (
              SELECT id AS mission_id,project_id,source_position,
                jsonb_build_object('mission_id',id,'project_id',project_id::text,'goal',goal,
                  'state',state,'version',version,'run_id',run_id,'blocked_reason',blocked_reason) AS body
              FROM agentos.missions WHERE workspace_id=%s
            ), actual AS (
              SELECT mission_id,project_id,source_position,body FROM agentos.mission_views
              WHERE workspace_id=%s AND generation_id=%s
            )
            SELECT 1 FROM ((SELECT * FROM expected EXCEPT SELECT * FROM actual)
              UNION ALL (SELECT * FROM actual EXCEPT SELECT * FROM expected)) AS difference LIMIT 1
            """, (workspace, workspace, generation)).fetchone()
        for (project,) in conn.execute('SELECT id FROM agentos.projects WHERE workspace_id=%s', (workspace,)).fetchall():
            for table in ('idea_heads', 'goal_targets'):
                if not compare_brain(conn, workspace, project, generation, table=table):
                    raise StorageError('storage.projection_comparison_failed')
        if different:
            raise StorageError("storage.projection_comparison_failed")
        # Compare before holding up writers. Under repeatable-read, a head that
        # advanced since comparison raises a serialization failure here; retry
        # catch-up/activation instead of publishing a stale comparison.
        head = conn.execute("SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s FOR SHARE",
                            (workspace,)).fetchone()
        if expected_head is not None and head != expected_head:
            raise StorageError('projection_rebuild.graph_changed_since_drill')
        candidate = conn.execute("SELECT position,version,state,hash,error FROM agentos.projection_generations "
                                 "WHERE workspace_id=%s AND id=%s FOR UPDATE", (workspace, generation)).fetchone()
        if head is None or candidate is None or candidate != (head[0], VERSION, "building", head[1], None):
            raise StorageError("storage.projection_not_caught_up")
        conn.execute("UPDATE agentos.projection_generations SET state='retired' "
                     "WHERE workspace_id=%s AND state='active'", (workspace,))
        conn.execute("UPDATE agentos.projection_generations SET state='active' WHERE workspace_id=%s AND id=%s",
                     (workspace, generation))


def portfolio(database, scope, *, project=None, after="", limit=100, min_position=0):
    """Authorized SQL summaries and bounded details with explicit freshness."""
    if type(limit) is not int or not 1 <= limit <= 500 or type(min_position) is not int or min_position < 0:
        raise ValueError("storage.invalid_page_size")
    with database.transaction(scope, snapshot=True) as conn:
        if project is not None:
            require_project(conn, scope, project)
        generation = conn.execute("SELECT id,position,version,error FROM projection_generations "
                                  "WHERE workspace_id=%s AND state='active'", (scope.workspace,)).fetchone()
        if generation is None or generation["version"] != VERSION:
            return {"available": False, "stale": True, "error": "projection_unavailable"}
        head = conn.execute("SELECT position FROM journal_heads WHERE workspace_id=%s",
                            (scope.workspace,)).fetchone()["position"]
        where = "workspace_id=%s AND generation_id=%s"
        values = (scope.workspace, generation["id"])
        if project is not None:
            where += " AND project_id=%s"
            values += (project,)
        counts = conn.execute("SELECT project_id,body->>'state' AS state,count(*) AS missions FROM mission_views "
                              f"WHERE {where} GROUP BY project_id,body->>'state' ORDER BY project_id,state",
                              values).fetchall()
        rows = conn.execute(f"SELECT mission_id,body,source_position FROM mission_views WHERE {where} "
                            "AND mission_id>%s ORDER BY mission_id LIMIT %s", values + (after, limit + 1)).fetchall()
        observed = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        return {"available": True, "stale": generation["position"] < max(head, min_position) or generation["error"] is not None,
                "satisfies_min_position": generation["position"] >= min_position,
                "error": generation["error"],
                "observed_at": observed.isoformat(), "generation": str(generation["id"]),
                "applied_position": generation["position"], "source_position": head,
                "counts": [{**row, "project_id": str(row["project_id"])} for row in counts],
                "items": rows[:limit], "next_after": rows[limit - 1]["mission_id"] if len(rows) > limit else None}


# The live rows and offline generations use the same history reducer.
LIVE = '00000000-0000-0000-0000-000000000000'
IDEA_FIELDS = 'family_root,head_id,status,owner_root_creator,repository_root,source_position,body'
TARGET_FIELDS = 'goal_id,target_id,source_position,body'


def rebuild_brain(conn, workspace, generation, *, boundary=None):
    """Rebuild both tables at one journal boundary; caller owns the transaction."""
    for (project,) in conn.execute('SELECT id FROM agentos.projects WHERE workspace_id=%s', (workspace,)).fetchall():
        rebuild_idea_heads(conn, workspace, project, generation, boundary=boundary)
        rebuild_goal_targets(conn, workspace, project, generation, boundary=boundary)


def rebuild_idea_heads(conn, workspace, project, generation=LIVE, *, boundary=None, seed=None):
    """Replay one connected family, or the entire project, including every fork."""
    if seed is None:
        conn.execute('DELETE FROM agentos.idea_heads WHERE workspace_id=%s AND project_id=%s AND generation_id=%s',
                     (workspace, project, generation))
    else:
        # Evaluate only the connected seed once. Delete every prior component
        # that intersects it, including both sides of a newly joined family.
        # The graph is append-only, so each prior component lies inside the new
        # one and its root is a new member: a primary-key lookup finds it.
        conn.execute('WITH expected AS (SELECT * FROM agentos.brain_expected_ideas(%s,%s,%s,%s)), '
            'removed AS (DELETE FROM agentos.idea_heads WHERE workspace_id=%s AND project_id=%s '
            "AND generation_id=%s AND family_root=ANY(ARRAY(SELECT n->>'id' FROM expected e, "
            "jsonb_array_elements(e.body->'members') n)) RETURNING family_root) "
            'INSERT INTO agentos.idea_heads(workspace_id,project_id,generation_id,' + IDEA_FIELDS + ') '
            'SELECT %s,%s,%s,e.* FROM expected e CROSS JOIN (SELECT count(*) FROM removed) barrier',
            (workspace, project, boundary, seed, workspace, project, generation, workspace, project, generation))
        return
    conn.execute('INSERT INTO agentos.idea_heads(workspace_id,project_id,generation_id,' + IDEA_FIELDS + ') '
                 'SELECT %s,%s,%s,* FROM agentos.brain_expected_ideas(%s,%s,%s,%s) '
                 'ON CONFLICT(workspace_id,generation_id,project_id,family_root) DO UPDATE SET '
                 'head_id=EXCLUDED.head_id,status=EXCLUDED.status,owner_root_creator=EXCLUDED.owner_root_creator,'
                 'repository_root=EXCLUDED.repository_root,source_position=EXCLUDED.source_position,body=EXCLUDED.body',
                 (workspace, project, generation, workspace, project, boundary, seed))


def rebuild_goal_targets(conn, workspace, project, generation=LIVE, *, boundary=None, goal=None, target=None):
    """Keep all authority-bearing assertions for a pair; later actors cannot hide earlier ones."""
    conn.execute('DELETE FROM agentos.goal_targets WHERE workspace_id=%s AND project_id=%s AND generation_id=%s '
                 'AND (%s::text IS NULL OR goal_id=%s) AND (%s::text IS NULL OR target_id=%s)',
                 (workspace, project, generation, goal, goal, target, target))
    conn.execute('INSERT INTO agentos.goal_targets(workspace_id,project_id,generation_id,' + TARGET_FIELDS + ') '
                 'SELECT %s,%s,%s,* FROM agentos.brain_expected_targets(%s,%s,%s,%s,%s)',
                 (workspace, project, generation, workspace, project, boundary, goal, target))


def maintain_brain(conn, workspace, project, *, node=None, edge=None, generation=LIVE, boundary=None):
    """Called under the graph writer lock, before the append transaction commits."""
    if node is not None:
        if node.type == 'Idea':
            rebuild_idea_heads(conn, workspace, project, generation, boundary=boundary, seed=node.id)
        elif node.type == 'Event' and node.payload.get('kind') == 'operator_brain.goal_target_added':
            goal, target = node.payload.get('goal_id'), node.payload.get('target_id')
            if isinstance(goal, str) and isinstance(target, str):
                rebuild_goal_targets(conn, workspace, project, generation, boundary=boundary, goal=goal, target=target)
            elif goal is not None and target is not None:
                rebuild_goal_targets(conn, workspace, project, generation, boundary=boundary)
    if edge is not None and edge.type == 'supersedes' and edge.kind == 'asserted':
        for row in conn.execute("SELECT id FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s "
                                      "AND type='Idea' AND id IN (%s,%s) LIMIT 1",
                                      (workspace, project, edge.src, edge.dst)).fetchall():
            rebuild_idea_heads(conn, workspace, project, generation, boundary=boundary,
                               seed=row['id'] if isinstance(row, dict) else row[0])

    relevant = (node is not None and (node.type == 'Idea' or
                node.type == 'Event' and node.payload.get('kind') == 'operator_brain.goal_target_added')
                or edge is not None and edge.type == 'supersedes' and edge.kind == 'asserted')
    if generation == LIVE and relevant:
        for row in conn.execute("SELECT id FROM agentos.projection_generations WHERE workspace_id=%s "
                                "AND state='active' AND version=%s", (workspace, VERSION)).fetchall():
            active = row['id'] if isinstance(row, dict) else row[0]
            maintain_brain(conn, workspace, project, node=node, edge=edge, generation=active)


def compare_brain(conn, workspace, project, generation=LIVE, *, table, goal=None, seed=None, target=None):
    """Full bidirectional comparison. It detects missing, extra and changed rows."""
    if table == 'idea_heads':
        fields, source, params = IDEA_FIELDS, 'brain_expected_ideas(%s,%s,NULL,%s)', (workspace, project, seed)
        condition, extra = (" AND (%s::text IS NULL OR body->'members' @> jsonb_build_array(jsonb_build_object('id',%s::text)))", (seed, seed))
    elif table == 'goal_targets':
        fields, source, params = TARGET_FIELDS, 'brain_expected_targets(%s,%s,NULL,%s,%s)', (workspace, project, goal, target)
        condition, extra = ' AND (%s::text IS NULL OR goal_id=%s) AND (%s::text IS NULL OR target_id=%s)', (goal, goal, target, target)
    else:
        raise ValueError('storage.invalid_brain_projection')
    different = conn.execute('WITH expected AS (SELECT * FROM agentos.' + source + '), actual AS (SELECT ' + fields +
        ' FROM agentos.' + table + ' WHERE workspace_id=%s AND project_id=%s AND generation_id=%s' + condition + ') '
        'SELECT EXISTS(SELECT 1 FROM ((SELECT * FROM expected EXCEPT SELECT * FROM actual) UNION ALL '
        '(SELECT * FROM actual EXCEPT SELECT * FROM expected)) difference)',
        (*params, workspace, project, generation, *extra)).fetchone()
    return not (different['exists'] if isinstance(different, dict) else different[0])


def _document_node(document):
    from agentos.graph import Node, _freeze
    return Node(document['id'], document['type'], document['schema_version'],
                _freeze(document['payload']), _freeze(document['provenance']),
                document['digest'], document['created_at'])


class IdeaFamilies:
    """Verified Idea-only graph facts; existing owner predicates run unchanged."""

    def __init__(self, rows):
        self.nodes, self.links, self.heads = {}, set(), set()
        self.incoming, self.outgoing = {}, {}
        for row in rows:
            self.nodes.update((n['id'], _document_node(n)) for n in row['body']['members'])
            self.links.update(tuple(link) for link in row['body']['links'])
            self.heads.update(row['body']['heads'])
        for src, dst in sorted(self.links):
            self.outgoing.setdefault(src, []).append(dst)
            self.incoming.setdefault(dst, []).append(src)

    def get(self, node_id):
        return self.nodes.get(node_id)

    def neighbors(self, node_id, *, edge_type, direction):
        if edge_type != 'supersedes' or direction not in ('in', 'out'):
            raise ValueError('storage.invalid_traversal')
        links = self.outgoing if direction == 'out' else self.incoming
        return [(None, self.nodes[target]) for target in links.get(node_id, ())]


def _brain_unavailable(error, project):
    """Project drift affects only named projects; other errors affect all."""
    if error is None:
        return False
    kind, *projects = error.split(':')
    if kind == 'brain_projection_mismatch' and projects:
        try:
            affected = {str(UUID(identity)) for identity in projects}
        except ValueError:
            return True
        return str(project) in affected
    return True


# The runtime role cannot write projection_generations, so the comparison
# with history lives in process memory, keyed by database instance (database
# oid and server start time), workspace, project and generation. A key is
# 'checking' while a check runs, then 'equal', 'mismatch' or 'failed'. Reads
# use a table only after it compared equal in this process; anything else
# reads history. The first projection read in a process runs the check.
# A check that failed (a timeout under restart load, not a mismatch) runs
# again after VERIFY_RETRY_SECONDS: until 2026-11-14 one failure at startup
# kept a process on history reads for its whole life, and the Brain grew
# past 5 GB in two minutes on them.
_VERIFIED = {}
_FAILED_AT = {}
VERIFY_RETRY_SECONDS = 60
_DOCUMENT = ('id', 'type', 'schema_version', 'payload', 'provenance', 'digest', 'created_at')


def _raise_statement_timeout(conn):
    """Set the job statement budget for this transaction; return the prior setting."""
    from agentos import policy
    row = conn.execute("SELECT current_setting('statement_timeout') AS value").fetchone()
    prior = row['value'] if isinstance(row, dict) else row[0]
    budget = policy.get_int("database.budget.job_statement_ms")
    conn.execute("SELECT set_config('statement_timeout', %s, true)", (f"{budget}ms",))
    return prior


def verify_project(conn, key, workspace, project, generation=LIVE):
    """Compare one project's rows with history; a failure is recorded, never trusted."""
    import logging
    from psycopg import Error
    _VERIFIED[key], state = 'checking', 'failed'
    try:
        with conn.transaction():
            # The full comparison gets the job budget, not the 5 s interactive
            # one: under restart load it timed out after every restart and the
            # Brain fell back to history reads until the OOM killer (2026-11-14).
            prior = _raise_statement_timeout(conn)
            equal = all(compare_brain(conn, workspace, project, generation, table=table)
                        for table in ('idea_heads', 'goal_targets'))
            conn.execute("SELECT set_config('statement_timeout', %s, true)", (prior,))
        state = 'equal' if equal else 'mismatch'
    except Error:
        pass
    finally:
        # Any other exception propagates; the key still records the failure.
        _VERIFIED[key] = state
        if state == 'failed':
            _FAILED_AT[key] = time.monotonic()
    if state != 'equal':
        logging.getLogger(__name__).warning('storage.brain_projection_mismatch project=%s reason=verify_%s',
                                           project, state)
    return state


def _verified(key):
    """The recorded check state, or None when a failed check is due again."""
    state = _VERIFIED.get(key)
    if state == 'failed' and time.monotonic() - _FAILED_AT.get(key, 0.0) >= VERIFY_RETRY_SECONDS:
        return None
    return state


def _generation(conn, workspace):
    row = conn.execute("SELECT (SELECT oid FROM pg_database WHERE datname=current_database())::text "
        "|| ':' || pg_postmaster_start_time()::text AS instance,g.id,g.error FROM (SELECT 1) one "
        "LEFT JOIN LATERAL (SELECT id,error FROM agentos.projection_generations WHERE workspace_id=%s "
        "AND (state='active' OR id=%s) AND version=%s ORDER BY (state='active') DESC LIMIT 1) g ON true",
        (workspace, LIVE, VERSION)).fetchone()
    return row['instance'], (row['id'] if row['id'] is not None else LIVE), row['error']


def _sources(conn, graph, ids):
    """The real graph documents for candidate ids, in the projection's document shape."""
    if not ids:
        return {}
    rows = conn.execute("SELECT id,type,schema_version,query_payload AS payload,query_provenance AS provenance,"
        "digest,created_at FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s AND id=ANY(%s)",
        (graph.scope.workspace, graph.project, ids)).fetchall()
    return {row['id']: {name: row[name] for name in _DOCUMENT} for row in rows}


def _idea_facts(conn, graph, rows, member=None, subset=False):
    """Rows name candidate ids only. Members, links and heads come from the graph.

    With ``member``, rows hold that Idea's family alone; with ``subset``, rows
    hold the live families only and the caller has compared counts. Either
    way the edge check below still rejects a family that lost a member."""
    workspace, project = graph.scope.workspace, graph.project
    members = [n for row in rows for n in row['body']['members']]
    ids = [n['id'] for n in members]
    missing = False if subset else member not in ids if member is not None else conn.execute(
        "SELECT 1 FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Idea' "
        "AND (query_payload IS NULL OR query_provenance IS NULL OR NOT(id=ANY(%s))) LIMIT 1",
        (workspace, project, ids)).fetchone()
    if missing:
        return 'missing_idea', None
    sources = _sources(conn, graph, ids)
    if len(set(ids)) != len(ids) or any(sources.get(n['id']) != n or n['type'] != 'Idea' for n in members):
        return 'changed_member', None
    edges = conn.execute("SELECT e.src,e.dst,s.type AS src_type,d.type AS dst_type FROM agentos.graph_edges e "
        "JOIN agentos.graph_nodes s ON s.workspace_id=e.workspace_id AND s.project_id=e.project_id AND s.id=e.src "
        "JOIN agentos.graph_nodes d ON d.workspace_id=e.workspace_id AND d.project_id=e.project_id AND d.id=e.dst "
        "WHERE e.workspace_id=%s AND e.project_id=%s AND e.type='supersedes' AND e.kind='asserted' "
        "AND (e.src=ANY(%s) OR e.dst=ANY(%s))", (workspace, project, ids, ids)).fetchall()
    known = set(ids)
    links = {(e['src'], e['dst']) for e in edges if e['src'] in known and e['dst'] in known}
    heads = known - {e['dst'] for e in edges}
    outside = any(e['src'] not in known and e['src_type'] == 'Idea' or e['dst'] not in known and e['dst_type'] == 'Idea'
                  for e in edges)
    if (outside or links != {tuple(link) for row in rows for link in row['body']['links']}
            or heads != {head for row in rows for head in row['body']['heads']}):
        return 'changed_family', None
    return None, [{'body': {'members': [sources[i] for i in ids], 'links': sorted(links), 'heads': sorted(heads)}}]


def _target_facts(conn, graph, goal, rows):
    """Rows name candidate Event ids only. Every trusted assertion must be present and unchanged."""
    workspace, project = graph.scope.workspace, graph.project
    events = [event for row in rows for event in row['body']]
    ids = [event['id'] for event in events]
    probe = conn.execute("SELECT EXISTS(SELECT 1 FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s "
        "AND type='Event' AND (query_payload IS NULL OR query_provenance IS NULL)) AS unavailable,"
        "(SELECT count(*) FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Event' "
        "AND query_kind=md5('operator_brain.goal_target_added') "
        "AND query_payload->>'kind'='operator_brain.goal_target_added' AND query_payload->>'goal_id'=%s "
        "AND query_payload->>'target_id' IS NOT NULL) AS events",
        (workspace, project, workspace, project, goal)).fetchone()
    if probe['unavailable']:
        return 'unavailable_document', None
    if probe['events'] != len(ids) or len(set(ids)) != len(ids):
        return 'missing_target', None
    sources = _sources(conn, graph, ids)
    if any(sources.get(event['id']) != event or event['type'] != 'Event'
           or event['payload'].get('kind') != 'operator_brain.goal_target_added'
           or event['payload'].get('goal_id') != goal or event['payload'].get('target_id') is None
           for event in events):
        return 'changed_target', None
    return None, [{'body': [sources[i] for i in ids]}]


#: A family is live while one of its heads is neither retired nor cancelled.
# A family is live when one of its heads is neither retired nor cancelled. A
# single-head family's head status is the row's own status column, so only a
# forked family decodes its members: decoding every family's members took
# 11.2 s on the core (1,879 families, 9,630 member documents) against the 5 s
# budget, and 44 ms this way with the same 736 families (2026-11-26).
_LIVE_FAMILY = (" AND (CASE WHEN jsonb_array_length(body->'heads')=1 "
                "THEN coalesce(status,'') NOT IN ('retired','cancelled') "
                "ELSE EXISTS (SELECT 1 FROM jsonb_array_elements(body->'members') m "
                "WHERE body->'heads' ? (m->>'id') "
                "AND coalesce(m->'payload'->>'status','') NOT IN ('retired','cancelled')) END)")


def _projected_every_idea(conn, graph, generation):
    """Every Idea is a member of some projected family (counts match)."""
    ideas = conn.execute("SELECT count(*) AS n FROM agentos.graph_nodes WHERE workspace_id=%s "
                         "AND project_id=%s AND type='Idea'", (graph.scope.workspace, graph.project)).fetchone()
    members = conn.execute("SELECT coalesce(sum(jsonb_array_length(body->'members')),0) AS n "
                           "FROM agentos.idea_heads WHERE workspace_id=%s AND project_id=%s AND generation_id=%s",
                           (graph.scope.workspace, graph.project, generation)).fetchone()
    return ideas['n'] == members['n']


def _brain_rows(graph, table, goal, member=None, live=False):
    from .query_documents import read_scope
    from psycopg import Error
    import logging
    reason = None
    # Authorization errors from read_scope must still reject the caller.
    with read_scope(graph) as conn:
        try:
            # A failed table query rolls back its savepoint before history reads.
            with conn.transaction():
                instance, generation, error = _generation(conn, graph.scope.workspace)
                key = (instance, str(graph.scope.workspace), str(graph.project), str(generation))
                if _brain_unavailable(error, graph.project):
                    reason = 'unavailable'
                elif (_verified(key) or verify_project(conn, key, graph.scope.workspace, graph.project,
                                                           generation)) != 'equal':
                    reason = 'unverified'
                else:
                    condition, extra = ((' AND goal_id=%s', (goal,)) if table == 'goal_targets' else
                        (" AND body->'members' @> jsonb_build_array(jsonb_build_object('id',%s::text))", (member,))
                        if member is not None else (_LIVE_FAMILY, ()) if live else ('', ()))
                    rows = conn.execute('SELECT body FROM agentos.' + table +
                        ' WHERE workspace_id=%s AND project_id=%s AND generation_id=%s' + condition,
                        (graph.scope.workspace, graph.project, generation, *extra)).fetchall()
                    if live and not _projected_every_idea(conn, graph, generation):
                        reason, facts = 'missing_idea', None
                    else:
                        reason, facts = (_idea_facts(conn, graph, rows, member, subset=live) if table == 'idea_heads'
                                         else _target_facts(conn, graph, goal, rows))
                    if reason is None:
                        return facts
                    # A row that disagrees with its source is not trusted again in this process.
                    _VERIFIED[key] = 'mismatch'
        except Error:
            reason = 'table_read_failed'
    logging.getLogger(__name__).warning('storage.brain_projection_mismatch table=%s project=%s goal=%s reason=%s',
                                       table, graph.project, goal, reason)
    return None


def check_brain_startup(conn, *, limit=8):
    """Bounded drift sample; full comparisons remain at migration and activation."""
    import logging
    projects = conn.execute('SELECT workspace_id,id FROM agentos.projects ORDER BY workspace_id,id LIMIT %s',
                            (limit,)).fetchall()
    for workspace, project in projects:
        active = conn.execute("SELECT id FROM agentos.projection_generations WHERE workspace_id=%s "
                              "AND state='active' AND version=%s", (workspace, VERSION)).fetchone()
        generation = active[0] if active else LIVE
        seeds = conn.execute("SELECT id FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s "
                             "AND type='Idea' ORDER BY id LIMIT %s", (workspace, project, limit)).fetchall()
        pairs = conn.execute("SELECT query_payload->>'goal_id',query_payload->>'target_id' FROM agentos.graph_nodes "
            "WHERE workspace_id=%s AND project_id=%s AND type='Event' "
            "AND query_kind=md5('operator_brain.goal_target_added') "
            "AND query_payload->>'kind'='operator_brain.goal_target_added' "
            "AND query_payload->>'goal_id' IS NOT NULL AND query_payload->>'target_id' IS NOT NULL ORDER BY id DESC LIMIT %s",
            (workspace, project, limit)).fetchall()
        equal = True
        for table, samples in (('idea_heads', [{'seed': row[0]} for row in seeds]),
                               ('goal_targets', [{'goal': row[0], 'target': row[1]} for row in pairs])):
            if not all(compare_brain(conn, workspace, project, generation, table=table, **sample) for sample in samples):
                equal = False
                logging.getLogger(__name__).warning('storage.brain_projection_mismatch table=%s project=%s reason=startup',
                                                   table, project)
        if not equal:
            conn.execute("INSERT INTO agentos.projection_generations(workspace_id,id,version,state,error) "
                "VALUES(%s,%s,%s,'retired',%s) ON CONFLICT(workspace_id,id) DO UPDATE SET error=CASE "
                "WHEN projection_generations.error IS NULL THEN EXCLUDED.error "
                "WHEN projection_generations.error LIKE 'brain_projection_mismatch:%%' "
                "AND strpos(projection_generations.error || ':',%s)=0 "
                "THEN projection_generations.error || %s ELSE projection_generations.error END",
                (workspace, generation, VERSION, 'brain_projection_mismatch:' + str(project),
                 ':' + str(project) + ':', ':' + str(project)))


def idea_families(graph):
    from .read_batch import batch, found, lookup
    with batch(graph) as facts:
        model = lookup(graph, 'brain_models', 'idea_heads')
        if found(model):
            return model
        rows = _brain_rows(graph, 'idea_heads', None)
        model = IdeaFamilies(rows) if rows is not None else None
        facts.put('brain_models', 'idea_heads', model)
        return model


def idea_live_families(graph):
    """Families whose head is neither retired nor cancelled, verified family by family.

    The Brain's cohort needs only live families. The whole model walked every
    family on every status call and Operator sense phase: 3,514 Idea nodes on
    2026-10-26, nearly all retired history (idea 01M5X3DFG9). None falls back.
    """
    from .read_batch import batch, found, lookup
    with batch(graph) as facts:
        model = lookup(graph, 'brain_models', 'idea_live_heads')
        if found(model):
            return model
        rows = _brain_rows(graph, 'idea_heads', None, live=True)
        model = IdeaFamilies(rows) if rows is not None else None
        facts.put('brain_models', 'idea_live_heads', model)
        return model


def goal_target_events(graph, goal_id):
    from .read_batch import remember
    rows = remember(graph, ('brain_projection', 'goal_targets', goal_id),
                    lambda: _brain_rows(graph, 'goal_targets', goal_id))
    if rows is None:
        return graph.iter_events_matching(kind='operator_brain.goal_target_added')
    return sorted((_document_node(event) for row in rows for event in row['body']), key=lambda n: n.id, reverse=True)


def _idea_family(graph, idea_id):
    """One Idea's verified family, for a read outside a batch; the whole model would cost more."""
    from .read_batch import _current
    current = _current.get()
    if current is not None and current.graph is graph:
        return idea_families(graph)
    rows = _brain_rows(graph, 'idea_heads', None, member=idea_id)
    return IdeaFamilies(rows) if rows is not None else None


def idea_read_graph(graph, node=None):
    if node is not None and node.type != 'Idea':
        return graph
    families = idea_families(graph) if node is None else _idea_family(graph, node.id)
    return families if families is not None and (node is None or families.get(node.id) is not None) else graph


def idea_family_ids(graph, idea, in_repository):
    """The original repository-filtered traversal over verified model facts."""
    if idea is None or idea.type != 'Idea' or not in_repository(idea):
        return set()
    graph = idea_read_graph(graph, idea)
    found, frontier = set(), [idea]
    while frontier:
        current = frontier.pop()
        if current.id in found:
            continue
        found.add(current.id)
        for direction in ('in', 'out'):
            frontier.extend(linked for _, linked in graph.neighbors(
                current.id, edge_type='supersedes', direction=direction)
                if linked.type == 'Idea' and in_repository(linked))
    return found


def replay_brain(conn, workspace, project, generation, kind, payload, position):
    """Apply graph journal facts to the building generation at the fact's boundary."""
    if kind == 'graph.imported':
        rebuild_brain(conn, workspace, generation, boundary=position)
    elif kind in ('graph.node_created', 'graph.edge_created'):
        if kind == 'graph.node_created' and payload.get('type') not in (None, 'Idea', 'Event'):
            return
        if kind == 'graph.node_created' and payload.get('type') == 'Event' and payload.get('event_kind') != 'operator_brain.goal_target_added':
            return
        if kind == 'graph.edge_created' and payload.get('type') not in (None, 'supersedes'):
            return
        from psycopg.rows import dict_row
        from agentos.graph import _node, _edge
        table, identity = ('graph_nodes', payload['node_id']) if kind == 'graph.node_created' else ('graph_edges', payload['edge_id'])
        with conn.cursor(row_factory=dict_row) as cursor:
            row = cursor.execute('SELECT * FROM agentos.' + table + ' WHERE workspace_id=%s AND project_id=%s AND id=%s',
                                 (workspace, project, identity)).fetchone()
        if row is None:
            raise StorageError('storage.brain_projection_source_missing')
        options = {'node': _node(row)} if kind == 'graph.node_created' else {'edge': _edge(row)}
        maintain_brain(conn, workspace, project, generation=generation, boundary=position, **options)
