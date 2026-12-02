"""Native Operator board reads retain all active rows across scoped pages."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
import json
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.service import MissionService, OPERATOR_BOARD_STATES
from agentos.storage.database import Database, Scope
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.workflow import creation_body, record_creation
from agentos.workflow import WorkflowCommand
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, proof_cli


def _note(payload):
    print(json.dumps(payload, sort_keys=True), flush=True)


def _active_rows(service):
    root = str(Path(service.state_root).resolve())
    return service._operator_board_rows(
        service._operator_repository_roots(root), OPERATOR_BOARD_STATES)


def _lineage_failure(fail_at):
    """Fail the first lineage read, or the node read after that read succeeds."""
    from agentos.storage import idea_claim_facts
    from agentos.storage.database import StorageError
    original = idea_claim_facts.complete_rows
    seen = {'n': 0}

    def wrapped(conn, query, parameters=()):
        if 'WITH RECURSIVE connected' in str(query) or seen['n']:
            seen['n'] += 1
            if seen['n'] == fail_at:
                raise StorageError('lineage unavailable' if fail_at == 1 else 'lineage partial')
        return original(conn, query, parameters)

    return patch.object(idea_claim_facts, 'complete_rows', wrapped)


DEADLINE_SECONDS = 1400


def latency_proof(database, admin, scope, reader, project, private):
    """Real legacy comparison once per history size. Repaired reads run twice.

    The supplied master-consolidation log is a partial run that exited 1 when
    the 600-second fixture deadline fired. Those timings are not imported.
    PostgreSQL cache temperature is not claimed. Application-cache preparation
    is labeled separately. Fixture setup is outside the operation timers and
    inside the proof's deadline.

    The deadline only stops a hung proof; the claims are statement counts. It
    sits under the gate's 1,500 s budget for this proof. At 600 s it fired on
    every Fly gate run since 2026-11-24 (about 605 s each): the legacy
    reference alone takes 83 of the 116 s on a Mac and several times that on a
    gate Machine, so every change that selected this proof was refused.
    """
    from psycopg.errors import InsufficientPrivilege
    from agentos.idea_queue import IdeaQueue
    from agentos.storage.database import StorageError
    from agentos.storage.identity import IdentityAdmin
    from agentos.storage.idea_queue_reads import FailureOrigins
    from agentos.storage.read_budget import read_budget, ReadBudgetExceeded
    from tests.test_operator_board_latency import (
        deadline, populate, extend_history, measure, fixture_repository, graph_fingerprint,
        affected_mission_ids, reference_settled, row_snapshot,
    )

    host = IdentityAdmin(admin).host(scope.workspace, 'board-latency-fixture')
    with TemporaryDirectory() as directory, deadline(DEADLINE_SECONDS):
        root = Path(directory).resolve()
        with mission_services(database, scope, reader, project, host, root) as (service, _reader):
            graph = service.graph
            repo = fixture_repository(service)
            _note({'phase': 'fixture_setup', 'included_in_operation_timings': False,
                'postgresql_cache_cold_claimed': False,
                'partial_artifact': 'master-consolidation-20261001/latency-native-proof.log',
                'partial_artifact_imported': False,
                'partial_artifact_status': 'incomplete qualification, exit 1 at the 600s fixture deadline'})
            started = time.perf_counter()
            print('Creating disposable board history: 256 failures, 64 revisions each', flush=True)
            ideas, chains, failed = populate(graph, repo)
            # Fresh tables have no statistics, so the first legacy read planned
            # badly: 59 s at 64 revisions against 18 s at 128 (2026-11-27, Mac).
            # Statistics change plans and times only; the claims are statement
            # counts, which stay the same (102,656 and 200,960 legacy, 2,568 repaired).
            admin.execute('ANALYZE')
            _note({'phase': 'fixture_setup_complete', 'revisions': 64,
                'seconds': round(time.perf_counter() - started, 3),
                'included_in_operation_timings': False, 'postgresql_cache_cold_claimed': False})
            measurements = []
            for size in (64, 128):
                if size == 128:
                    print('Doubling disposable Conversation history to 128 revisions', flush=True)
                    started = time.perf_counter()
                    extend_history(graph, chains, failed, 64, 128)
                    admin.execute('ANALYZE')
                    _note({'phase': 'fixture_extend_complete', 'revisions': 128,
                        'seconds': round(time.perf_counter() - started, 3),
                        'included_in_operation_timings': False})
                fingerprint = graph_fingerprint(graph)
                baseline_label = f'postgres-{size}-baseline'
                expected, baseline = measure(service, baseline_label, reference=True)
                _note({'label': baseline_label, 'comparison': 'executed', 'reused_measurement': None,
                    'application_cache': 'not-prepared', 'postgresql_cache_cold_claimed': False,
                    'fingerprint_identity': baseline_label})
                rows = _active_rows(service)
                snapshots = {row['mission_id']: row_snapshot(row) for row in rows}
                assert {row['mission_id'] for row in expected['missions']} == {node.id for node in failed}
                assert baseline['legacy_traversal']['revisions'] == 256 * size
                service._repository_identity_cache.clear()
                _note({'label': f'postgres-{size}-repaired-initial', 'comparison': 'executed',
                    'reused_measurement': None,
                    'application_cache': 'repository-identity-cache-cleared',
                    'postgresql_cache_cold_claimed': False})
                actual, repaired = measure(service, f'postgres-{size}-repaired-initial')
                assert actual == expected
                assert repaired['legacy_traversal']['revisions'] == 256 * size
                assert repaired['failed_resolution']['statements'] < baseline['failed_resolution']['statements'] * .2
                measurements.append(repaired['failed_resolution']['statements'])
                observed = graph_fingerprint(graph)
                if observed != fingerprint:
                    raise AssertionError('repeated read inputs changed before reuse')
                repeat_label = f'postgres-{size}-repaired-repeat'
                _note({'label': repeat_label, 'comparison': 'reused',
                    'reused_measurement': baseline_label,
                    'original_measurement_identity': baseline_label,
                    'fingerprint_unchanged': True,
                    'application_cache': 'warm-from-prior-repaired-read',
                    'postgresql_cache_cold_claimed': False})
                repeated, repaired_repeat = measure(service, repeat_label)
                assert repeated == expected
                assert repaired_repeat['legacy_traversal']['revisions'] == 256 * size
                assert repaired_repeat['failed_resolution']['statements'] < baseline['failed_resolution']['statements'] * .2
                measurements.append(repaired_repeat['failed_resolution']['statements'])
            # Server cursor fetch pages may grow with bytes; SQL executions do not
            # return to one lineage statement per Conversation revision.
            assert measurements[2] <= measurements[0] + 10, measurements
            for fail_at in (1, 2):
                with _lineage_failure(fail_at):
                    rejected(StorageError, lambda: service.operator_board(repo_root=str(root)))
            denied = ProjectGraph(database, Scope(scope.workspace, reader), private)
            rejected(InsufficientPrivilege, lambda: FailureOrigins(denied, [failed[0]]))
            foreign = ProjectGraph(database, Scope(uuid4(), scope.principal), project)
            rejected(InsufficientPrivilege, lambda: FailureOrigins(foreign, [failed[0]]))
            with read_budget(.000001):
                rejected(ReadBudgetExceeded, lambda: service.operator_board(repo_root=str(root)))
            evidence = service.idea_queue._settle_requeue(failed[0].id, ideas[0], 'fixture failure')
            head = graph.require(evidence['requeued_id'])
            planning = graph.put_node('Idea', {**dict(head.payload), 'status': 'planning'}, {'creator': 'fixture'})
            graph.put_edge(planning.id, head.id, 'supersedes')
            changed = graph_fingerprint(graph)
            assert changed != fingerprint
            mission_ids = [node.id for node in failed]
            affected, proposers = affected_mission_ids(graph, mission_ids, failed[0].id)
            assert len(affected) == 64, sorted(affected)
            settlement_label = 'postgres-128-post-settlement-affected-legacy'

            def reference(queue, active, *, prior, label, measurement):
                settled, report = reference_settled(queue, active, affected=affected,
                    snapshots=snapshots, prior_settled=prior, proposers=proposers,
                    reused_from=label, measurement=measurement)
                _note(report)
                reference.settled = settled
                return settled

            reference.settled = set()
            with patch.object(IdeaQueue, 'settled_failures',
                    lambda queue, active: reference(queue, active, prior=set(),
                        label='postgres-128-baseline', measurement=settlement_label)):
                expected = service.operator_board(repo_root=str(root))
            actual = service.operator_board(repo_root=str(root))
            assert actual == expected
            assert len(actual['missions']) == 255
            assert failed[0].id not in {row['mission_id'] for row in actual['missions']}
            from agentos.intent_trace import resolve_origin_idea
            assert resolve_origin_idea(graph, failed[0]).id == ideas[0].id
            assert resolve_origin_idea(graph, failed[1]).id == ideas[1].id
            assert service.idea_queue.failure_settled(service._mission_row(failed[0].id))
            assert not service.idea_queue.failure_settled(service._mission_row(failed[4].id))
            prior_settled = set(reference.settled)
            row = service._mission_row(failed[0].id)
            with graph.transaction() as tx:
                tx.apply_workflow(WorkflowCommand(failed[0].id, 'CANCELLED', 'cancel',
                    expected_version=row['workflow_version'], detail={'superseded_by': failed[1].id}))
            cancelled = service._mission_row(failed[0].id)
            assert cancelled['state'] == 'CANCELLED'
            assert service.idea_queue.failure_settled(cancelled) is False
            assert service._mission_settlement.superseded_by(failed[0].id) == failed[1].id
            # The idea family did not change again. Unchanged sibling rows reuse the
            # post-settlement evaluation. The cancelled row is not an active failure.
            closure_affected = set()

            def closure_reference(queue, active):
                settled, report = reference_settled(queue, active, affected=closure_affected,
                    snapshots=snapshots, prior_settled=prior_settled, proposers=proposers,
                    reused_from=settlement_label,
                    measurement='postgres-128-post-cancel-board')
                report['comparison'] = 'reused-post-settlement-where-unchanged'
                _note(report)
                return settled

            with patch.object(IdeaQueue, 'settled_failures', closure_reference):
                expected = service.operator_board(repo_root=str(root))
            actual = service.operator_board(repo_root=str(root))
            assert actual == expected
            closed = next(row for row in actual['recent_history'] if row['mission_id'] == failed[0].id)
            assert closed['displayed_state'] == 'SUPERSEDED' and closed['superseded_by'] == failed[1].id
    return dict(large_legacy_board_parity=True, lineage_statement_reduction_over_80_percent=True,
        doubled_history_batched=True, fresh_settlement_and_closure=True,
        partial_visibility_and_read_timeout_rejected=True, postgresql_cache_cold_claimed=False,
        partial_artifact_imported=False)


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with native_fixture(binaries) as (dsn, admin):
        scope, reader, project, private = scoped_identity(admin, 'operator board pages')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        graph = ProjectGraph(database, scope, project)
        try:
            with graph.transaction() as tx:
                for number in range(1005):
                    identity = f'board-{number:04d}'
                    tx.put_node('Mission', {'goal': identity, 'repository': {'root': '/fixture/repo'}},
                        {'creator': 'fixture'}, node_id=identity)
                    record_creation(tx.conn, tx.scope, tx.project, creation_body(tx.project, identity, identity,
                        {'conversation_id': None, 'decision_id': None}))
                tx.apply_workflow(WorkflowCommand('board-0000', 'APPROVED', 'approve', expected_version=0))
                tx.apply_workflow(WorkflowCommand('board-0001', 'CANCELLED', 'cancel', expected_version=0))
                tx.put_node('Mission', {'goal': 'other repo', 'repository': {'root': '/fixture/other'}},
                    {'creator': 'fixture'}, node_id='other-repo')
                record_creation(tx.conn, tx.scope, tx.project, creation_body(tx.project, 'other-repo', 'other repo',
                    {'conversation_id': None, 'decision_id': None}))
            other = ProjectGraph(database, scope, private)
            with other.transaction() as tx:
                tx.put_node('Mission', {'goal': 'private', 'repository': {'root': '/fixture/repo'}},
                    {'creator': 'fixture'}, node_id='private')
                record_creation(tx.conn, tx.scope, tx.project, creation_body(tx.project, 'private', 'private',
                    {'conversation_id': None, 'decision_id': None}))
            # Equal timestamps require the ID tie-breaker across page boundaries.
            admin.execute("UPDATE agentos.missions SET updated_at='2026-09-10T00:00:00Z' WHERE workspace_id=%s",
                (scope.workspace,))
            def rows(target, states=OPERATOR_BOARD_STATES, limit=None):
                return MissionService._operator_board_rows(SimpleNamespace(graph=target),
                    ['/fixture/repo'], states, limit=limit)
            active = rows(graph)
            assert [row['mission_id'] for row in active] == [f'board-{number:04d}' for number in reversed(range(1005)) if number != 1]
            assert {row['state'] for row in active} == {'SPEC_READY', 'APPROVED'}
            assert [row['mission_id'] for row in rows(graph, ('CANCELLED',), limit=20)] == ['board-0001']
            reading = ProjectGraph(database, Scope(scope.workspace, reader), project)
            assert rows(reading) == active
            rejected(psycopg.errors.InsufficientPrivilege, lambda: rows(
                ProjectGraph(database, Scope(scope.workspace, reader), private)))
            assert rows(graph, limit=20) == active[:20]
            latency = latency_proof(database, admin, scope, reader, project, private)
        finally:
            database.close()
    return dict(**latency, full_active_page_coverage=True, state_and_repository_scoped=True,
        deterministic_tied_timestamp_pagination=True, history_limit_preserved=True,
        unauthorized_project_denied=True, production_connected=False, providers_invoked=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
