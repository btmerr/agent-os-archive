"""Native projection drill and activation through explicit administration."""

import json
import time

from .storage.database import StorageError
from .storage.runtime import private_text, read_config, selected_config


def native_rebuild(root, args):
    import psycopg
    from .service import ServiceError
    try:
        if args.admin_dsn_file is None:
            raise StorageError('projection_rebuild.native_administration_required')
        config = read_config(selected_config(root))
        with psycopg.connect(private_text(args.admin_dsn_file).strip(),
                             autocommit=True, connect_timeout=5) as conn:
            allowed = conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') "
                                   "FROM pg_namespace WHERE nspname='agentos'").fetchone()
            if not allowed or not allowed[0]:
                raise StorageError('projection_rebuild.native_administration_required')
            report = _rebuild(conn, config['workspace'], root, repair=args.repair)
        print(json.dumps(report, indent=2))
        return 0
    except (StorageError, ServiceError) as exc:
        print(json.dumps({'ok': False, 'error': getattr(exc, 'code', str(exc))}))
        return 2
    except psycopg.Error:
        print(json.dumps({'ok': False, 'error': 'projection_rebuild.native_database_failed'}))
        return 2


def _rebuild(conn, workspace, root, *, repair):
    from .service import projection_drill_status, _record_projection_drill
    from .storage import projections
    head = conn.execute('SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s',
                        (workspace,)).fetchone()
    if head is None:
        raise StorageError('storage.workspace_unavailable')
    fingerprint = {'backend': 'postgresql', 'workspace': str(workspace),
                   'position': head[0], 'hash': head[1]}
    if repair:
        receipt = projection_drill_status(root)
        if not receipt['fresh']:
            raise StorageError('projection_rebuild.fresh_green_drill_required')
        if receipt.get('graph_fingerprint') != fingerprint:
            raise StorageError('projection_rebuild.graph_changed_since_drill')
    generation = projections.start(conn, workspace)
    activated = False
    try:
        # Stop at the observed head. Concurrent history invalidates the drill
        # rather than making this command chase a continuously moving writer.
        while projections.catch_up(conn, workspace, generation)['position'] < head[0]:
            pass
        projections.activate(conn, workspace, generation, dry_run=not repair,
                             expected_head=head)
        activated = repair
        report = {'ok': True, 'equal': True, 'backend': 'postgresql',
                  'mode': 'repair' if repair else 'drill', 'repaired': repair,
                  'graph_fingerprint': fingerprint, 'verified_at': time.time()}
        if not repair:
            _record_projection_drill(root, report)
        return report
    finally:
        if not activated:
            with conn.transaction():
                conn.execute('DELETE FROM agentos.mission_views WHERE workspace_id=%s AND generation_id=%s',
                             (workspace, generation))
                conn.execute("DELETE FROM agentos.projection_generations WHERE workspace_id=%s AND id=%s "
                             "AND state='building'", (workspace, generation))
