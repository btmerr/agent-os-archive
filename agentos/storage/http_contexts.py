"""Bounded native HTTP contexts; authenticate before using any cached service."""

import threading
from urllib.parse import urlsplit

from agentos.principals import PrincipalError, READ_ONLY_SCOPE, FULL_SCOPE
from .database import StorageError
from .http_authority import ProjectPrincipals
from .http_service import compose, ProjectReplay


def snapshot_cursor(service):
    import hashlib
    import json
    graph_token = service.graph.project_mutation_token()
    # Job changes share the project journal; the empty slot keeps cursor values stable.
    jobs_token = []
    engine_token = [sorted(getattr(service, 'engines', {})),
        sorted(getattr(service, 'transports', {})), sorted(getattr(service, 'engine_inventory', ())),
        sorted(getattr(service, 'disabled_engines', ())),
        bool(getattr(service, '_engine_inventory_explicit', False))]
    encoded = json.dumps([graph_token, jobs_token, engine_token], sort_keys=True,
                         separators=(',', ':'), default=str).encode()
    return 's1.' + hashlib.sha256(encoded).hexdigest()


def query_error(request, service, exc, *, agent):
    from .read_budget import unavailable
    if unavailable(exc):
        return request._send_json({'error': 'read_unavailable'}, status=503)
    if agent:
        status, payload = request._agent_exception(exc)
        return request._send_json(payload, status=status)
    return request._send_json({'error': getattr(exc, 'code', type(exc).__name__),
        'detail': str(getattr(exc, 'detail', '') or '')[:500]}, status=500)


def install(handler, contexts):
    original_post = handler.do_POST
    handler.do_GET = lambda request: _bounded_get(request, contexts)
    # Capability and webhook routes establish their own existing authority.
    handler.do_POST = lambda request: (original_post(request)
        if urlsplit(request.path).path == '/api/v1/github/webhook' or request.path.startswith('/act/')
        else contexts.dispatch(request, 'do_POST'))
    handler.close_contexts = staticmethod(contexts.close)


def _bounded_get(request, contexts):
    from psycopg import OperationalError
    from psycopg.errors import TransactionTimeout
    from psycopg_pool import PoolTimeout
    from .read_budget import request_read, ReadBudgetExceeded
    try:
        with request_read():
            return (_readiness(request, contexts.base) if _local_readiness(request)
                    else contexts.dispatch(request, 'do_GET'))
    except (ReadBudgetExceeded, OperationalError, PoolTimeout, TransactionTimeout):
        return request._send_json({'error': 'read_unavailable'}, status=503)


def _local_readiness(request):
    from agentos.server import TS_LOGIN_HEADER
    # Canonical deploy probes are bare local GETs. This exception grants no
    # principal/project context and cannot route a query to another resource.
    # Supplied identity must still be authenticated, even from loopback.
    return (request.command == 'GET' and request.path == '/api/v1/readiness'
            and request.client_address[0] in ('127.0.0.1', '::1')
            and request.headers.get('Authorization') is None
            and request.headers.get(TS_LOGIN_HEADER) is None)


def _readiness(request, service):
    from agentos.server import _get_readiness
    try:
        return _get_readiness(request, service, urlsplit(request.path), None)
    except Exception:
        return request._send_json({'error': 'readiness_unavailable'}, status=503)


def brain_setting_change(command, path):
    """Whether a request writes one ``brain.*`` policy key."""
    from urllib.parse import unquote
    for prefix in ('/api/agent/v1/policy/', '/api/v1/policy/'):
        if command == 'POST' and path.startswith(prefix):
            return unquote(path[len(prefix):]).startswith('brain.')
    return False


class RequestContexts:
    def __init__(self, service, principals, replay, *, factory, ts_identity, brain_runtime, limit=64):
        self.base, self.principals, self.replay = service, principals, replay
        self.authority = ProjectPrincipals(service.graph, principals, replay)
        self.factory, self.ts_identity, self.brain_runtime = factory, ts_identity, brain_runtime
        self.limit, self.contexts, self.lock, self.closed = limit, {}, threading.RLock(), False

    def authenticate(self, request):
        from agentos.browser_http import internal_request
        permit = internal_request(request)
        if permit is not None:
            return permit.authenticate(self.base, request)
        writing = request.command not in ('GET', 'HEAD')
        authorization = request.headers.get('Authorization')
        if authorization:
            if not self.principals.configured():
                raise StorageError('agent_api_disabled')
            token = authorization.removeprefix('Bearer ') if authorization.startswith('Bearer ') else ''
            principal, scope = self.authority.identity(token,
                required_scope=FULL_SCOPE if writing else READ_ONLY_SCOPE)
            return scope, principal.owner
        from agentos.server import TS_LOGIN_HEADER
        try:
            self.authority.browser_actor(request.headers.get(TS_LOGIN_HEADER), self.ts_identity,
                request.client_address[0], write=writing)
        except PrincipalError:
            raise PrincipalError('identity_required') from None
        return self.base.graph.scope, True

    def context(self, scope, project, owner, *, brain_access=False):
        from .http_brain import ScopedBrain
        # Membership and credential owner flags are intersected on every request,
        # including requests that reuse a previously composed handler.
        with self.base.graph.database.transaction(scope) as conn:
            member = conn.execute('SELECT role FROM memberships WHERE workspace_id=%s '
                'AND project_id=%s AND principal_id=%s', (scope.workspace, project, scope.principal)).fetchone()
            owner = bool(owner and member and member['role'] == 'owner')
        if brain_access and not owner:
            raise PrincipalError('brain.owner_required')
        if brain_access and self.brain_runtime is not None and project != self.brain_runtime.service.graph.project:
            raise PrincipalError('brain.repository_project_mismatch')
        key = (scope, project, owner)
        with self.lock:
            if self.closed:
                raise StorageError('storage.http_contexts_closed')
            if key not in self.contexts:
                if len(self.contexts) >= self.limit:
                    raise StorageError('storage.http_context_limit')
                service, jobs = compose(self.base, scope, project)
                try:
                    brain = (ScopedBrain(self.brain_runtime, service, jobs) if owner
                        and self.brain_runtime is not None else None)
                    handler = self.factory(service, jobs, ts_identity=self.ts_identity,
                        brain_runtime=brain, principal_store=self.principals,
                        request_replay=ProjectReplay(self.replay, project, self.base.graph.project),
                        _request_context=True)
                except BaseException:
                    jobs.close()
                    raise
                self.contexts[key] = service, jobs, handler
            service, _, handler = self.contexts[key]
            service.startup_canaries_ready = self.base.startup_canaries_ready
            return handler

    def dispatch(self, request, method):
        from psycopg.errors import InsufficientPrivilege
        from .http_selection import body_preview, select
        incoming = request.rfile
        try:
            try:
                scope, owner = self.authenticate(request)
                path = urlsplit(request.path).path
                brain_access = any(path == prefix or path.startswith(prefix + '/')
                    for prefix in ('/api/agent/v1/brain', '/api/v1/brain'))
                if brain_access and owner and getattr(self.brain_runtime, '_retiring_drivers', None):
                    self.brain_runtime.reconfigure()
                # The owner's Work view and its decisions list follow the active Brain project.
                cockpit = path in ('/api/v1/cockpit/snapshot', '/api/v1/cockpit/changes',
                    '/api/v1/decisions', '/api/agent/v1/decisions')
                selected = (self.brain_runtime.service.graph.project
                    if (brain_access or cockpit and owner) and self.brain_runtime else None)
                from agentos.browser_http import internal_request
                permit = internal_request(request)
                project = select(self.base, scope, request, body_preview(request),
                    default_project=permit.project if permit is not None else selected)
                if permit is not None:
                    if project != permit.project or brain_access and request.command != 'GET':
                        raise PrincipalError('project_forbidden')
                    handler = permit.handler(self.factory, self.principals, self.replay)
                else:
                    handler = self.context(scope, project, owner, brain_access=brain_access)
            finally:
                # Save the preview for execution, but restore the connection
                # stream even when selection/authentication fails.
                preview, request.rfile = request.rfile, incoming
        except PrincipalError as exc:
            agent = urlsplit(request.path).path.startswith('/api/agent/v1')
            status = 400 if exc.code == 'invalid_project_selection' else 401 if agent and exc.code == 'unauthorized' else 403
            return request._send_json({'error': exc.code, 'detail': exc.detail}, status=status)
        except InsufficientPrivilege:
            return request._send_json({'error': 'unauthorized'}, status=403)
        except StorageError as exc:
            return request._send_json({'error': str(exc)}, status=503)
        # The connection handler keeps ownership of socket setup/teardown.
        # Only request execution delegates, with the selected class's complete
        # closure dependencies and the same I/O state (including close flags).
        bound = object.__new__(handler)
        bound.__dict__ = request.__dict__
        try:
            bound.rfile = preview
            return getattr(handler, method)(bound)
        finally:
            request.rfile = incoming
            # An owner's handler reloads the resident Brain itself. Any other
            # caller's handler holds no Brain, so its change to a Brain setting
            # left serve reporting the old state until a restart (2026-11-28).
            if brain_setting_change(request.command, path) and self.brain_runtime is not None:
                self.brain_runtime.reconfigure()

    def close(self):
        with self.lock:
            self.closed = True
            contexts, self.contexts = tuple(self.contexts.values()), {}
        for service, jobs, _ in contexts:
            jobs.close()
            if service.notifier.close():
                raise StorageError('storage.http_notifications_not_stopped')
            service.graph.close()  # request graphs do not own the shared pool
