"""Read-only project diagnostics; retained observations never become live authority."""

from types import SimpleNamespace
import time

from .database import require_project
from .node_reads import select
from .process_registry import snapshot
from .push_registry import PushRegistry
from .runtime_health import descriptor
from .service_observations import counter
from .github_cache import quota_status
from .remote_health import status as remote_health_status


def shallow(graph, root):
    from agentos.doctor import _deferred

    # Membership must still be valid even if every following section is cached.
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
    genesis = select(graph, 'Decision', kinds=['epoch_genesis'], limit=1,
                     insertion_order=True, newest_first=False)
    if genesis:
        node = genesis[0]
        predecessor = node.payload.get('predecessor') or {}
        epoch = {'epoch': node.payload.get('epoch'), 'since': node.created_at,
            'predecessor_archive': predecessor.get('archive_path'),
            'predecessor_sha256': predecessor.get('database_sha256'),
            'carried_ideas': len(node.payload.get('carried_ideas') or [])}
    else:
        epoch = {'epoch': 1, 'genesis': None, 'detail': 'no genesis record; original epoch'}
    return {'scope': {'workspace': str(graph.scope.workspace), 'project': str(graph.project)},
        'graph_db': descriptor(SimpleNamespace(graph=graph, state_root=root)),
        'push_delivery': PushRegistry(graph).health(), 'epoch': epoch,
        'github_quota': quota_status(graph, time.time(), count_holds=False),
        'remote_pool_health': remote_health_status(graph),
        'projection_rebuild': _deferred('PostgreSQL recovery verification is recorded by restore --verify')}


def operational(graph):
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        require_project(conn, graph.scope, graph.project)
        identity = (graph.scope.workspace, graph.project)
        counts = {row['type']: row['n'] for row in conn.execute(
            'SELECT type,count(*) AS n FROM graph_nodes WHERE workspace_id=%s AND project_id=%s GROUP BY type', identity)}
        processes = conn.execute('SELECT * FROM process_registry WHERE workspace_id=%s AND project_id=%s '
            'ORDER BY created_at DESC,run_node_id LIMIT 51', identity).fetchall()
        history = conn.execute('SELECT count(*) AS n FROM process_observations WHERE workspace_id=%s '
            "AND project_id=%s AND kind='process'", identity).fetchone()['n']
        holds = conn.execute('SELECT count(*) AS n FROM github_deferrals WHERE workspace_id=%s AND project_id=%s', identity).fetchone()['n']
        failures = counter(graph, 'dispatch_failures')
    return {'node_counts': counts, 'dispatch_failures': failures,
        'dispatch_failure_scope': 'native project increments; imported graph-wide baselines are historical',
        'processes': [{**snapshot(row), 'pid_alive': None,
            'liveness': 'unverified', 'process_authority': False} for row in processes[:50]],
        'process_coverage': {'row_limit': 50, 'truncated': len(processes) > 50,
            'retained_imported_processes': history, 'imported_process_authority': False},
        'orphans': {'status': 'unknown', 'complete': False,
            'detail': 'PID identity and host ownership must be verified before classifying a live process'},
        'github_quota': {**quota_status(graph, time.time()),
            'deferred_delivery_count': holds, 'reconciliation_required_count': holds,
            'next_retry_at': None, 'detail': 'retained holds do not authorize delivery or a retry'}}


def diagnose(graph, *, deep, mirror, probe_hosts, host_transport, engine_capabilities,
             posture_provenance, present_bootstrap_keys, bootstrap_engine_slots):
    from agentos import doctor
    from agentos.usage import burn_report, lifetime_usage
    from .backup_diagnostics import report as backup_report
    from .host_inventory import reconcile

    root = graph.state_root
    report = doctor.shallow_diagnose(graph, root=root, engine_capabilities=engine_capabilities,
        posture_provenance=posture_provenance, present_bootstrap_keys=present_bootstrap_keys)
    if not deep:
        return report
    report.update(projection='deep', **operational(graph))
    report['recovery_inventory'] = reconcile(root)
    report['hosts'] = doctor.diagnose_hosts(root,
        (host_transport or doctor.default_remote_transport(root)) if probe_hosts else None,
        graph=graph)
    report['host_utilization'] = doctor._deferred(
        'native host capacity includes durable reservations; mission state alone cannot prove free capacity')
    report['apns'] = {**doctor.configuration_health(), **report['push_delivery']}
    report['chain'] = graph.verify_integrity()
    report['integrity_deferred'] = False
    report['lifetime_usage'] = lifetime_usage(graph)
    try:
        report['usage'] = burn_report(graph)
    except Exception:
        # As in the SQLite doctor: a usage fault never hides the rest of the report.
        report['usage'] = {}
    report['backups'] = backup_report(root, mirror)
    report['analytics_freshness'] = doctor._analytics_freshness(root)
    report['state_permissions'] = doctor._compact_permission_audit(doctor.audit_state_permissions(root))
    report['skill_candidates'] = doctor._deferred('skill mining requires a separate bounded projection')
    report['worktrees_on_disk'] = doctor.worktrees_on_disk_section(root)
    report['deferred_sections'] = ['host_utilization', 'skill_candidates', 'projection_rebuild']
    # Incomplete operational adoption must remain visible, even on an empty fixture.
    report['complete'] = False
    return report
