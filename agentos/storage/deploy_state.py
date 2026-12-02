"""Read native deployment state and atomically attribute successful releases."""

import os
import time

from .bookkeeping import require_coverage
from .runtime import open_graph


def selected():
    return os.environ.get('AGENTOS_POSTGRES_CONFIG') is not None


def observation(root, read):
    # The driver may run one release behind a database its candidate just
    # migrated (2026-10-10 deadlock), so a newer schema still reads here.
    graph = open_graph(root, newer_schema=True)
    try:
        with graph.database.transaction(graph.scope) as conn:
            require_coverage(conn)
            return read(conn, graph.scope.workspace)
    finally:
        graph.close()


def _jobs(conn, workspace):
    return [(row['id'], row['status'], row['accepted_at'].timestamp()) for row in conn.execute(
        "SELECT j.id,a.status,j.accepted_at FROM jobs j JOIN job_attempts a "
        "ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt "
        "WHERE j.workspace_id=%s AND a.status IN ('queued','running') ORDER BY j.accepted_at",
        (workspace,)).fetchall()]


def planning(root):
    from agentos.deploy import DeployError
    try:
        return observation(root, _jobs)
    except Exception as exc:
        raise DeployError('native planning registry is unreadable') from exc


_RECEIPT = "convert_from({0}.payload,'UTF8')::jsonb"


def busy(root):
    """Ids of the work a core restart would interrupt: running jobs
    (planning turns, replies) and Builds in RUNNING, VERIFYING or REVIEWING
    that are not parked for their owner. A queued job is durable and starts
    after the restart, so it does not hold a release. Unreadable state reads
    as busy."""
    from .worker_projects import parked, pipeline_evidence

    def read(conn, workspace):
        building = [row['id'] for row in conn.execute(
            "SELECT id FROM missions WHERE workspace_id=%s AND state='RUNNING' ORDER BY id",
            (workspace,)).fetchall()]
        pipelines = [row['mission_id'] for row in pipeline_evidence(conn, workspace) if not parked(row)]
        return [identity for identity, status, _ in _jobs(conn, workspace) if status == 'running'] + building + pipelines
    try:
        return observation(root, read)
    except Exception:
        from agentos.deploy import DRAIN_UNREADABLE
        return [DRAIN_UNREADABLE]


def delivering(root, now, window):
    """Access grants whose broker intent is recorded but not yet resolved.

    Only intents younger than ``window`` seconds count: the broker resolves
    one within seconds, and an older one is a stopped call that holding
    releases cannot help. Unreadable state reads as a delivery in flight.
    """
    since = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(now - window))

    def read(conn, workspace):
        return [row['grant_id'] for row in conn.execute(
            "SELECT " + _RECEIPT.format('i') + "->>'grant_id' AS grant_id FROM graph_nodes i "
            "WHERE i.workspace_id=%s AND i.type='Receipt' AND i.query_effect=md5('access_intent') "
            "AND i.created_at>=%s AND NOT EXISTS(SELECT 1 FROM graph_nodes r "
            "WHERE r.workspace_id=i.workspace_id AND r.project_id=i.project_id AND r.type='Receipt' "
            "AND r.query_run=i.query_run AND r.created_at>=i.created_at "
            "AND " + _RECEIPT.format('r') + "->>'grant_id'=" + _RECEIPT.format('i') + "->>'grant_id' "
            "AND " + _RECEIPT.format('r') + "->>'access_status'<>'intent') ORDER BY i.created_at",
            (workspace, since)).fetchall()]
    try:
        return observation(root, read)
    except Exception:
        from agentos.deploy import DRAIN_UNREADABLE
        return [DRAIN_UNREADABLE]


def draining(root, now=None):
    """Live, restart-parked, and overrun pipelines; uncertain state is never parked.

    An overrun pipeline has run past its mission's time budget. It keeps
    running untouched but no longer holds deploy activation.
    """
    from .worker_projects import overrun_seconds, parked, pipeline_evidence
    try:
        rows = observation(root, pipeline_evidence)
    except Exception:
        from agentos.deploy import DRAIN_UNREADABLE
        return {'live': [DRAIN_UNREADABLE], 'parked': [], 'overrun': []}
    now = time.time() if now is None else now
    overrun = [row['mission_id'] for row in rows if not parked(row) and overrun_seconds(row, now) is not None]
    return {'live': [row['mission_id'] for row in rows if not parked(row) and row['mission_id'] not in overrun],
            'parked': [row['mission_id'] for row in rows if parked(row)], 'overrun': overrun}


MIGRATION_SCHEMA = 'agentos.deploy-migration.v1'
#: One lock wait and the number of attempts: 360 s at most, under the driver's 600 s.
MIGRATION_LOCK_WAIT = '180s'
MIGRATION_LOCK_ATTEMPTS = 2


def migrate(root):
    """Apply this code's pending schema versions; install() skips applied ones.

    The deploy driver runs this module from the candidate's own checkout, so
    the candidate's versions are installed. It connects with the private
    administration DSN; the runtime role is the runtime DSN's login. On a
    host without the driver, AGENTOS_POSTGRES_CONFIG is unset and the state
    root's own postgres.json is the configuration.
    """
    from .database import StorageError
    from .runtime import private_text, read_config, selected_config
    selected = selected_config(root)
    if selected is None:
        raise StorageError('storage.runtime_config_missing')
    config = read_config(selected)
    import psycopg
    from .schema import install
    admin = _admin_file(config, root)
    with psycopg.connect(private_text(config['dsn_file']).strip(), connect_timeout=5) as runtime:
        role = runtime.info.user
    # Background readers hold a table for up to two minutes (2026-11-10: a
    # 30 s wait never got graph_edges), so wait longer than that. A refused
    # attempt rolls back whole; the attempts stay inside the driver's limit.
    with psycopg.connect(private_text(admin).strip(), autocommit=True, connect_timeout=5,
                         options='-c lock_timeout=' + MIGRATION_LOCK_WAIT) as conn:
        for attempt in range(MIGRATION_LOCK_ATTEMPTS):
            try:
                install(conn, runtime_role=role)
                break
            except (psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected):
                if attempt + 1 == MIGRATION_LOCK_ATTEMPTS:
                    raise
        query_posture(conn)
        readonly_login(conn, admin.with_name('readonly.dsn'), config)
        return [row[0] for row in conn.execute('SELECT version FROM agentos.schema_versions ORDER BY version')]


#: The two largest tables: re-analyze after 2% of rows change, not 10%
#: (graph_nodes, 1.3 GB, was last analyzed three days before 2026-10-26).
FAST_ANALYZE_TABLES = ('agentos.graph_nodes', 'agentos.graph_edges')


def query_posture(conn):
    """Statistics the core's settings rely on (ideas 01M5X3D29A, 01M5X3SD6R); every step is idempotent.

    The extension is created only where the server preloads its library, so a
    cluster without it keeps working and the doctor reports it unavailable.
    """
    preloaded = conn.execute("SELECT current_setting('shared_preload_libraries')").fetchone()[0]
    if 'pg_stat_statements' in [name.strip() for name in str(preloaded).split(',')]:
        conn.execute('CREATE EXTENSION IF NOT EXISTS pg_stat_statements SCHEMA public')
    for table in FAST_ANALYZE_TABLES:
        conn.execute(f'ALTER TABLE {table} SET (autovacuum_analyze_scale_factor=0.02)')
    conn.execute('ANALYZE ' + ', '.join((*FAST_ANALYZE_TABLES, 'agentos.journal')))


def _admin_file(config, root):
    from pathlib import Path
    return Path(config.get('backup_dsn_file') or Path(root) / 'postgres' / 'admin.dsn')


def provision_readonly(root):
    """The read-only login outside a release migration (the hosted core, whose release is a new image)."""
    import psycopg
    from .runtime import private_text, read_config
    config = read_config(os.environ['AGENTOS_POSTGRES_CONFIG'])
    admin = _admin_file(config, root)
    with psycopg.connect(private_text(admin).strip(), autocommit=True, connect_timeout=5,
                         options='-c lock_timeout=30s') as conn:
        return readonly_login(conn, admin.with_name('readonly.dsn'), config)


READONLY_ROLE = 'aos_readonly'
#: The server enforces these for every session of the read-only login.
READONLY_SETTINGS = (('default_transaction_read_only', 'on'), ('statement_timeout', '15s'),
                     ('idle_in_transaction_session_timeout', '30s'))
#: Columns the read-only login never reads: a phone's push address.
READONLY_WITHHELD = {'push_registrations': ('token',)}


def readonly_login(conn, dsn_file, config=None):
    """A database login for query evidence (idea 01M5X3SSZ8); every step is idempotent.

    It reads every agentos table and the statistics views, writes nothing,
    and stops any statement after 15 seconds. On a local cluster it connects
    only through the local socket, so it has no password. With an external
    database (agentos/external_postgres.py) its password stays in an
    owner-only password file the DSN names; the server gets only the SCRAM
    verifier. The DSN file never holds a password. Tables added
    later are granted at the next release. Only a superuser can give it
    BYPASSRLS; under any other administration login this step does nothing.
    """
    if not conn.execute('SELECT rolsuper FROM pg_roles WHERE rolname=current_user').fetchone()[0]:
        return None
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    from agentos.external_postgres import readonly_credential
    credential = readonly_credential(config, READONLY_ROLE)
    role = sql.Identifier(READONLY_ROLE)
    if conn.execute('SELECT 1 FROM pg_roles WHERE rolname=%s', (READONLY_ROLE,)).fetchone() is None:
        conn.execute(sql.SQL('CREATE ROLE {} LOGIN').format(role))
    # Row security would hide every row; reading is all this login can do.
    conn.execute(sql.SQL('ALTER ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION '
                         'BYPASSRLS PASSWORD {}').format(
                             role, sql.Literal(credential[0]) if credential else sql.NULL))
    for name, value in READONLY_SETTINGS:
        conn.execute(sql.SQL('ALTER ROLE {} SET {} = {}').format(role, sql.Identifier(name), sql.Literal(value)))
    conn.execute(sql.SQL('GRANT pg_read_all_stats TO {}').format(role))
    conn.execute(sql.SQL('GRANT USAGE ON SCHEMA agentos TO {}').format(role))
    tables = conn.execute("SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                          "WHERE n.nspname='agentos' AND c.relkind IN ('r','p','v','m') ORDER BY 1").fetchall()
    for (table,) in tables:
        name = sql.Identifier('agentos', table)
        withheld = READONLY_WITHHELD.get(table)
        if withheld is None:
            conn.execute(sql.SQL('GRANT SELECT ON {} TO {}').format(name, role))
            continue
        conn.execute(sql.SQL('REVOKE SELECT ON {} FROM {}').format(name, role))
        columns = [row[0] for row in conn.execute(
            'SELECT attname FROM pg_attribute WHERE attrelid=%s::regclass AND attnum>0 AND NOT attisdropped '
            'ORDER BY attnum', ('agentos.' + table,)).fetchall() if row[0] not in withheld]
        conn.execute(sql.SQL('GRANT SELECT ({}) ON {} TO {}').format(
            sql.SQL(',').join(map(sql.Identifier, columns)), name, role))
    if conn.execute("SELECT 1 FROM pg_available_extensions WHERE name='hypopg'").fetchone():
        conn.execute('CREATE EXTENSION IF NOT EXISTS hypopg SCHEMA public')
    target = conninfo_to_dict(conn.info.dsn)
    target.pop('password', None)
    if credential:
        target['passfile'] = credential[1]
    temporary = dsn_file.with_name('.' + dsn_file.name + '.tmp')
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        stream.write(make_conninfo(**{**target, 'user': READONLY_ROLE}) + '\n')
    os.replace(temporary, dsn_file)
    return dsn_file


def main(argv=None):
    """Print one JSON line; an error names only its type, never a DSN."""
    import argparse
    import json
    parser = argparse.ArgumentParser(prog='agentos.storage.deploy_state')
    parser.add_argument('--state-root', required=True)
    args = parser.parse_args(argv)
    try:
        versions = migrate(args.state_root)
    except Exception as exc:
        code = exc.args[0] if exc.args and isinstance(exc.args[0], str) and exc.args[0].startswith('storage.') else None
        print(json.dumps({'schema': MIGRATION_SCHEMA, 'error': code or type(exc).__name__,
                          'sqlstate': getattr(exc, 'sqlstate', None)}))
        return 1
    print(json.dumps({'schema': MIGRATION_SCHEMA, 'versions': versions}))
    return 0


def require_native_release(deployer, revision):
    if selected() and deployer.git('cat-file', '-e', revision + ':agentos/storage/runtime.py', check=False).returncode:
        from agentos.deploy import DeployError
        raise DeployError('previous release predates PostgreSQL; service remains stopped')


def record_receipts(graph, commits, candidate, health):
    """Attribute only this deployed range; each receipt and edge commit together."""
    from .database import require_project
    from .graph import GraphStore

    recorded, skipped = [], []
    for commit in commits:
        try:
            with graph.database.transaction(graph.scope) as conn:
                # The common writer lock also serializes duplicate attribution
                # by concurrent deploy processes before their existence check.
                require_project(conn, graph.scope, graph.project, write=True)
                tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
                from .query_documents import literal_clause
                merge = conn.execute("SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
                    "AND type='Receipt' " + literal_clause(conn, graph.scope, graph.project, 'Receipt', 'effect', 'merge')
                    + "AND convert_from(payload,'UTF8')::jsonb->>'effect'='merge' "
                    "AND convert_from(payload,'UTF8')::jsonb->>'sha'=%s ORDER BY id LIMIT 1",
                    (graph.scope.workspace, graph.project, commit)).fetchone()
                if merge is None:
                    skipped.append({'commit': commit, 'reason': 'no_delivery_record'})
                    continue
                run_id = tx.get(merge['id']).payload.get('run')
                if not isinstance(run_id, str) or not run_id:
                    skipped.append({'commit': commit, 'reason': 'delivery_record_missing_run'})
                    continue
                run = tx.get(run_id)
                mission_id = run.provenance.get('mission') if run is not None and run.type == 'Run' else None
                if not isinstance(mission_id, str) or not mission_id:
                    skipped.append({'commit': commit, 'run': run_id, 'reason': 'run_not_bound_to_mission'})
                    continue
                exists = conn.execute("SELECT 1 FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
                    "AND type='Receipt' " + literal_clause(conn, graph.scope, graph.project, 'Receipt', 'effect', 'deploy')
                    + "AND convert_from(payload,'UTF8')::jsonb->>'effect'='deploy' "
                    "AND convert_from(payload,'UTF8')::jsonb->>'run'=%s "
                    "AND convert_from(payload,'UTF8')::jsonb->>'deployed_commit'=%s LIMIT 1",
                    (graph.scope.workspace, graph.project, run_id, candidate)).fetchone()
                if exists:
                    continue
                receipt = tx.put_node('Receipt', {'effect': 'deploy', 'run': run_id,
                    'merge_commit': commit, 'deployed_commit': candidate, 'candidate_sha': candidate,
                    'health': dict(health or {})}, {'creator': 'agentos', 'mission': mission_id})
                tx.put_edge(receipt.id, mission_id, 'receipt_of')
            recorded.append({'commit': commit, 'run': run_id, 'mission': mission_id, 'receipt': receipt.id})
        except Exception as exc:
            skipped.append({'commit': commit, 'reason': str(exc)})
    return {'recorded': recorded, 'skipped': skipped}


if __name__ == '__main__':
    raise SystemExit(main())
