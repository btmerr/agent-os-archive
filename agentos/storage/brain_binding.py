"""Bind the single resident Brain to an enrolled native project.

Call bind only after the old generation has stopped. Request-scoped owner
checks remain in http_brain; background work uses the resident identity.
"""

from pathlib import Path

from .database import require_project
from .http_service import compose


def project_for(service, scope, root):
    from agentos.service import ServiceError
    host = service._native_reconcile.__self__.registry.host
    # The runtime root is resolved; an enrolled root may be a symlinked
    # spelling of the same directory (macOS /var -> /private/var).
    target = Path(root).resolve()
    with service.graph.database.transaction(scope) as conn:
        rows = conn.execute('SELECT root,project_id FROM checkouts WHERE workspace_id=%s '
            'AND host_id=%s', (scope.workspace, host)).fetchall()
        projects = {row['project_id'] for row in rows if Path(row['root']).resolve() == target}
        if len(projects) != 1:
            raise ServiceError('brain.repository_project_mismatch')
        project = projects.pop()
        require_owner(conn, scope, project)
    return project


def resident_repo_root(service, scope=None, preferred=None):
    """The checkout the resident Brain starts on.

    ``preferred`` (default AGENTOS_BRAIN_REPO, else the working directory)
    when it is an enrolled checkout of this host; otherwise the host's
    enrolled checkout of the base project; otherwise ``preferred`` unchanged
    so the bind error names it. The hosted core runs from a deploy checkout
    that is never enrolled, so the resident could not bind there (2026-10-13).
    """
    import os
    if preferred is None:
        preferred = os.environ.get("AGENTOS_BRAIN_REPO") or os.getcwd()
    try:
        if scope is None:
            scope = service.graph.scope
        host = service._native_reconcile.__self__.registry.host
        target = Path(preferred).resolve()
        with service.graph.database.transaction(scope) as conn:
            rows = conn.execute('SELECT root,project_id FROM checkouts WHERE workspace_id=%s '
                'AND host_id=%s ORDER BY root', (scope.workspace, host)).fetchall()
    except Exception:
        # Startup must not depend on this lookup; the bind error names the root.
        return preferred
    if any(Path(row['root']).resolve() == target for row in rows):
        return preferred
    # Enrollment rows can name checkouts that only existed on an earlier
    # host with this id; only a directory present here can be bound.
    registered = {str(entry.get('root') or '') for entry in _registry_roots(service)}
    candidates = [row['root'] for row in rows
                  if row['project_id'] == service.graph.project and Path(row['root']).is_dir()]
    for root in candidates:
        if root in registered:
            return root
    return candidates[0] if candidates else preferred


def _registry_roots(service):
    try:
        return service.known_repositories()
    except Exception:
        return []


def require_owner(conn, scope, project):
    from agentos.service import ServiceError
    require_project(conn, scope, project, write=True)
    member = conn.execute('SELECT role FROM memberships WHERE workspace_id=%s '
        'AND project_id=%s AND principal_id=%s',
        (scope.workspace, project, scope.principal)).fetchone()
    if not member or member['role'] != 'owner':
        raise ServiceError('brain.owner_required')


def bind(runtime):
    if not hasattr(runtime, '_native_origin'):
        runtime._native_origin = runtime.service, runtime.jobs
        runtime._native_bindings = {}
    base, jobs = runtime._native_origin
    project = project_for(base, base.graph.scope, runtime.repo_root)
    if runtime.service.graph.project == project:
        return
    if project == base.graph.project:
        runtime.service, runtime.jobs = base, jobs
        return
    if project not in runtime._native_bindings:
        runtime._native_bindings[project] = compose(base, base.graph.scope, project)
    service, jobs = runtime._native_bindings[project]
    service.startup_canaries_ready = base.startup_canaries_ready
    runtime.service, runtime.jobs = service, jobs


def close(runtime):
    for service, jobs in getattr(runtime, '_native_bindings', {}).values():
        jobs.close()
        service.notifier.close()
        service.graph.close()
    runtime._native_bindings = {}
