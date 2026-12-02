"""Native browser owner linking and per-request access revocation."""

from http.client import HTTPConnection
import json

from agentos.principals import PrincipalError
from agentos.storage.http_authority import ProjectPrincipals
from agentos.storage.identity import IdentityAdmin
from tools.postgres_core_proof import rejected


LOGIN = 'fixture-owner@example.invalid'


def checks(service, port, token, admin, resolver, replay):
    graph = service.graph
    def request(*, login=LOGIN, method='GET', csrf=True, bearer=None, path='/api/v1/work'):
        client = HTTPConnection('127.0.0.1', port, timeout=15)
        headers = {'Tailscale-User-Login': login, 'Content-Type': 'application/json'}
        if csrf:
            headers.update({'Cookie': 'agentos_csrf=fixture', 'X-Agentos-Csrf': 'fixture'})
        if bearer is not None:
            headers['Authorization'] = 'Bearer ' + bearer
        try:
            client.request(method, path, body='{}' if method == 'POST' else None, headers=headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()
    authority = ProjectPrincipals(graph, resolver, replay)
    rejected(PrincipalError, lambda: authority.browser_actor(LOGIN, LOGIN, '203.0.113.1', write=False))
    rejected(PrincipalError, lambda: authority.browser_actor(LOGIN, 'different', '127.0.0.1', write=False))
    status, body = request()
    if status == 503 and body.get('error') == 'work_refresh_pending':
        observer = graph.database.work_observations
        observer.thread.join(5)
        assert not observer.thread.is_alive()
        status, body = request()
    assert status == 200, (status, body)
    status, snapshot = request(path='/api/v1/cockpit/snapshot')
    assert status == 200, (status, snapshot)
    assert all(row['available'] and not row['stale'] and row['error'] is None
               for row in snapshot['resources'].values()), snapshot['resources']
    status, body = request(path='/api/agent/v1/burn', bearer=token)
    if status == 503:
        assert body['error']['code'] == 'usage_observation_pending', body
        graph.database.usage_observations.thread.join(5)
        status, body = request(path='/api/agent/v1/burn', bearer=token)
    assert status == 200 and body['observation']['available'] and 'engines' in body, (status, body)
    assert request(login='unlinked@example.invalid')[0] == 403
    assert request(method='POST', csrf=False)[0] == 403
    assert request(bearer='invalid')[0] == 403
    graph.runtime_config = {}
    assert request()[0] == 403
    graph.runtime_config = {'browser_login': LOGIN}
    catalog = IdentityAdmin(admin)
    try:
        catalog.membership(graph.scope.workspace, graph.project, graph.scope.principal, 'reader')
        assert request()[0] == 200
        assert request(method='POST')[0] == 403
        assert request(method='POST', bearer=token)[0] == 403
        catalog.remove_membership(graph.scope.workspace, graph.project, graph.scope.principal)
        assert request()[0] == 403
    finally:
        catalog.membership(graph.scope.workspace, graph.project, graph.scope.principal, 'owner')
