"""Brain goal and authority reads on disposable native graph data; no provider calls."""

from agentos.brain import BRAIN_EPOCH, OperatorBrain, thread_view


def checks(service, repository, jobs, admin):
    graph = service.graph
    brain = OperatorBrain(service, repository, jobs=jobs, transport='stub')
    assert brain.standing_intent() is None
    idea = graph.put_node('Idea', {'text': 'Brain fixture', 'repository_root': str(repository), 'status': 'queued'}, {'creator': 'fixture'})
    intent = graph.put_node('Memory', {'statement': 'Plan ' + idea.id,
        'scope': {'repo_root': str(repository)}, 'tags': ['standing-intent', f'brain-epoch-{BRAIN_EPOCH}']},
        {'creator': brain.operator_actor})
    view = brain.standing_intent()
    assert view['id'] == intent.id and view['status'] == 'active', view
    assert idea.id in {row['id'] for row in view['scope']['targets']}, view
    # Exercise the full observation path that the resident driver uses. Its
    # planning-question reads must not fall back to SQLite locks or handles.
    from unittest.mock import patch
    from agentos import brain_autopilot
    from agentos.storage.brain_planning import unanswered_conversations
    conversation = graph.put_node('Conversation', {'planning_interview': {
        'question_batch': 'Which fixture?', 'owner_answer': None}}, {'creator': 'fixture'})
    answered = graph.put_node('Conversation', {'planning_interview': {
        'question_batch': 'Answered', 'owner_answer': 'yes'}}, {'creator': 'fixture'})
    card = graph.put_node('Decision', {'kind': brain_autopilot.OWNER_QUESTION_KIND,
        'repo_root': brain.repo_root, 'conversation_id': conversation.id}, {'creator': brain.actor})
    assert conversation.id in {n.id for n in unanswered_conversations(graph)}
    assert answered.id not in {n.id for n in unanswered_conversations(graph)}
    assert [n.id for n in brain_autopilot.owner_question_cards(brain, conversation.id)] == [card.id]
    from agentos.storage.identity import IdentityAdmin
    from agentos.storage.project_graph import ProjectGraph
    private = IdentityAdmin(admin).project(graph.scope.workspace, 'private Brain questions')
    IdentityAdmin(admin).membership(graph.scope.workspace, private, graph.scope.principal, 'owner')
    hidden = ProjectGraph(graph.database, graph.scope, private)
    hidden.put_node('Conversation', dict(conversation.payload), {'creator': 'fixture'})
    assert len(unanswered_conversations(graph)) == 1
    with patch.object(brain_autopilot, 'refresh_repository_view', return_value={}):
        state, digest = brain.sense()
    assert isinstance(state, dict) and digest
    # A reply link needs the source id/kind, never a large planning body.
    from agentos.storage.brain_thread_reads import thread_sources
    huge = graph.put_node('Conversation', {'turns': [{'role': 'assistant', 'text': 'retained history' * 10000}]}, {'creator': 'fixture'})
    event = graph.put_node('Event', {'kind': 'operator_brain.chat_reply',
        'repo_root': str(repository)}, {'creator': 'fixture'})
    graph.put_edge(event.id, huge.id, 'derived_from')
    with patch('agentos.storage.brain_thread_reads._node', side_effect=AssertionError('decoded source body')):
        sources = thread_sources(graph, [event], lambda *_a, **_kw: True, lambda _p: True)
    assert sources[event.id][0].id == huge.id
    assert sources[event.id][0].payload == {'kind': None}
    from tests.support_brain import ScriptedTransport, proposal
    transport = ScriptedTransport(proposal('report_only', {'message': 'Native turn completed.'}))
    with patch.dict(service.transports, {'stub': transport}), patch.object(
            brain_autopilot, 'refresh_repository_view', return_value={}):
        result = brain.step()
    assert len(transport.calls) == 1 and result.get('status') == 'reported', result
    lifecycle = graph.put_node('Event', {'kind': 'operator_brain.goal_lifecycle', 'goal_id': intent.id,
        'brain_epoch': BRAIN_EPOCH, 'agent_role': 'operator', 'repo_root': str(repository), 'action': 'pause'},
        {'creator': brain.operator_actor})
    assert brain.standing_intent()['status'] == 'paused'
    kind, action_kind = 'operator_brain.authorization', 'operator_brain.action'
    decision = graph.put_node('Decision', {'kind': kind, 'standing_intent_id': intent.id,
        'repo_root': str(repository), 'brain_epoch': BRAIN_EPOCH, 'agent_role': 'operator', 'question': 'Fixture approval'},
        {'creator': brain.actor})
    options = dict(authorization_kind=kind, action_kind=action_kind, creator=brain.actor)
    assert graph.authorization_status(decision.id, **options)['status'] == 'pending'
    answer = graph.put_node('Answer', {'choice': 'withdrawn'}, {'creator': 'fixture'})
    graph.put_edge(answer.id, decision.id, 'answers')
    assert graph.authorization_status(decision.id, **options)['status'] == 'withdrawn'
    spoof = graph.put_node('Event', {'kind': action_kind, 'authorization_id': decision.id}, {'creator': 'untrusted'})
    assert graph.authorization_status(decision.id, **options)['status'] == 'withdrawn'
    action = graph.put_node('Event', {'kind': action_kind, 'authorization_id': decision.id,
        'repo_root': str(repository), 'brain_epoch': BRAIN_EPOCH, 'agent_role': 'operator'}, {'creator': brain.actor})
    with graph.transaction() as tx:
        for _ in range(1001):
            tx.put_node('Event', {'kind': 'fixture.noise'}, {'creator': 'fixture'})
    resolved = graph.authorization_status(decision.id, **options)
    assert resolved['status'] == 'executed' and resolved['action'].id == action.id
    assert graph.authorization_status(spoof.id, **options) is None
    assert graph.authorization_status(decision.id, **{**options, 'creator': 'wrong'}) is None
    assert [node.id for node in brain._decisions_bound_to_goal(intent.id, kinds=(kind,))] == [decision.id]
    assert not brain._decisions_bound_to_goal(None, kinds=(kind,))
    found = graph.events_with_kind_prefix(kind_prefix='operator_brain.goal_',
        payload_equals={'goal_id': intent.id}, creator=brain.actor, limit=1)
    assert [node.id for node in found] == [lifecycle.id]
    from agentos.graph import GraphError
    from tools.postgres_core_proof import rejected
    rejected(GraphError, lambda: graph.events_with_kind_prefix(kind_prefix=None))
    rejected(GraphError, lambda: graph.events_with_kind_prefix(kind_prefix='operator_brain.', payload_equals={'nested.key': 'x'}))
    assert not graph.events_with_kind_prefix(kind_prefix='operator_brain.', payload_equals={'missing': None})
    entries = thread_view(graph, str(repository), limit=100, brain_epoch=BRAIN_EPOCH, agent_role='operator')
    assert intent.id in {entry['id'] for entry in entries}, entries
    assert decision.id in {entry['id'] for entry in entries}, entries
    from agentos import brain_trust
    from tests.test_brain_trust import BrainTrustLedgerTest
    fixture = BrainTrustLedgerTest()
    fixture.graph, fixture.identity, fixture.repo = graph, str(repository), repository
    fixture.test_authorization_binds_exact_action_world_and_trust_evidence()
    before = brain_trust.trust_snapshot(graph, str(repository), 'retry')
    assert not before['graduated'], before
    for _ in range(3):
        fixture.authorized_outcome()
    trusted = brain_trust.trust_snapshot(graph, str(repository), 'retry')
    assert trusted['graduated'] and trusted['consecutive_ratifications'] == 3, trusted
    fixture.authorized_outcome(choice='reject')
    assert not brain_trust.trust_snapshot(graph, str(repository), 'retry')['graduated']
    from agentos.storage.identity import IdentityAdmin
    from agentos.storage.project_graph import ProjectGraph
    catalog = IdentityAdmin(admin)
    private = catalog.project(graph.scope.workspace, 'separate Brain fixture project')
    catalog.membership(graph.scope.workspace, private, graph.scope.principal, 'owner')
    other = ProjectGraph(graph.database, graph.scope, private)
    foreign = other.put_node('Decision', {'kind': kind}, {'creator': brain.actor})
    assert graph.authorization_status(foreign.id, **options) is None
    assert not other.events_with_kind_prefix(kind_prefix='operator_brain.', limit=1)
    from unittest.mock import patch
    from agentos.server import BrainRuntime
    from agentos.brain_driver import BrainDriver
    with patch.object(BrainRuntime, '_configuration', return_value=(True, 'monitor', 'stub', '', '', '', '', 1)), \
            patch.object(BrainDriver, 'start'), patch.object(BrainDriver, 'wake_up'):
        runtime = BrainRuntime(service, jobs, repository)
        try:
            status = runtime.status()
            assert status['enabled'], status
            for role in ('assistant', 'operator'):
                assert not status['roles'][role].get('error'), status
            thread = runtime.thread()
            assert thread['enabled'] and not thread['previous']['error'], thread
            assert all(not thread['roles'][role]['error'] for role in ('assistant', 'operator')), thread
        finally:
            runtime.close()
