"""Cold effect comparison rejects mutable-row drift without running callbacks."""

from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage import recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.effects import EffectStore
from agentos.storage.workflow import WorkflowStore
from tests.support import wait_until
from tools.postgres_core_proof import rejected
from tools.postgres_effect_restore_proof import create_effect, effect_rows
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli


def drift_checks(admin, workspace, blobs, original, private, other_mission):
    from psycopg import sql
    from psycopg.rows import dict_row

    identity = original['id']
    changes = {'project_id': private, 'mission_id': other_mission, 'ordinal': 91, 'effect': 'different_effect',
        'state': 'pending', 'claim_token': uuid4(), 'lease_until': original['lease_until'] + timedelta(seconds=1),
        'attempts': original['attempts'] + 1, 'receipt_id': 'different-receipt', 'version': original['version'] + 1,
        'source_position': admin.execute('SELECT min(position) FROM agentos.journal WHERE workspace_id=%s', (workspace,)).fetchone()[0]}
    for field, value in changes.items():
        query = sql.SQL('UPDATE agentos.effects SET {}=%s WHERE workspace_id=%s AND id=%s').format(sql.Identifier(field))
        try:
            admin.execute(query, (value, workspace, identity))
            report = recovery.verify(admin, workspace, blobs)
            assert not report['healthy'] and str(identity) in report['effects']['mismatched_rows'], field
            assert report['journal']['healthy'] and report['graph']['healthy'], field
        finally:
            admin.execute(query, (original[field], workspace, identity))
    with admin.cursor(row_factory=dict_row) as cursor:
        retained = cursor.execute('SELECT * FROM agentos.effects WHERE workspace_id=%s AND id=%s', (workspace, identity)).fetchone()
    admin.execute('DELETE FROM agentos.effects WHERE workspace_id=%s AND id=%s', (workspace, identity))
    try:
        assert not recovery.verify(admin, workspace, blobs)['healthy']
    finally:
        admin.execute(sql.SQL('INSERT INTO agentos.effects ({}) VALUES ({})').format(
            sql.SQL(',').join(map(sql.Identifier, retained)), sql.SQL(',').join(sql.Placeholder() for _ in retained)), list(retained.values()))
    extra = uuid4()
    admin.execute("INSERT INTO agentos.effects(workspace_id,id,project_id,mission_id,source_position,ordinal,effect) "
        "VALUES(%s,%s,%s,%s,%s,92,'extra')", (workspace, extra, retained['project_id'], retained['mission_id'], retained['source_position']))
    try:
        report = recovery.verify(admin, workspace, blobs)
        assert not report['healthy'] and str(extra) in report['effects']['mismatched_rows']
    finally:
        admin.execute('DELETE FROM agentos.effects WHERE workspace_id=%s AND id=%s', (workspace, extra))


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix='aos-effect-history-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, _, project, private = scoped_identity(admin, 'native effect history')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        blobs = BlobStore(root / 'blobs')
        try:
            workflows, effects = WorkflowStore(database), EffectStore(database)
            events = {state: create_effect(workflows, scope, project, state)
                      for state in ('delivered', 'interrupted', 'expired', 'claimed', 'pending')}
            create_effect(workflows, scope, private, 'other-project')
            rows = {}
            for state in ('delivered', 'interrupted', 'expired', 'claimed'):
                rows[state] = effects.claim(scope, project, lease_seconds=1 if state == 'expired' else 60,
                    transition_event_id=events[state]['event_id'])
            delivered = rows['delivered']
            for _ in range(2):
                effects.renew(scope, project, delivered['id'], delivered['claim_token'])
            assert effect_rows(database, scope, project)['delivered']['version'] == delivered['version']
            receipt = effects.delivered(scope, project, delivered['id'], delivered['claim_token'], 'delivery-receipt', {'fixture': 'done'})
            assert receipt.payload['claim_version'] == delivered['version']
            interrupted = rows['interrupted']
            effects.interrupted(scope, project, interrupted['id'], interrupted['claim_token'], 'failure-receipt', {'error': 'uncertain'})
            assert wait_until(lambda: rows['expired']['id'] in {row['id'] for row in effects.unresolved(scope, project)}, timeout=5)
            effects.claim(scope, project, transition_event_id='not-a-transition')
            report = recovery.verify(admin, scope.workspace, blobs)
            assert report['healthy'] and report['effects']['native_rows'] == 6 and report['effects']['imported_rows'] == 0
            current = effect_rows(database, scope, project)['delivered']
            drift_checks(admin, scope.workspace, blobs, current, private, 'pending')
            assert recovery.verify(admin, scope.workspace, blobs) == report
            # Renewal and its journal fact must commit or roll back together.
            held = rows['claimed']
            try:
                with database.transaction(scope):
                    effects.renew(scope, project, held['id'], held['claim_token'])
                    raise RuntimeError('rollback renewal')
            except RuntimeError:
                pass
            assert recovery.verify(admin, scope.workspace, blobs) == report
            with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, _):
                restored_db = Database(make_conninfo(restored.info.dsn, user='aos_runtime'))
                try:
                    assert recovery.fence_project(restored_db, scope, project, reason='cold restore')['effects'] == 2
                    assert recovery.verify(restored, scope.workspace, blobs)['healthy']
                    rejected(StorageError, lambda: EffectStore(restored_db).renew(scope, project, held['id'], held['claim_token']))
                finally:
                    restored_db.close()
            return {'healthy': True, 'native_effect_rows_compared': 6, 'mutable_columns_checked': 11,
                    'missing_and_extra_rows_detected': True, 'lease_versions_preserved': True,
                    'renewal_rollback_atomic': True, 'cold_restore_and_fence_verified': True, 'callbacks_run': False}
        finally:
            database.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
