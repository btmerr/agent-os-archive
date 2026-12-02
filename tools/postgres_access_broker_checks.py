"""Native grant lookup and replay with a fake provider and unrelated history."""

from dataclasses import replace

from agentos.access_broker import AccessBroker, grant_revoked
from tests.test_access_broker import AccessBrokerTest, FakeProvider, NOW


def checks(graph, other):
    fixture = AccessBrokerTest()
    grant = fixture._grant()
    request = fixture._request(grant)
    broker = AccessBroker(graph, clock=lambda: NOW)
    provider = FakeProvider()
    provider.graph = graph
    assert broker.prior_grant(broker._binding(grant)) is None
    def execute(request=request, approval=None):
        return broker.execute(grant=grant, request=request, approval_check=lambda unused: approval,
                              mutate=provider.mutate, observe=provider.observe)
    assert execute(approval='access.approval_revoked').status == 'refused'
    assert provider.calls == 0
    result = execute()
    assert result.ok and provider.calls == 1
    graph.put_node('Receipt', {'effect': 'access_grant_revocation',
        'approving_answer_id': grant.approving_answer_id}, {'creator': 'fixture-owner'})
    # A page-size workaround would miss the older grant after these records.
    with graph.transaction() as tx:
        for index in range(1001):
            tx.put_node('Receipt', {'effect': 'fixture.unrelated', 'index': index}, {'creator': 'fixture'})
    assert broker.prior_grant(broker._binding(grant)) == grant
    assert execute() == result and provider.calls == 1
    assert execute(replace(request, reviewed_candidate_digest='changed')).status == 'refused'
    assert provider.calls == 1
    assert AccessBroker(other, clock=lambda: NOW).prior_grant(broker._binding(grant)) is None
    assert AccessBroker(other, clock=lambda: NOW)._receipts(grant.id) == []
    assert grant_revoked(graph, grant.approving_answer_id)
    assert not grant_revoked(other, grant.approving_answer_id)
    fresh = fixture._grant(reviewed_candidate_digest='fresh')
    refused = broker.execute(grant=fresh, request=fixture._request(fresh),
        approval_check=lambda unused: 'access.approval_revoked' if grant_revoked(graph, fresh.approving_answer_id) else None,
        mutate=provider.mutate, observe=provider.observe)
    assert refused.status == 'refused' and provider.calls == 1
    observed = fixture._grant(reviewed_candidate_digest='observation', run_id='observation-run')
    observed_request = fixture._request(observed)
    timed = FakeProvider()
    timed.graph, timed.mode = graph, 'timeout'
    assert broker.execute(grant=observed, request=observed_request,
        approval_check=lambda unused: None, mutate=timed.mutate, observe=timed.observe).status == 'unresolved'
    assert broker.observe_only(grant=observed, request=observed_request,
        approval_check=lambda unused: None, observe=timed.observe).ok
    assert timed.calls == 1
    assert AccessBroker(other, clock=lambda: NOW).observe_only(
        grant=observed, request=observed_request, approval_check=lambda unused: None,
        observe=timed.observe).code == 'access.intent_missing'
