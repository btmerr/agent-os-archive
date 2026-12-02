import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agentos import cli


class RestoreCliTest(unittest.TestCase):
    def test_cli_restore_requires_verify_flag(self):
        with tempfile.TemporaryDirectory() as root:
            out = io.StringIO()
            with patch.dict(os.environ, {"AGENTOS_STATE_ROOT": root}):
                with redirect_stdout(out):
                    code = cli.main(["restore"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["error"], "restore_requires_verify")

class HostInventoryReconciliationTest(unittest.TestCase):
    def setUp(self):
        from agentos.storage import host_inventory
        self.inventory = host_inventory
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / 'state'
        self.root.mkdir()
        self.destination = self.root.parent / 'capture'

    def write(self, name, content=b'fixture'):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_unknown_entry_is_refused(self):
        from agentos.storage.database import StorageError
        self.write('unowned-data')
        inventory = self.inventory.capture(self.root, self.destination)
        self.assertEqual(inventory['reconciliation']['unknown_entries'], ['unowned-data'])
        with self.assertRaisesRegex(StorageError, 'unknown_entries'):
            self.inventory.verify(self.destination, inventory)

    def test_missing_capture_or_restore_owner_is_refused(self):
        from agentos.storage.database import StorageError
        inventory = self.inventory.capture(self.root, self.destination)
        for key in ('capture_owner', 'restore_owner'):
            with self.subTest(owner=key):
                row = inventory['reconciliation']['categories'][0]
                original = row.pop(key)
                with self.assertRaisesRegex(StorageError, 'owner_missing'):
                    self.inventory.verify(self.destination, inventory)
                row[key] = original

    def test_complete_partition_and_capture_members_unchanged(self):
        expected = {'policy.json', 'runs/run/output', 'worktrees/topic/source',
                    'archive/epoch/data', 'secrets/private', 'auth/signing-key.json',
                    'auth/recovery-verifier.json', 'auth/request-connection.json'}
        for name in expected:
            self.write(name)
        for name in ('fly-gate-build-metadata-abc123.json', 'worker.lock', 'graph.db-wal',
                     'graph.db-shm', 'graph.sqlite3-wal', 'graph.sqlite3-shm', 'service.log'):
            self.write(name)
        for name in ('logs', 'planning-snapshots', 'deploy-candidates', 'operator-checkpoints',
                     'visual-capture-runs', 'deploy-checkout', 'postgres', 'backups'):
            (self.root / name).mkdir()
        inventory = self.inventory.capture(self.root, self.destination)
        self.assertEqual(inventory['schema'], 'agentos.host-inventory.v1')
        self.assertEqual(set(inventory['files']), expected)
        self.assertEqual({str(path.relative_to(self.destination))
                          for path in self.destination.rglob('*') if path.is_file()}, expected)
        report = inventory['reconciliation']
        entries = [row['path'] for key in ('covered_entries', 'excluded_entries') for row in report[key]]
        entries += report['unknown_entries']
        self.assertCountEqual(entries, [path.name for path in self.root.iterdir()])
        self.assertEqual(len(entries), len(set(entries)))
        self.assertTrue(all(row['reason'] for row in report['excluded_entries']))
        coverage = self.inventory.verify(self.destination, inventory)
        self.assertTrue(coverage['reconciled'])
        self.assertEqual(coverage['unknown_entries'], 0)

    def test_run_scratch_directories_are_pruned_not_captured(self):
        kept = {'runs/run/output', 'runs/run/supervisor.log.txt', 'runs/run/review/record.json'}
        for name in kept:
            self.write(name)
        for name in ('runs/run/verification/scratch-1/tests/test_x.py', 'runs/run/state-root/graph/node',
                     'runs/run/codex-home/sessions/log.jsonl', 'runs/run/opencode-config/config.json',
                     'runs/run/claude-home/settings.json',
                     # A directory with a scratch name deeper than runs/<run>/ is ordinary content.
                     'runs/run/review/verification/notes.txt'):
            self.write(name)
        inventory = self.inventory.capture(self.root, self.destination)
        self.assertEqual(set(inventory['files']), kept | {'runs/run/review/verification/notes.txt'})
        self.assertEqual(sorted(inventory['run_scratch_excluded']), [
            'runs/run/claude-home', 'runs/run/codex-home', 'runs/run/opencode-config',
            'runs/run/state-root', 'runs/run/verification'])
        self.assertFalse((self.destination / 'runs/run/verification').exists())
        self.assertFalse(any(path.startswith('runs/run/state-root') for path in inventory['directories']))
        coverage = self.inventory.verify(self.destination, inventory)
        self.assertTrue(coverage['reconciled'])

    def test_pre_change_inventory_verifies_without_reconciliation(self):
        self.write('policy.json')
        inventory = self.inventory.capture(self.root, self.destination)
        del inventory['reconciliation']
        coverage = self.inventory.verify(self.destination, inventory)
        self.assertFalse(coverage['reconciled'])
        self.assertEqual(coverage['files_verified'], 1)
        self.assertTrue(coverage['complete'])

    def test_configuration_paths_are_named_without_reading_their_contents(self):
        outside = self.root.parent / 'outside'
        outside.write_bytes(b'never read')
        documents = {
            'postgres.json': {'dsn_file': 'credentials/runtime.dsn', 'backup_dsn_file': str(outside),
                              'blobs_dir': 'custom-bodies', 'data_dir': 'cluster', 'postgres_bin': '/usr/bin'},
            'repositories.json': {'repositories': {'example': {'root': str(outside)}}},
            'hosts.json': [{'repository_path': '/remote/repository'}],
            'library-sources.json': {'projects': {'project': [{'root': 'materials'}]}},
            'publication-targets.json': {str(outside): {'directory': 'published', 'files': ['index.html']}},
        }
        for name, value in documents.items():
            self.write(name, json.dumps(value).encode())
        self.write('credentials/runtime.dsn', b'secret DSN never read or printed')
        (self.root / 'custom-bodies').symlink_to(outside.parent, target_is_directory=True)
        with patch.object(self.inventory.os, 'open', wraps=os.open) as opened, \
                patch('agentos.storage.database.Database', side_effect=AssertionError('database opened')):
            report = self.inventory.reconcile(self.root)
        self.assertEqual({Path(call.args[0]).name for call in opened.call_args_list}, set(documents))
        rows = report['categories']
        paths = {row['path'] for row in rows}
        expected = {'credentials/runtime.dsn', 'custom-bodies', 'cluster', 'materials',
                    'published', 'published/index.html'}
        self.assertTrue({str(self.root / name) for name in expected}.issubset(paths))
        self.assertTrue({str(outside), '/usr/bin', '/remote/repository'}.issubset(paths))
        self.assertTrue(all(row['capture_owner'] and row['restore_owner'] for row in rows))
        self.assertNotIn('secret DSN', json.dumps(report))
        self.assertTrue(all(row['size']['status'] == 'not_inspected'
                            for row in rows if row['path'] == str(outside)))
        self.assertEqual(next(row for row in rows if row['name'] == 'blob_bodies')['size']['bytes'], 0)
        self.assertEqual(report['unknown_entries'], [])

    def test_sizes_stop_at_entry_ceiling_and_do_not_follow_symlink_parents(self):
        for name in ('runs', 'worktrees', 'postgres'):
            for index in range(8):
                self.write(f'{name}/{index}')
        outside = self.root.parent / 'outside'
        outside.mkdir()
        (outside / 'body').write_bytes(b'outside data')
        (self.root / 'alias').symlink_to(outside, target_is_directory=True)
        self.write('postgres.json', b'{"blobs_dir":"alias/body"}')
        with patch.object(self.inventory, 'SIZE_ENTRY_LIMIT', 4):
            report = self.inventory.reconcile(self.root)
        for row in report['categories']:
            if row['name'] in ('runs', 'worktrees', 'postgresql_data'):
                self.assertEqual(row['size']['entries'], 4)
                self.assertTrue(row['size']['truncated'])
            if row['name'] == 'blob_bodies':
                self.assertEqual(row['size']['status'], 'not_inspected')

    def test_symlinked_configuration_is_not_read_and_cannot_verify(self):
        from agentos.storage.database import StorageError
        outside = self.root.parent / 'external-config'
        outside.write_bytes(b'{"blobs_dir":"outside"}')
        (self.root / 'postgres.json').symlink_to(outside)
        inventory = self.inventory.capture(self.root, self.destination)
        self.assertEqual(inventory['reconciliation']['configuration_errors'][0]['path'], 'postgres.json')
        with self.assertRaisesRegex(StorageError, 'configuration_unresolved'):
            self.inventory.verify(self.destination, inventory)


if __name__ == "__main__":
    unittest.main()
