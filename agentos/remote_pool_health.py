"""Durable provider parking for the selected repository's remote registry."""

from agentos.storage import remote_health


def activate(graph, identity):
    return remote_health.activate(graph, identity)


def park_reason(graph, host, engine, identity):
    """The durable park reason for one pair under ``identity``, else None."""
    if identity is None:
        return None
    from agentos.storage.project_graph import ProjectGraph
    if isinstance(graph, ProjectGraph):
        row = remote_health.read(graph, host, engine, identity)
    else:
        # The SQLite admission tests (HostBusyLaunchRefusalTest) still read
        # parking through MissionService.show(); this goes with their port.
        with graph.lock:
            row = graph.operational().execute('SELECT parked,reason,registry_identity FROM remote_pool_health '
                'WHERE host=? AND engine=?', (host, engine)).fetchone()
    if not (row and row['parked'] and row['registry_identity'] == identity):
        return None
    return str(row['reason'] or '') or 'parked'


def parked(graph, host, engine, identity):
    return park_reason(graph, host, engine, identity) is not None


def release(graph, host, engine, identity):
    """Explicit requalification: clear one pair's streak and park under ``identity``."""
    return remote_health.release(graph, host, engine, identity)


def observe(graph, host, engine, identity, *, reason, limit, success=False, auth=False, force=False,
            canary_signature=None):
    force = force or auth
    return remote_health.observe(graph, host, engine, identity, reason=reason, limit=limit,
        success=success, force=force, canary_signature=canary_signature)
