"""Resolve explicit API selectors and legacy repository roots through the catalog."""

from io import BytesIO
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID

from agentos.principals import PrincipalError
from .database import require_project


def resource_project(conn, workspace, path):
    match = re.match(r'/api/(?:agent/v1|v1)/(missions|work|builds|backlog|conversations|decisions|jobs)/([^/]+)(?:/|$)', path)
    if match is None:
        return None
    identity = unquote(match.group(2))
    if match.group(1)=='work':
        from agentos.work_product import _parse_work_id, WorkProductError
        try: _kind,identity=_parse_work_id(identity)
        except WorkProductError: pass
    if not 1 <= len(identity) <= 128:
        raise PrincipalError('invalid_project_selection')
    table = 'jobs' if match.group(1) == 'jobs' else 'graph_nodes'
    row = conn.execute(f'SELECT project_id FROM {table} WHERE workspace_id=%s AND id=%s',
        (workspace, identity)).fetchone()
    return row['project_id'] if row else None


def body_preview(request):
    """Replay the exact bounded body to the normal route parser after selection."""
    if request.command != 'POST':
        return {}
    try:
        from agentos.limit_policy import body_length
        length = body_length(request.headers.get('Content-Length'))
        raw = request.rfile.read(length)
        request.rfile = BytesIO(raw)
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (ValueError, UnicodeError):
        return {}


def select(base, scope, request, body, *, default_project=None):
    try:
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True, max_num_fields=100)
        for key in ('workspace_id', 'project_id', 'repo_root', 'repository_root'):
            if key in query and len(query[key]) != 1:
                raise ValueError
        if 'workspace_id' in query and UUID(query['workspace_id'][0]) != scope.workspace:
            raise PrincipalError('project_forbidden')
        explicit = UUID(query['project_id'][0]) if 'project_id' in query else None
        roots = [query[key][0] for key in ('repo_root', 'repository_root') if key in query]
        roots.extend(body[key] for key in ('repo_root', 'repository_root') if key in body)
        if any(not isinstance(root, str) for root in roots):
            raise ValueError
        alternatives = [{str(Path(root).expanduser()), str(Path(root).expanduser().resolve())} for root in roots if root]
        normalized = set().union(*alternatives) if alternatives else set()
    except (ValueError, OSError):
        raise PrincipalError('invalid_project_selection') from None
    project, database = explicit or default_project or base.graph.project, base.graph.database
    with database.transaction(scope) as conn:
        if normalized:
            host = base._native_reconcile.__self__.registry.host
            rows = conn.execute('SELECT root,project_id FROM checkouts WHERE workspace_id=%s '
                'AND host_id=%s AND root=ANY(%s)', (scope.workspace, host, sorted(normalized))).fetchall()
            observed = {row['root'] for row in rows}
            if any(not options & observed for options in alternatives):
                raise PrincipalError('project_forbidden', 'This repository is not enrolled for this host. Complete native repository enrollment before creating Work.')
            projects = {row['project_id'] for row in rows}
            if len(projects) != 1 or explicit is not None and explicit not in projects:
                raise PrincipalError('invalid_project_selection')
            project = projects.pop()
        resource = resource_project(conn, scope.workspace, urlsplit(request.path).path)
        if resource is not None:
            if (explicit is not None or normalized) and project != resource:
                raise PrincipalError('invalid_project_selection')
            project = resource
        require_project(conn, scope, project, write=request.command not in ('GET', 'HEAD'))
    return project
