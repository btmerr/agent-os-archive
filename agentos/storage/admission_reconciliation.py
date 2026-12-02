"""Explicit administrator reconciliation of archived admission state.

The operator supplies a content-addressed observation of the retired writer
and any stopped runs not covered by retained process evidence. No PID probing,
process signaling, or automatic retirement runs at service startup.
"""

import json

from .database import StorageError, require_project
from .journal import append

TERMINAL = {'MERGED', 'CANCELLED', 'FAILED', 'ALREADY_SATISFIED'}


def baseline(conn, workspace, hold, blobs):
    row = conn.execute('SELECT body FROM journal WHERE workspace_id=%s AND position=%s',
                       (workspace, hold['source_position'])).fetchone()
    fact = json.loads(bytes(row['body']))
    if fact['kind'] != 'admission_hold.baseline':
        raise StorageError('storage.admission_baseline_required')
    archive = blobs.read_json(fact['payload']['legacy_ref'])
    from .admission_source import current
    expected = current(archive['kind'], archive['row'], archive['binding'])
    if (any(hold[key] != value for key, value in expected.items())
            or fact['payload']['current'] != expected or fact['version'] != 0
            or fact['project'] != str(hold['project_id'])
            or str(hold['project_id']) != archive['project']):
        raise StorageError('storage.admission_archive_mismatch')
    return archive


def decision(conn, scope, hold, observation):
    mission = conn.execute('SELECT state,version,run_id FROM missions '
        'WHERE workspace_id=%s AND project_id=%s AND id=%s',
        (scope.workspace, hold['project_id'], hold['mission_id'])).fetchone()
    if mission is None:
        raise StorageError('storage.admission_mission_missing')
    common = {'mission_state': mission['state'], 'workflow_version': mission['version']}
    if mission['state'] not in TERMINAL:
        if mission['state'] in {'RUNNING', 'VERIFYING', 'REVIEWING'}:
            from .admission_adoption import observe
            native = observe(conn, scope, hold['project_id'], hold['mission_id'], mission)
            if native is not None:
                return {**common, 'action': 'adopt', 'reason': 'current_native_run', 'native_run': native}
        return {**common, 'action': 'retain', 'reason': 'live_mission_requires_native_adoption'}
    active = conn.execute("SELECT 1 FROM process_registry p JOIN graph_nodes n "
        "ON n.workspace_id=p.workspace_id AND n.id=p.run_node_id WHERE p.workspace_id=%s "
        "AND n.project_id=%s AND convert_from(n.provenance,'UTF8')::jsonb->>'mission'=%s "
        "AND p.status NOT IN ('stopped','finished') LIMIT 1",
        (scope.workspace, hold['project_id'], hold['mission_id'])).fetchone()
    if active:
        return {**common, 'action': 'retain', 'reason': 'native_process_not_stopped'}
    run = hold['recorded_run_id']
    if run and hold['run_evidence_present']:
        stopped = conn.execute("SELECT source_position FROM process_observations WHERE workspace_id=%s "
            "AND project_id=%s AND run_id=%s AND kind='process' AND recorded_status IN ('stopped','finished')",
            (scope.workspace, hold['project_id'], run)).fetchone()
        if not stopped and run not in observation['stopped_runs']:
            return {**common, 'action': 'retain', 'reason': 'run_stop_evidence_required'}
        common['stopped_run'] = run
        common['process_source_position'] = stopped['source_position'] if stopped else None
    return {**common, 'action': 'retire', 'reason': 'terminal_mission_reconciled'}


def reconcile(conn, scope, blobs, *, observation_ref, apply=False):
    """Plan or commit under the workspace writer lock; reruns are harmless.

    Retirement removes only a reconstructible hold projection. Baselines, source
    archives and one journal decision per hold remain immutable. Missing missions,
    live missions without native authority and uncertain runs remain blocking.
    """
    from psycopg.rows import dict_row
    observation = blobs.read_json(observation_ref)
    if (observation.get('schema') != 'agentos.admission-reconciliation-observation.v1'
            or observation.get('workspace') != str(scope.workspace)
            or observation.get('legacy_writers_fenced') is not True
            or not isinstance(observation.get('evidence'), str) or not observation['evidence'].strip()
            or not isinstance(observation.get('stopped_runs'), list)
            or any(not isinstance(run, str) or not run for run in observation['stopped_runs'])):
        raise StorageError('storage.admission_fence_observation_required')
    with conn.transaction():
        conn.execute('SET LOCAL search_path TO agentos,pg_catalog')
        with conn.cursor(row_factory=dict_row) as tx:
            owner = tx.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') AS owner "
                               "FROM pg_namespace WHERE nspname='agentos'").fetchone()
            if not owner or not owner['owner']:
                raise StorageError('storage.admission_reconciliation_admin_required')
            tx.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                       (str(scope.workspace), str(scope.principal)))
            tx.execute('SELECT position FROM journal_heads WHERE workspace_id=%s FOR UPDATE', (scope.workspace,))
            from .admission_holds import verify
            if not verify(conn, scope.workspace, blobs)['equal']:
                raise StorageError('storage.admission_comparison_failed')
            holds = tx.execute('SELECT * FROM admission_holds WHERE workspace_id=%s ORDER BY kind,source_id',
                               (scope.workspace,)).fetchall()
            results = []
            for hold in holds:
                require_project(tx, scope, hold['project_id'], write=True)
                baseline(tx, scope.workspace, hold, blobs)
                result = decision(tx, scope, hold, observation)
                result.update(kind=hold['kind'], source_id=hold['source_id'],
                              mission_id=hold['mission_id'], baseline_position=hold['source_position'])
                if apply and result['action'] in {'retire', 'adopt'}:
                    if result['action'] == 'adopt':
                        from .admission_adoption import apply as adopt
                        result['capacity_reservation_id'] = adopt(tx, scope, hold['project_id'], result)
                    append(tx, scope, hold['project_id'],
                        stream=f"admission_hold:{hold['kind']}:{hold['source_id']}", version=1,
                        kind='admission_hold.reconciled', payload={**result, 'observation_ref': observation_ref})
                    tx.execute('DELETE FROM admission_holds WHERE workspace_id=%s AND kind=%s AND source_id=%s',
                               (scope.workspace, hold['kind'], hold['source_id']))
                results.append(result)
            if apply and not verify(conn, scope.workspace, blobs)['equal']:
                raise StorageError('storage.admission_comparison_failed')
            return {'applied': apply, 'retired': sum(r['action'] == 'retire' for r in results),
                    'adopted': sum(r['action'] == 'adopt' for r in results),
                    'retained': sum(r['action'] == 'retain' for r in results), 'decisions': results}


def apply_history(conn, workspace, expected, blobs):
    """Replay decisions over imported baselines during cold recovery checks."""
    from .journal import envelopes
    seen = set()
    for fact in envelopes(conn, workspace, 'admission_hold.reconciled'):
        body = fact['payload']
        key = (body['kind'], body['source_id'])
        prior = expected.get(key)
        if (prior is None or key in seen or body['action'] not in {'retire', 'adopt'}
                or fact['version'] != 1 or fact['stream'] != f'admission_hold:{key[0]}:{key[1]}'
                or fact['project'] != prior['project_id'] or body['mission_id'] != prior['mission_id']
                or body['baseline_position'] != prior['source_position']
                or body['action'] == 'retire' and body['mission_state'] not in TERMINAL
                or body['action'] == 'adopt' and (body['mission_state'] not in {'RUNNING','VERIFYING','REVIEWING'}
                    or not body.get('capacity_reservation_id'))):
            raise StorageError('storage.admission_reconciliation_history_invalid')
        observation = blobs.read_json(body['observation_ref'])
        if (observation.get('legacy_writers_fenced') is not True
                or observation.get('workspace') != str(workspace)):
            raise StorageError('storage.admission_reconciliation_history_invalid')
        if body['action'] == 'adopt' and conn.execute("SELECT 1 FROM agentos.journal WHERE workspace_id=%s "
                "AND project_id=%s AND kind='capacity.changed' AND position<%s "
                "AND convert_from(body,'UTF8')::jsonb #>> '{payload,reservation_id}'=%s "
                "AND convert_from(body,'UTF8')::jsonb #>> '{payload,mission_id}'=%s LIMIT 1",
                (workspace, fact['project'], fact['position'], body['capacity_reservation_id'], body['mission_id'])).fetchone() is None:
            raise StorageError('storage.admission_reconciliation_history_invalid')
        seen.add(key)
        del expected[key]


def main():
    import argparse
    from pathlib import Path
    import psycopg
    from .blobs import BlobStore
    from .database import Scope
    from .runtime import read_config, private_text
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--admin-dsn-file', required=True, type=Path)
    parser.add_argument('--observation', required=True, type=Path)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    config = read_config(args.config)
    blobs = BlobStore(Path(config['blobs_dir']))
    ref = blobs.put_json(json.loads(args.observation.read_text()))
    with psycopg.connect(private_text(args.admin_dsn_file).strip(), autocommit=True) as conn:
        result = reconcile(conn, Scope(config['workspace'], config['principal']), blobs,
                           observation_ref=ref, apply=args.apply)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
