"""Resolve authenticated identities and require explicit project memberships."""

from dataclasses import replace

from agentos.principals import PrincipalError, FULL_SCOPE, READ_ONLY_SCOPE
from .database import StorageError, require_project


def browser_request_identity(request, authority, configured_identity):
    from agentos.browser_http import internal_request
    permit = internal_request(request)
    if permit is not None:
        return permit.identity(authority.graph, request)
    from agentos.server import TS_LOGIN_HEADER
    request._native_browser_actor, request._native_browser_owner = None, False
    writing = request.command not in ('GET', 'HEAD')
    if request.headers.get('Authorization'):
        principal, error = request._agent_auth(required_scope=FULL_SCOPE if writing else READ_ONLY_SCOPE)
        if principal is not None:
            request._native_browser_actor, request._native_browser_owner = principal.principal_id, principal.owner
        return error is None
    try:
        request._native_browser_actor = authority.browser_actor(request.headers.get(TS_LOGIN_HEADER),
            configured_identity, request.client_address[0], write=writing)
        request._native_browser_owner = authority.is_owner()
        return True
    except PrincipalError:
        return False


class ProjectPrincipals:
    def __init__(self, graph, principals, replay):
        if principals is None or replay is None:
            raise StorageError('storage.native_http_authority_required')
        self.graph, self.principals = graph, principals

    def configured(self):
        return self.principals.configured()

    def is_owner(self):
        with self.graph.database.transaction(self.graph.scope) as conn:
            require_project(conn, self.graph.scope, self.graph.project)
            row = conn.execute('SELECT role FROM memberships WHERE workspace_id=%s AND project_id=%s '
                'AND principal_id=%s', (self.graph.scope.workspace, self.graph.project, self.graph.scope.principal)).fetchone()
            return row['role'] == 'owner'

    def resolve(self, token, *, required_scope):
        principal, scope = self.resolve_context(token, self.graph.project, required_scope=required_scope)
        if scope != self.graph.scope:
            raise PrincipalError('unauthorized')
        return principal

    def resolve_context(self, token, project, *, required_scope):
        from psycopg.errors import InsufficientPrivilege
        principal, scope = self.identity(token, required_scope=required_scope)
        try:
            with self.graph.database.transaction(scope) as conn:
                require_project(conn, scope, project, write=required_scope == FULL_SCOPE)
                member = conn.execute('SELECT role FROM memberships WHERE workspace_id=%s '
                    'AND project_id=%s AND principal_id=%s', (scope.workspace, project, scope.principal)).fetchone()
        except (StorageError, InsufficientPrivilege):
            raise PrincipalError('project_forbidden') from None
        return replace(principal, owner=principal.owner and member['role'] == 'owner'), scope

    def identity(self, token, *, required_scope):
        principal = self.principals.resolve(token, required_scope=required_scope)
        try:
            scope = self.graph.database.resolve_verified_identity(self.graph.scope.workspace,
                provider='legacy-agent-api', subject=principal.principal_id)
        except StorageError:
            raise PrincipalError('unauthorized') from None
        return principal, scope

    def browser_actor(self, login, configured_identity, peer, *, write):
        """Private host configuration explicitly links its one browser owner.

        This is not email inference or an ambient loopback grant. The exact
        configured Tailscale proxy subject and current project access are both
        required. A missing link requires host configuration by the owner.
        """
        from psycopg.errors import InsufficientPrivilege
        linked = getattr(self.graph, 'runtime_config', {}).get('browser_login')
        if not linked or login != linked or configured_identity != linked or peer not in ('127.0.0.1', '::1'):
            raise PrincipalError('unauthorized')
        try:
            with self.graph.database.transaction(self.graph.scope) as conn:
                require_project(conn, self.graph.scope, self.graph.project, write=write)
        except (StorageError, InsufficientPrivilege):
            raise PrincipalError('unauthorized') from None
        return str(self.graph.scope.principal)
