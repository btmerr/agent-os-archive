"""Re-establish one derived-cache intent without rewriting its unknown attempt.

The original effect row and effect journal remain unchanged. A new ordinary
graph Receipt records the current cache settlement. Only this known cache
kind can satisfy ordering through such a receipt; old readers stay blocked.
"""

from collections import OrderedDict
import threading
from uuid import UUID

from agentos.ids import content_digest, utc_now
from .database import StorageError, require_project, writer_snapshot
from .effect_history import verify_current
from .graph import GraphStore
from .job_history import plain
from .query_documents import literal_clause
from .query_pages import complete_rows

EFFECT = 'cooccurrence_rebuild'
KIND = 'cooccurrence.effect_reconciliation'
SCHEMA = 'agentos.cooccurrence-effect-reconciliation.v1'
DOCUMENT = "coalesce(query_payload,convert_from(payload,'UTF8')::jsonb)"
# Project journal positions at which automatic() found no unsettled cache
# intent. Every effect, receipt and transition it reads is written with a
# project journal entry; it ran on every worker tick in every project
# (206,488 reads in 43 h, 2026-10-08) and found work 23 times.
_SETTLED, _SETTLED_LOCK, _SETTLED_LIMIT = OrderedDict(), threading.Lock(), 64


def _fingerprint(row):
    return content_digest(plain(row))


def _binding(row, source):
    return {'schema': SCHEMA, 'kind': KIND, 'effect': 'workflow_effect_reconciliation',
        'intent': EFFECT, 'effect_id': str(row['id']), 'effect_version': row['version'],
        'effect_fingerprint': _fingerprint(row), 'mission': row['mission_id'],
        'transition_event': source['event_id'], 'workflow_version': source['version'],
        'source_position': row['source_position'], 'ordinal': row['ordinal'],
        'prior_receipt_id': row['receipt_id'], 'original_attempt_outcome': 'unknown',
        'current_status': 'reconciled', 'authority': 'native_project_housekeeping',
        'delivery_scope': 'non_authoritative_derived_cache'}


def _key(row):
    return str(row['id']), str(row['version'])


def _receipts(tx, rows):
    """Reconciliation receipt ids for each ambiguous cache intent, in one indexed read.

    The indexed kind narrows to reconciliation receipts before any payload is
    read; one lookup per intent decoded every project Receipt (36,389 reads
    at 53.7 ms, 2026-10-08). The exact document predicates stay.
    """
    keys = list(dict.fromkeys(_key(row) for row in rows if row['effect'] == EFFECT and row['state'] == 'ambiguous'))
    found = {key: [] for key in keys}
    if keys:
        for match in tx.conn.execute(f"SELECT id,{DOCUMENT}->>'effect_id' AS effect_id,"
                f"{DOCUMENT}->>'effect_version' AS effect_version FROM graph_nodes "
                "WHERE workspace_id=%s AND project_id=%s AND type='Receipt' "
                + literal_clause(tx.conn, tx.scope, tx.project, 'Receipt', 'kind', KIND)
                + f"AND {DOCUMENT}->>'kind'=%s AND ({DOCUMENT}->>'effect_id',{DOCUMENT}->>'effect_version') "
                "IN (SELECT * FROM unnest(%s::text[],%s::text[])) ORDER BY id",
                (tx.scope.workspace, tx.project, KIND, [key[0] for key in keys], [key[1] for key in keys])):
            found[(match['effect_id'], match['effect_version'])].append(match)
    return found


def resolved(tx, row, found=None):
    """The shared read predicate for ordering, diagnostics and inspection."""
    if row['effect'] != EFFECT or row['state'] != 'ambiguous':
        return None
    matches = (_receipts(tx, [row]) if found is None else found).get(_key(row), [])
    if not matches:
        return None
    if len(matches) != 1:
        raise StorageError('storage.cooccurrence_reconciliation_ambiguous')
    source = verify_current(tx.conn, tx.scope, tx.project, row)
    node = tx.require(matches[0]['id'])
    body = node.payload
    expected = _binding(row, source)
    if (content_digest({key: body.get(key) for key in expected}) != content_digest(expected)
            or not isinstance(body.get('result'), dict)
            or set(body['result']) != {'edges_added', 'candidates_scored'}
            or any(type(value) is not int or value < 0 for value in body['result'].values())):
        raise StorageError('storage.cooccurrence_reconciliation_invalid')
    publication = tx.conn.execute("SELECT principal_id,position FROM journal WHERE workspace_id=%s AND project_id=%s "
        "AND stream=%s AND kind='graph.node_created'", (tx.scope.workspace, tx.project, 'node:' + node.id)).fetchone()
    latest = tx.conn.execute('SELECT max(position) AS position FROM journal WHERE workspace_id=%s AND project_id=%s '
        'AND stream IN (%s,%s)', (tx.scope.workspace, tx.project, 'effect:' + str(row['id']),
        'effect-lease:' + str(row['id']))).fetchone()['position']
    if (publication is None or node.provenance.get('creator') != str(publication['principal_id'])
            or publication['position'] <= latest):
        raise StorageError('storage.cooccurrence_reconciliation_invalid')
    links = {item['dst'] for item in tx.conn.execute("SELECT dst FROM graph_edges WHERE workspace_id=%s "
        "AND project_id=%s AND src=%s AND type='receipt_of' AND kind='asserted'",
        (tx.scope.workspace, tx.project, node.id)).fetchall()}
    if links != {source['event_id'], row['mission_id']}:
        raise StorageError('storage.cooccurrence_reconciliation_invalid')
    return node


def ordering_resolutions(conn, scope, project):
    """Only inspect cache predecessors that can unblock a pending intent."""
    rows = conn.execute("SELECT prior.* FROM effects prior WHERE prior.workspace_id=%s AND prior.project_id=%s "
        "AND prior.effect=%s AND prior.state='ambiguous' AND EXISTS (SELECT 1 FROM effects later "
        "WHERE later.workspace_id=prior.workspace_id AND later.project_id=prior.project_id "
        "AND later.source_position=prior.source_position AND later.ordinal>prior.ordinal AND later.state='pending')",
        (scope.workspace, project, EFFECT)).fetchall()
    tx = GraphStore(conn, scope, project, project_only=True)
    found = _receipts(tx, rows)
    return [row['id'] for row in rows if resolved(tx, row, found) is not None]


def _source(tx, row):
    source = verify_current(tx.conn, tx.scope, tx.project, row)
    event, mission = tx.require(source['event_id']), tx.require(row['mission_id'])
    ordinal = row['ordinal']
    if (event.type != 'Event' or mission.type != 'Mission'
            or event.payload.get('kind') != 'workflow.transition'
            or event.payload.get('mission') != mission.id or event.payload.get('version') != source['version']
            or event.payload.get('effects') != source['effects'] or source['effects'][ordinal] != EFFECT):
        raise StorageError('storage.cooccurrence_reconciliation_intent_invalid')
    return source


def reconcile(graph, effect_id, *, expected_version):
    """Recompute current derived state; never infer the original outcome."""
    from .cooccurrence import prepare_settlement, publish_settlement
    if type(expected_version) is not int or expected_version < 0:
        raise StorageError('storage.cooccurrence_reconciliation_version_invalid')
    identity = UUID(str(effect_id))
    with writer_snapshot(graph.database, graph.scope, graph.project) as conn:
        observed = conn.execute('SELECT * FROM effects WHERE workspace_id=%s AND project_id=%s AND id=%s',
            (graph.scope.workspace, graph.project, identity)).fetchone()
        if (observed is None or observed['effect'] != EFFECT or observed['state'] != 'ambiguous'
                or observed['version'] != expected_version):
            raise StorageError('storage.cooccurrence_reconciliation_ineligible')
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        prior = resolved(tx, observed)
        if prior is not None:
            return prior
        _source(tx, observed)
    source, edges, result = prepare_settlement(graph, observed['mission_id'])
    with graph.transaction() as tx:
        current = tx.conn.execute('SELECT * FROM effects WHERE workspace_id=%s AND project_id=%s AND id=%s FOR UPDATE',
            (graph.scope.workspace, graph.project, identity)).fetchone()
        if current is None or _fingerprint(current) != _fingerprint(observed):
            raise StorageError('storage.cooccurrence_reconciliation_stale')
        prior = resolved(tx, current)
        if prior is not None:
            return prior
        intent = _source(tx, current)
        publish_settlement(tx, graph, source, edges)
        node = tx.put_node('Receipt', {**_binding(current, intent), 'reconciled_at': utc_now(),
            'result': {'edges_added': result.edges_added, 'candidates_scored': result.candidates_scored}},
            {'creator': str(graph.scope.principal), 'mission': current['mission_id']})
        tx.put_edge(node.id, intent['event_id'], 'receipt_of')
        tx.put_edge(node.id, current['mission_id'], 'receipt_of')
        return node


def automatic(graph, *, transition_event_id=None):
    """One known cache repair per housekeeping tick; no generic callback."""
    # Uncommitted writer state is never cached.
    shared = not graph.database.transaction_active
    key = (graph.database.cache_identity, graph.scope, graph.project, transition_event_id)
    with writer_snapshot(graph.database, graph.scope, graph.project) as conn:
        position = conn.execute('SELECT max(position) AS position FROM journal WHERE workspace_id=%s '
            'AND project_id=%s', (graph.scope.workspace, graph.project)).fetchone()['position']
        with _SETTLED_LOCK:
            if shared and position is not None and _SETTLED.get(key) == position:
                return []
        # Materialize receipt bindings once. A correlated payload lookup can
        # rescan the entire receipt history for every ambiguous effect.
        rows = conn.execute("WITH reconciled AS MATERIALIZED (SELECT "
            f"{DOCUMENT}->>'effect_id' AS effect_id, {DOCUMENT}->>'effect_version' AS effect_version "
            "FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Receipt' "
            + literal_clause(conn, graph.scope, graph.project, 'Receipt', 'kind', KIND)
            + f"AND {DOCUMENT}->>'kind'=%s) "
            "SELECT e.id,e.version FROM effects e JOIN journal j ON j.workspace_id=e.workspace_id "
            "AND j.position=e.source_position WHERE e.workspace_id=%s AND e.project_id=%s "
            "AND e.effect=%s AND e.state='ambiguous' AND j.kind='mission.transitioned' "
            "AND (%s::text IS NULL OR convert_from(j.body,'UTF8')::jsonb#>>'{payload,event_id}'=%s) "
            "AND NOT EXISTS (SELECT 1 FROM reconciled n WHERE n.effect_id=e.id::text "
            "AND n.effect_version=e.version::text) "
            "ORDER BY e.source_position,e.ordinal LIMIT 1",
            (graph.scope.workspace, graph.project, KIND,
             graph.scope.workspace, graph.project, EFFECT, transition_event_id, transition_event_id)).fetchall()
    if not rows:
        if shared and position is not None:
            # Recorded after the snapshot closes, as a fenced reader requires.
            with _SETTLED_LOCK:
                _SETTLED[key] = position
                _SETTLED.move_to_end(key)
                while len(_SETTLED) > _SETTLED_LIMIT:
                    _SETTLED.popitem(last=False)
        return []
    row = rows[0]
    try:
        receipt = reconcile(graph, row['id'], expected_version=row['version'])
    except StorageError as error:
        if str(error) != 'storage.cooccurrence_source_changed':
            raise
        return []  # A new tick can prepare against the new immutable source.
    return [{'effect_id': str(row['id']), 'effect': EFFECT, 'reconciled': True,
             'original_attempt_outcome': 'unknown', 'receipt_id': receipt.id}]


def unresolved(conn, scope, project):
    tx = GraphStore(conn, scope, project, project_only=True)
    rows = list(complete_rows(conn, "SELECT * FROM effects WHERE workspace_id=%s AND project_id=%s "
        "AND (state='ambiguous' OR state='claimed' AND lease_until<=clock_timestamp()) ORDER BY source_position,ordinal",
        (scope.workspace, project)))
    matches, found = _receipts(tx, rows), []
    for row in rows:
        if resolved(tx, row, matches) is None:
            found.append({key: row[key] for key in ('id', 'effect', 'mission_id', 'attempts')})
            if len(found) == 100:
                break
    return found


def annotate_board(graph, board):
    from .project_graph import ProjectGraph
    if not isinstance(graph, ProjectGraph):
        return board
    views = [*board['missions'], *board['recent_history']]
    identities = list({row['mission_id'] for row in views})
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        rows = conn.execute('SELECT * FROM effects WHERE workspace_id=%s AND project_id=%s AND effect=%s '
            'AND mission_id=ANY(%s) ORDER BY source_position,ordinal',
            (graph.scope.workspace, graph.project, EFFECT, identities)).fetchall()
        tx, by_mission = GraphStore(conn, graph.scope, graph.project, project_only=True), {}
        found = _receipts(tx, rows)
        for row in rows:
            receipt = resolved(tx, row, found)
            by_mission.setdefault(row['mission_id'], []).append({'effect_id': str(row['id']),
                'effect_version': row['version'], 'original_state': row['state'],
                'current_status': 'reconciled' if receipt else row['state'],
                'reconciliation_receipt_id': receipt.id if receipt else None,
                'prior_receipt_id': row['receipt_id'], 'scope': 'non_authoritative_derived_cache',
                'meaning': ('Current cache re-established; original attempt remains unknown. No external effect replayed.'
                            if receipt else 'Recorded cache-effect state; not a Mission completion claim.')})
    for view in views:
        if view['mission_id'] in by_mission:
            view['cooccurrence_effects'] = by_mission[view['mission_id']]
    return board
