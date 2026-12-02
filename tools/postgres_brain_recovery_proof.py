"""Disposable native Brain authority and Event anchors; no providers run."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos import brain_trust, event_anchors
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from tests import test_event_anchors as anchors
from tests.test_brain_trust import BrainTrustLedgerTest
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def authority(graph):
    options = dict(authorization_kind='operator_brain.authorization',
                   action_kind='operator_brain.action', creator='brain')
    decision = graph.put_node('Decision', {'kind': options['authorization_kind']}, {'creator': 'brain'})
    with graph.transaction():
        assert graph.authorization_status(decision.id, **options)['status'] == 'pending'
        answer = graph.put_node('Answer', {'choice': 'withdrawn'}, {'creator': 'owner'})
        graph.put_edge(answer.id, decision.id, 'answers')
        assert graph.authorization_status(decision.id, **options)['status'] == 'withdrawn'
        graph.put_node('Event', {'kind': options['action_kind'], 'authorization_id': decision.id}, {'creator': 'spoof'})
        assert graph.authorization_status(decision.id, **options)['status'] == 'withdrawn'
        action = graph.put_node('Event', {'kind': options['action_kind'], 'authorization_id': decision.id}, {'creator': 'brain'})
        assert graph.authorization_status(decision.id, **options)['action'].id == action.id
        assert graph.authorization_status(decision.id, **{**options, 'creator': 'wrong'}) is None
    fixture = BrainTrustLedgerTest()
    fixture.graph, fixture.identity, fixture.repo = graph, '/fixture', Path('/fixture')
    with graph.transaction():
        for _ in range(3):
            fixture.authorized_outcome()
        assert brain_trust.trust_snapshot(graph, '/fixture', 'retry')['graduated']
        fixture.authorized_outcome(choice='reject')
        assert not brain_trust.trust_snapshot(graph, '/fixture', 'retry')['graduated']
    try:
        with graph.transaction():
            rolled_back = graph.put_node('Decision', {'kind': options['authorization_kind']}, {'creator': 'brain'})
            assert graph.authorization_status(rolled_back.id, **options)['status'] == 'pending'
            raise RuntimeError('fixture rollback')
    except RuntimeError:
        pass
    assert graph.authorization_status(rolled_back.id, **options) is None
    return decision, options


def result_checks(graph):
    values = ['nested-id', 'other', '123', '1', '{"a":"nested-id"}']
    from tempfile import TemporaryDirectory
    from agentos.graph import Graph
    from agentos.storage.report_snapshot import export_snapshot
    for result in ({'a': ['nested-id', {'b': 123}]}, 'other', True, {'a': 'nested-id'}):
        graph.put_node('Event', {'kind': 'fixture.result', 'action': 'plan', 'result': result}, {'creator': 'fixture'})
    graph.put_node('Event', {'kind': 'fixture.other', 'result': 'nested-id'}, {'creator': 'fixture'})
    with graph.transaction() as tx:
        for _ in range(1001):
            tx.put_node('Event', {'kind': 'fixture.result', 'result': 'unrelated'}, {'creator': 'fixture'})
    with TemporaryDirectory(prefix='aos-result-') as directory:
        # The same rows, read through the SQLite graph reader, set the expected matches.
        export_snapshot(None, Path(directory) / 'graph.sqlite3', graph=graph)
        legacy = Graph.open_readonly(Path(directory) / 'graph.sqlite3')
        try:
            for value in values:
                filters = dict(kind='fixture.result', action='plan', result_contains=value, newest_first=False, limit=100)
                assert [n.payload for n in graph.events_matching(**filters)] == [n.payload for n in legacy.events_matching(**filters)]
            assert len(graph.events_matching(kind='fixture.result', result_contains='nested-id', limit=1)) == 1
        finally:
            legacy.close()


def grant_filter_checks(graph):
    from agentos import brain_delegation
    with graph.transaction() as tx:
        valid = tx.put_node('Decision', {'kind': brain_delegation.KIND,
            'repository_identity': '/fixture', 'goal_id': 'current'}, {'creator': 'brain'})
        for _ in range(10001):
            tx.put_node('Decision', {'kind': brain_delegation.KIND,
                'repository_identity': '/other', 'goal_id': 'unrelated'}, {'creator': 'brain'})
    lookup = brain_delegation._grant_decisions
    assert [node.id for node in lookup(graph, actor='brain', repository_identity='/fixture')] == [valid.id]
    assert [node.id for node in lookup(graph, actor='brain', goal_id='current')] == [valid.id]
    assert not list(lookup(graph, actor='wrong', repository_identity='/fixture'))
    complete = list(lookup(graph))
    assert len(complete) == 10002 and valid.id in {node.id for node in complete}


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo
    with native_fixture(binaries) as (dsn, admin):
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        suite = unittest.TestSuite()
        for cls in (anchors.BatchShapeTest, anchors.VerifyTest, anchors.IdempotencyTest,
                    anchors.BoundedCycleTest, anchors.AppendOnlyDisciplineTest):
            for name in unittest.defaultTestLoader.getTestCaseNames(cls):
                if name != 'test_verify_fails_on_a_tampered_event':
                    suite.addTest(cls(name))
        try:
            # The anchor cases build their own native graph through NativeGraphCase.
            assert unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()
            from tests import test_brain_trust as grants
            grant_cases = ('test_batch_processes_matching_pending_within_capacity_deterministically',
                'test_concurrent_reconciliation_respects_the_same_limit',
                'test_reopen_reconstructs_remaining_capacity_and_duplicate_actions',
                'test_owner_can_reverse_an_already_auto_ratified_action',
                'test_reversal_of_auto_ratified_action_survives_restart',
                'test_unauthorized_reversal_of_auto_ratified_action_is_rejected',
                'test_preparing_candidate_evidence_does_not_write_from_a_read_snapshot',
                'test_historical_use_survives_current_contract_and_binding_version_changes',
                'test_context_changes_and_restoration_replay_without_an_invalidation_event',
                'test_publication_order_catches_a_preallocated_policy_id',
                'test_changed_then_restored_offer_context_refuses_new_consent',
                'check_native_late_authority_links_cannot_repair_an_earlier_use',
                'test_runtime_and_audit_reject_use_before_consent_and_at_expiry',
                'test_deadline_crossed_while_recording_rolls_back_the_use',
                'test_authority_dimensions_come_from_actual_candidate_sources')
            native_grants = unittest.TestSuite()
            for name in grant_cases:
                case = grants.RatificationGrantTest(name)
                case.native_admin = admin
                native_grants.addTest(case)
            # The grant cases build their own native graph through NativeGraphCase.
            assert unittest.TextTestRunner(verbosity=2).run(native_grants).wasSuccessful()
            scope, reader, project, private = scoped_identity(admin, 'Brain atomic authority')
            graph = ProjectGraph(database, scope, project)
            decision, options = authority(graph)
            result_checks(graph)
            grant_filter_checks(graph)
            hidden = ProjectGraph(database, scope, private)
            reading = ProjectGraph(database, Scope(scope.workspace, reader), project)
            assert hidden.authorization_status(decision.id, **options) is None
            assert not hidden.events_matching(kind='fixture.result', result_contains='nested-id')
            assert reading.authorization_status(decision.id, **options)['status'] == 'executed'
            rejected(psycopg.errors.InsufficientPrivilege, lambda: event_anchors.run_cycle(reading))
            with ThreadPoolExecutor(max_workers=4) as pool:
                batches = list(pool.map(lambda _: event_anchors.run_cycle(graph, batch_size=3, max_batches=100), range(4)))
            receipts = [node for batch in batches for node in batch]
            assert len({node.payload['first_ulid'] for node in receipts}) == len(receipts)
            assert all(event_anchors.verify_anchor(graph, node) for node in receipts)
            from dataclasses import replace
            wrong_root = replace(receipts[0], payload={**receipts[0].payload, 'merkle_root': '0' * 64})
            assert not event_anchors.verify_anchor(graph, wrong_root)
            assert not event_anchors.verify_anchor(hidden, receipts[0])
            assert not event_anchors.next_batch(graph)
            assert not event_anchors.next_batch(hidden)
            rejected(StorageError, lambda: event_anchors.next_batch(graph, batch_size=10002))
            IdentityAdmin(admin).revoke(scope.workspace, reader)
            rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.authorization_status(decision.id, **options))
            rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.events_matching(kind='fixture.result', result_contains='nested-id'))
            print('GREEN native atomic Brain authority, trust, result matching and concurrent Event anchors')
        finally:
            database.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
