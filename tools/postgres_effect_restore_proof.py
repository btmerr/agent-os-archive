"""A pending effect in an old backup must not dispatch after recovery fencing."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage import recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.effect_queue import PostgresEffectQueue
from agentos.storage.effects import EffectStore
from agentos.storage.native_backup import database_command
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand, WorkflowError
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, disposable_postgres, proof_cli


def effect_rows(database, scope, project):
    with database.transaction(scope) as conn:
        return {row['mission_id']: dict(row) for row in conn.execute('SELECT * FROM effects '
            'WHERE workspace_id=%s AND project_id=%s ORDER BY mission_id', (scope.workspace, project))}


def create_effect(workflows, scope, project, name):
    workflows.create(scope, project, mission_id=name, goal=name, key=name)
    with patch('agentos.storage.workflow.effect_intents', return_value=('fixture_effect',)):
        return workflows.apply(scope, project, WorkflowCommand(name, 'APPROVED', 'approve', expected_version=0), key=name + '-approved')


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix='aos-effect-restore-') as temporary, native_fixture(binaries) as (dsn, admin):
        root = Path(temporary)
        scope, reader, project, private = scoped_identity(admin, 'restore pending effect')
        source = Database(make_conninfo(dsn, user='aos_runtime'))
        blobs = BlobStore(root / 'blobs')
        calls = []
        try:
            workflows, effects = WorkflowStore(source), EffectStore(source)
            transitions = {state: create_effect(workflows, scope, project, state)
                           for state in ('delivered', 'ambiguous', 'claimed', 'pending')}
            create_effect(workflows, scope, private, 'other-project')
            claims = {}
            for state in ('delivered', 'ambiguous', 'claimed'):
                claims[state] = effects.claim(scope, project, transition_event_id=transitions[state]['event_id'])
            for state, settle in (('delivered', effects.delivered), ('ambiguous', effects.interrupted)):
                row = claims[state]
                settle(scope, project, row['id'], row['claim_token'], 'receipt-' + state, {'fixture': state})
            original = effect_rows(source, scope, project)
            history = admin.execute('SELECT position,body,hash FROM agentos.journal WHERE workspace_id=%s ORDER BY position',
                                    (scope.workspace,)).fetchall()
            before = recovery.verify(admin, scope.workspace, blobs)
            assert before['healthy']
            backup = root / 'before-dispatch.dump'
            database_command(binaries / 'pg_dump', dsn, ['--format=custom', '--file', backup])
            # This stands for a provider-side action after the snapshot. Only a
            # local list is touched; no actual provider, process, or network action runs.
            completed = effects.claim(scope, project, transition_event_id=transitions['pending']['event_id'])
            calls.append('original effect executed')
            effects.delivered(scope, project, completed['id'], completed['claim_token'], 'receipt-after-backup', {'fixture': 'executed'})
            with disposable_postgres(binaries) as target, psycopg.connect(target, autocommit=True) as restored:
                restored.execute('CREATE ROLE aos_runtime LOGIN NOSUPERUSER NOBYPASSRLS')
                database_command(binaries / 'pg_restore', target, ['--exit-on-error', backup])
                assert recovery.verify(restored, scope.workspace, blobs) == before
                database = Database(make_conninfo(target, user='aos_runtime'))
                try:
                    assert effect_rows(database, scope, project) == original
                    other = effect_rows(database, scope, private)
                    rejected(psycopg.errors.InsufficientPrivilege, lambda: recovery.fence_project(database,
                        Scope(scope.workspace, reader), project, reason='reader cannot fence'))
                    # A failed recovery transaction may not leave a partially fenced set.
                    try:
                        with database.transaction(scope):
                            recovery.fence_project(database, scope, project, reason='rollback fixture')
                            raise RuntimeError('rollback fixture')
                    except RuntimeError as exc:
                        assert str(exc) == 'rollback fixture'
                    assert effect_rows(database, scope, project) == original
                    fenced = recovery.fence_project(database, scope, project, reason='restore after source dispatch')
                    assert fenced['effects'] == 2 and not fenced['external_outcomes_reconciled']
                    rows = effect_rows(database, scope, project)
                    for state in ('pending', 'claimed'):
                        assert rows[state]['state'] == 'ambiguous' and rows[state]['claim_token'] is None
                        assert rows[state]['version'] == original[state]['version'] + 1
                        for key in ('attempts', 'receipt_id', 'source_position', 'effect'):
                            assert rows[state][key] == original[state][key]
                    assert rows['delivered'] == original['delivered'] and rows['ambiguous'] == original['ambiguous']
                    assert effect_rows(database, scope, private) == other
                    retained = restored.execute('SELECT position,body,hash FROM agentos.journal WHERE workspace_id=%s '
                        'AND position<=%s ORDER BY position', (scope.workspace, history[-1][0])).fetchall()
                    assert retained == history
                    facts = restored.execute("SELECT body FROM agentos.journal WHERE workspace_id=%s AND kind='effect.ambiguous' "
                        'AND position>%s ORDER BY position', (scope.workspace, history[-1][0])).fetchall()
                    assert {json.loads(bytes(row[0]))['payload']['prior_state'] for row in facts} == {'pending', 'claimed'}
                    queue = PostgresEffectQueue(database, scope, project, owner='restored fixture',
                        execute_effect=lambda effect, row, event: calls.append(row['mission_id']) or {}, on_effect_delivered=lambda *args: None,
                        on_effect_failed=lambda *args: None, error_type=WorkflowError)
                    assert queue.drive() == [] and calls == ['original effect executed']
                    stale = claims['claimed']
                    rejected(StorageError, lambda: EffectStore(database).delivered(scope, project, stale['id'],
                        stale['claim_token'], 'late-receipt', {'fixture': 'late worker'}))
                    assert recovery.fence_project(database, scope, project, reason='repeated recovery')['effects'] == 0
                    create_effect(WorkflowStore(database), scope, project, 'new-work')
                    assert len(queue.drive()) == 1 and calls == ['original effect executed', 'new-work']
                    assert recovery.verify(restored, scope.workspace, blobs)['healthy']
                finally:
                    database.close()
        finally:
            source.close()
    return dict(schema='agentos.effect-restore-proof.v1', snapshot_before_source_dispatch=True,
        restored_pending_and_claimed_fenced=True, no_duplicate_effect=True, original_history_retained=True,
        receipts_and_attempts_preserved=True, rollback_atomic=True, project_and_role_scoped=True,
        stale_worker_rejected=True, new_work_after_recovery_dispatches=True, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
