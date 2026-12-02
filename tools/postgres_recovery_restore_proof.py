#!/usr/bin/env python3
"""Disposable PostgreSQL 18 export -> seed plus delta assembly -> real CLI restore -> explicit activation proof."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage import checkpoint_delta, recovery_checkpoint, recovery_restore, projections
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.graph import GraphStore
from agentos.storage.identity import IdentityAdmin
from agentos.storage.repository_recovery import git
from agentos.storage.workflow import WorkflowStore
from tools.postgres_backup_proof import private
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli, disposable_postgres


def recover(arguments, environment, *, error=None):
    result = subprocess.run([sys.executable, '-m', 'agentos', 'recover', *map(str, arguments)],
        cwd=ROOT, env=environment, capture_output=True, text=True, timeout=180)
    report = json.loads(result.stdout)
    if error is None:
        assert result.returncode == 0 and report['ok'], (result.stdout, result.stderr)
    else:
        assert result.returncode != 0 and error in report['error'], (result.stdout, result.stderr)
    return report


def repository(root, state):
    checkout = root / 'source-repository'
    checkout.mkdir(mode=0o700)
    git(checkout, ['init'])
    private(checkout / 'history.txt', 'committed history\n')
    # Every agent-os-v1 checkout tracks CLAUDE.md as a link to its sibling
    # AGENTS.md; the restore must bring that link back, not refuse it.
    private(checkout / 'AGENTS.md', 'agent instructions\n')
    (checkout / 'CLAUDE.md').symlink_to('AGENTS.md')
    git(checkout, ['add', 'history.txt', 'AGENTS.md', 'CLAUDE.md'])
    git(checkout, ['-c', 'user.name=Restore proof', '-c', 'user.email=proof@example.invalid',
                   '-c', 'commit.gpgsign=false', 'commit', '-m', 'synthetic history'])
    head = git(checkout, ['rev-parse', 'HEAD']).decode().strip()
    private(checkout / 'history.txt', 'staged history\n')
    git(checkout, ['add', 'history.txt'])
    private(checkout / 'history.txt', 'working history\n')
    private(checkout / 'untracked.txt', 'untracked inventory\n')
    private(state / 'repositories.json', json.dumps({'version': 1, 'repositories': {
        'github.com/fixture/recovery': {'slug': 'fixture/recovery', 'root': str(checkout),
            'source': 'github', 'status': 'linked'}}}))
    return head


def fixture(root, binaries, dsn, admin):
    from psycopg.conninfo import make_conninfo
    scope, _, project, _ = scoped_identity(admin, 'local restore proof')
    host = IdentityAdmin(admin).host(scope.workspace, 'local fixture')
    state = root / 'source-state'
    state.mkdir(mode=0o700)
    body = BlobStore(state / 'blobs').put(b'restored exact body\x00\xff')
    database = Database(make_conninfo(dsn, user='aos_runtime'))
    try:
        WorkflowStore(database).create(scope, project, mission_id='restore-mission',
            goal='Recover a synthetic mission', key='create')
        with database.transaction(scope) as conn:
            graph = GraphStore(conn, scope, project)
            event = graph.put_node('Event', {'body': body}, {'creator': 'fixture'})
            graph.put_edge('restore-mission', event.id, 'produced')
    finally:
        database.close()
    private(state / 'policy.json', json.dumps({'fixture': True, 'runs_dir': str(state / 'runs')}))
    private(state / 'runs' / 'fixture' / 'inventory.txt', 'captured local inventory')
    (state / 'runs' / 'fixture' / 'inventory-link.txt').symlink_to('inventory.txt')
    private(state / 'agent-token', 'synthetic-token')
    private(state / 'continuous-deploy.json', json.dumps({'deployed_commit': 'a' * 40}))
    config = dict(version=1, workspace=str(scope.workspace), principal=str(scope.principal),
        project=str(project), host=str(host), postgres_bin=str(binaries), blobs_dir=str(state / 'blobs'),
        dsn_file=str(private(state / 'runtime.dsn', make_conninfo(dsn, user='aos_runtime'))),
        backup_dsn_file=str(private(state / 'admin.dsn', dsn)))
    selected = private(state / 'postgres.json', json.dumps(config))
    head = repository(root, state)
    return state, selected, scope, body, head


def refusal_cases(checkpoint, root, environment):
    for mode in ('tampered', 'missing'):
        copied = root / mode
        shutil.copytree(checkpoint, copied)
        member = copied / 'database.dump'
        if mode == 'tampered':
            member.write_bytes(member.read_bytes() + b'changed')
        else:
            member.unlink()
        target = root / (mode + '-target')
        recover(['restore', '--checkpoint', copied, '--into', target], environment,
                error='storage.checkpoint_verification_failed')
        assert not target.exists()


def assert_restored(root, manifest, scope, body, git_head):
    receipt = json.loads((root / recovery_restore.RECEIPT).read_text())
    report = receipt['verification']
    assert report['counts']['graph_nodes'] == 2 and report['counts']['graph_edges'] == 1
    assert report['counts']['missions'] == 1 and report['counts']['journal'] > 0
    assert report['heads'][str(scope.workspace)] == manifest['journal_head']
    assert report['projections_verified'] and report['recovery'][str(scope.workspace)]['healthy']
    assert BlobStore(root / 'blobs').read(body) == b'restored exact body\x00\xff'
    assert (root / 'runs/fixture/inventory.txt').read_text() == 'captured local inventory'
    assert os.readlink(root / 'runs/fixture/inventory-link.txt') == 'inventory.txt'
    # Owner ruling 2026-10-12: the checkpoint withheld the token, so the
    # restored root starts without it and names it for re-seeding.
    assert not (root / 'agent-token').exists()
    assert manifest['credentials_excluded'] == ['agent-token'], manifest['credentials_excluded']
    assert json.loads((root / 'policy.json').read_text())['runs_dir'] == str(root / 'runs')
    registry = json.loads((root / 'repositories.json').read_text())['repositories']
    checkout = Path(registry['github.com/fixture/recovery']['root'])
    assert checkout.is_relative_to(root)
    assert git(checkout, ['rev-parse', 'HEAD']).decode().strip() == git_head
    assert git(checkout, ['show', 'HEAD:history.txt']) == b'committed history\n'
    assert git(checkout, ['show', ':history.txt']) == b'staged history\n'
    assert (checkout / 'history.txt').read_text() == 'working history\n'
    assert (checkout / 'untracked.txt').read_text() == 'untracked inventory\n'
    assert os.readlink(checkout / 'CLAUDE.md') == 'AGENTS.md'
    assert (checkout / 'CLAUDE.md').read_text() == 'agent instructions\n'
    status = git(checkout, ['status', '--porcelain', '--', 'CLAUDE.md', 'AGENTS.md']).decode()
    assert status == '', status
    assert not (root / 'postgres.json').exists()
    assert not (root / 'cluster/data/postmaster.pid').exists()
    return receipt


def prove(binaries):
    import psycopg
    binaries = Path(binaries).resolve()
    with TemporaryDirectory(prefix='aos-rr-', dir='/tmp') as temporary, native_fixture(binaries) as (dsn, admin):
        root = Path(temporary).resolve()
        state, selected, scope, body, git_head = fixture(root, binaries, dsn, admin)
        checkpoint = root / 'checkpoint'
        with patch.dict(os.environ, {'AGENTOS_POSTGRES_CONFIG': str(selected)}):
            seed = root / 'seed' / 'checkpoint'
            recovery_checkpoint.export(state, seed)
            manifest = recovery_checkpoint.export(state, root / 'final')
        # The cutover path: the restored checkpoint is the final export rebuilt on
        # the target from a seed plus a delta, every changed file a binary delta.
        with patch.object(checkpoint_delta, 'PATCH_MINIMUM_BYTES', 0):
            moved = checkpoint_delta.pack(root / 'final', seed, root / 'seed' / 'delta.tar', basis=seed)
        # Two back-to-back exports differ only by incidental writes, so the dump
        # may or may not change (deploy gate, 2026-10-08); it is sent exactly when it did.
        dump_changed = ((seed / 'database.dump').read_bytes() != (root / 'final' / 'database.dump').read_bytes())
        assert moved['patched'] >= 1 and moved['send'], moved
        assert ('database.dump' in moved['send']) == dump_changed, moved
        checkpoint_delta.assemble(seed, root / 'seed' / 'delta.tar', checkpoint)
        assert checkpoint_delta.sealed_digests(checkpoint) == checkpoint_delta.sealed_digests(root / 'final')
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith('PG') and key != 'AGENTOS_POSTGRES_CONFIG'}
        environment.update(AGENTOS_STATE_ROOT=str(root / 'unused'), AGENTOS_POSTGRES_BIN=str(binaries))
        refusal_cases(checkpoint, root, environment)
        target = root / 'restored'
        outcome = recover(['restore', '--checkpoint', checkpoint, '--into', target], environment)
        assert [row['name'] for row in outcome['credentials_to_reseed']] == ['agent-token'], outcome
        assert str(target / 'agent-token') in outcome['credentials_to_reseed'][0]['instruction'], outcome
        receipt = assert_restored(target, manifest, scope, body, git_head)
        activate = ['activate', '--state-root', target, '--i-am-the-only-writer']
        recover(activate[:-1], environment, error='storage.restore_sole_writer_required')
        # Restore recorded its own sibling links; any other link planted in the
        # restored tree (or a recorded one retargeted) still refuses activation.
        planted = target / 'runs' / 'fixture' / 'planted-link.txt'
        planted.symlink_to('inventory.txt')
        recover(activate, environment, error='storage.restore_unsafe_member')
        planted.unlink()
        recorded = target / 'runs' / 'fixture' / 'inventory-link.txt'
        recorded.unlink()
        recorded.symlink_to('/etc/hosts')
        recover(activate, environment, error='storage.restore_unsafe_member')
        recorded.unlink()
        recorded.symlink_to('inventory.txt')
        with disposable_postgres(binaries, root=target / 'cluster', username=receipt['username'], resume=True) as local:
            with psycopg.connect(local, autocommit=True) as restored:
                assert recovery_restore._heads(restored)[str(scope.workspace)] == manifest['journal_head']
                # Compare actual product rows generated from restored history.
                with restored.transaction(force_rollback=True):
                    generation = projections.start(restored, scope.workspace)
                    while projections.catch_up(restored, scope.workspace, generation)['applied']:
                        pass
                    rows = restored.execute('SELECT mission_id,body FROM agentos.mission_views '
                        'WHERE workspace_id=%s AND generation_id=%s', (scope.workspace, generation)).fetchall()
                    assert len(rows) == 1 and rows[0][0] == 'restore-mission'
                    assert rows[0][1]['goal'] == 'Recover a synthetic mission'
                with restored.transaction():
                    restored.execute('SELECT position FROM agentos.journal_heads WHERE workspace_id=%s FOR UPDATE',
                                     (scope.workspace,))
                    recover(activate, environment, error='storage.restore_competing_writer')
                    assert not (target / 'postgres.json').exists()
        # Execute exactly the printed activation arguments with this interpreter.
        command = shlex.split(outcome['activation_command'])
        assert command[:5] == ['python3', '-m', 'agentos', 'recover', 'activate']
        recover(command[4:], environment)
        selected_config = json.loads((target / 'postgres.json').read_text())
        assert selected_config['recovery_activation']['i_am_the_only_writer'] is True
        assert not (target / 'cluster/data/postmaster.pid').exists()
        recover(activate, environment, error='storage.restore_already_active')
        return dict(ok=True, export_restore_activation=True, delta_assembled_checkpoint_restored=True,
                    known_rows_bodies_history_inventory_projections=True,
                    tampered_and_missing_members_refused=True, competing_writer_refused=True,
                    stopped_servers=True, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
