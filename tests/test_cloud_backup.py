"""Hermetic backup contract plus an explicit, non-skipping native restore proof.

The canonical module suite is socket-free. Run native proof separately with
``python3 -m unittest tests.test_cloud_backup.NativeRoundTripTests -v``.
No psycopg imports or PostgreSQL discovery occur in the hermetic suite.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import subprocess
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import xml.etree.ElementTree as ET

from agentos import cloud_backup as cloud
from agentos.storage.checkpoint_upload import encrypt, UploadError

KEY = b'k' * 32
SECRET = 'fixture-password-never-in-artifacts'
DSN = 'postgresql://fixture:' + SECRET + '@localhost/source'


class FakeStore:
    """S3 request contract, with real ListObjectsV2 continuation boundaries."""

    def __init__(self, page_size=3):
        self.objects, self.calls, self.deleted = {}, [], []
        self.page_size = page_size
        self.fail = None
        self.after_put = None
        self.extra_listing = {}

    def request(self, method, key, body=b'', *, query=None, **options):
        self.calls.append((method, key, query))
        if self.fail and self.fail(method, key):
            raise RuntimeError(SECRET)
        if query is not None:
            listed = {name: len(value) for name, value in self.objects.items()
                      if name.startswith(query['prefix'])}
            listed.update(self.extra_listing)
            start = int(query.get('continuation-token', '0'))
            page = sorted(listed)[start:start + self.page_size]
            root = ET.Element('ListBucketResult', xmlns='http://s3.amazonaws.com/doc/2006-03-01/')
            for name in page:
                item = ET.SubElement(root, 'Contents')
                ET.SubElement(item, 'Key').text = name
                ET.SubElement(item, 'Size').text = str(listed[name])
            more = start + len(page) < len(listed)
            ET.SubElement(root, 'IsTruncated').text = str(more).lower()
            if more:
                ET.SubElement(root, 'NextContinuationToken').text = str(start + len(page))
            return 200, ET.tostring(root), {}
        if method == 'PUT':
            if key in self.objects:
                raise AssertionError('immutable key reused')
            self.objects[key] = body
            if self.after_put:
                self.after_put(key)
            return 200, b'', {}
        if method == 'DELETE':
            self.deleted.append(key)
            self.objects.pop(key, None)
            return 204, b'', {}
        if key not in self.objects:
            return 404, b'', {}
        return 200, self.objects[key], {}


class CloudBackupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(
            dir=os.environ.get('AGENTOS_STATE_ROOT'))))
        self.store = FakeStore()
        self.now = datetime(2026, 11, 24, tzinfo=timezone.utc)
        self.backups = cloud.CloudBackup(self.store, encryption_key=KEY, namespace='private/', clock=lambda: self.now)
        self.body = b'PGDMP fixture database data only'
        self.staging = []

        def dump(dsn, binaries, target):
            self.staging.append(target.parent)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)
            target.write_bytes(self.body)

        self.native_dump = cloud._dump
        self.dump = self.enterContext(patch.object(cloud, '_dump', side_effect=dump))

    def publish(self, **options):
        self.now += timedelta(seconds=1)
        return self.backups.publish(DSN, '/fixture/bin', temp_dir=self.root, **options)

    def marker(self, record):
        return record['key'].replace('database.dump', 'complete.json')

    def reseal_metadata(self, record, **changes):
        marker = self.marker(record)
        self.store.objects[marker] = encrypt(KEY, marker, json.dumps({**record, **changes}).encode())

    def test_publication_completion_order_and_verified_private_retrieval(self):
        def observe(key):
            if key.endswith('database.dump'):
                self.assertEqual(self.backups._completed(), [])

        self.store.after_put = observe
        record = self.publish()
        self.assertEqual(record['size'], len(self.body))
        self.assertEqual(record['sha256'], hashlib.sha256(self.body).hexdigest())
        self.assertEqual(record['schema'], cloud.SCHEMA)
        calls = [(method, key) for method, key, query in self.store.calls if query is None]
        self.assertLess(calls.index(('GET', record['key'])), calls.index(('PUT', self.marker(record))))
        target = self.root / 'retrieved.dump'
        self.assertEqual(self.backups.retrieve_latest(target), record)
        self.assertEqual(target.read_bytes(), self.body)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertFalse(any(path.exists() for path in self.staging))
        self.assertEqual(set(self.store.objects), {record['key'], self.marker(record)})
        for value in (*self.store.objects.keys(), *self.store.objects.values(), json.dumps(record)):
            self.assertNotIn(SECRET.encode(), value if isinstance(value, bytes) else value.encode())

    def test_newest_intact_falls_back_from_tampering_incomplete_and_missing(self):
        old = self.publish()
        latest = self.publish()
        original = self.store.objects[latest['key']]
        target = self.root / 'retrieved.dump'
        for bad in (original[:-1] + bytes([original[-1] ^ 1]),
                    encrypt(KEY, latest['key'], b'x' * len(self.body)),
                    encrypt(KEY, latest['key'], b'short')):
            with self.subTest(corruption=len(bad)):
                self.store.objects[latest['key']] = bad
                # A misleading listing cannot bypass the downloaded size check.
                self.store.extra_listing[latest['key']] = len(original)
                self.assertEqual(self.backups.retrieve_latest(target), old)
        self.store.extra_listing.clear()
        self.store.objects.pop(latest['key'])
        self.assertEqual(self.backups.retrieve_latest(target), old)
        self.store.objects[latest['key']] = original
        self.store.objects.pop(self.marker(latest))
        self.assertEqual(self.backups.retrieve_latest(target), old)

    def test_no_intact_backup_preserves_destination_and_cleans_staging(self):
        record = self.publish()
        self.store.objects[record['key']] = b'corrupt'
        target = self.root / 'retrieved.dump'
        target.write_bytes(b'existing file')
        with self.assertRaisesRegex(cloud.CloudBackupError, 'no_intact_backup'):
            self.backups.retrieve_latest(target)
        self.assertEqual(target.read_bytes(), b'existing file')
        self.assertEqual(list(self.root.iterdir()), [target])

    def test_metadata_rejects_bad_schema_size_digest_timestamp_and_cross_prefix(self):
        record = self.publish()
        for changes in ({'schema': 'unknown'}, {'size': True}, {'size': 0},
                        {'sha256': 'bad'}, {'created_at': 'tomorrow'},
                        {'key': 'outside/database.dump'}):
            with self.subTest(changes=changes):
                self.reseal_metadata(record, **changes)
                self.assertEqual(self.backups._completed(), [])
        marker = self.marker(record)
        for raw in (b'not json', b'[]', b'{}', b'null', b'\xff'):
            self.store.objects[marker] = encrypt(KEY, marker, raw)
            self.assertEqual(self.backups._completed(), [])

    def test_default_retention_fourteen_and_pagination(self):
        records = [self.publish() for _ in range(16)]
        completed = self.backups._completed()
        self.assertEqual([record for _, record in completed], list(reversed(records[-14:])))
        self.assertEqual(set(self.store.deleted), {key for record in records[:2]
                         for key in (record['key'], self.marker(record))})
        pages = [query for _, _, query in self.store.calls if query and 'continuation-token' in query]
        self.assertTrue(pages)
        self.assertEqual(cloud.DEFAULT_RETAIN, 14)

    def test_pruning_is_scoped_counts_only_completed_and_uses_newest(self):
        first = self.publish(retain=2)
        second = self.publish(retain=2)
        outside = 'private/database-backups-other/precious'
        self.store.objects[outside] = b'do not delete'
        self.store.extra_listing[outside] = 13  # even a misbehaving provider is scoped
        incomplete = self.backups.prefix + '99999999T999999999999Z-' + 'a' * 32 + '/database.dump'
        self.store.objects[incomplete] = b'incomplete'
        invalid = self.marker(first).replace('20261124', '20261125')
        self.store.objects[invalid] = b'malformed metadata'
        self.now -= timedelta(days=1)  # Publication order cannot override timestamps.
        older = self.publish(retain=2)
        self.assertEqual({record['key'] for _, record in self.backups._completed()}, {first['key'], second['key']})
        self.assertEqual(self.store.deleted, [self.marker(older), older['key']])
        for key in (outside, incomplete, invalid):
            self.assertIn(key, self.store.objects)

    def test_invalid_retention_fails_before_dump_or_store_access(self):
        for retain in (0, -1, True, 1.5, '14', None):
            with self.subTest(retain=retain), self.assertRaisesRegex(ValueError, 'retention_invalid'):
                self.publish(retain=retain)
        self.dump.assert_not_called()
        self.assertEqual(self.store.calls, [])

    def test_failures_never_prune_or_publish_completion_and_clean_temporary_files(self):
        old = self.publish()
        for phase in ('dump', 'upload', 'readback', 'marker'):
            with self.subTest(phase=phase):
                self.store.fail = lambda method, key: (
                    phase == 'upload' and method == 'PUT' and key.endswith('database.dump')
                    or phase == 'readback' and method == 'GET' and key.endswith('database.dump')
                    or phase == 'marker' and method == 'PUT' and key.endswith('complete.json'))
                self.dump.side_effect = (RuntimeError(SECRET) if phase == 'dump'
                                         else lambda dsn, binaries, target: target.write_bytes(self.body))
                with self.assertRaises(cloud.CloudBackupError) as caught:
                    self.publish(retain=1)
                self.assertNotIn(SECRET, str(caught.exception))
                self.assertEqual(list(self.root.iterdir()), [])
                self.assertEqual(self.store.deleted, [])
                self.assertIn(self.marker(old), self.store.objects)
        self.store.fail = None
        self.assertEqual(len(self.backups._completed()), 1)

    def test_corrupt_upload_readback_does_not_commit_completion(self):
        self.store.after_put = lambda key: self.store.objects.__setitem__(key, b'tampered')
        with self.assertRaisesRegex(cloud.CloudBackupError, 'integrity_failed'):
            self.publish()
        self.assertFalse(any(key.endswith('complete.json') for key in self.store.objects))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_store_and_local_retrieval_failures_are_sanitized(self):
        self.publish()
        self.store.fail = lambda method, key: method == 'GET'
        with self.assertRaisesRegex(cloud.CloudBackupError, 'store_failed') as caught:
            self.backups.retrieve_latest(self.root / 'retrieved')
        self.assertNotIn(SECRET, str(caught.exception))
        self.store.fail = None
        with patch.object(cloud.os, 'replace', side_effect=OSError(SECRET)):
            with self.assertRaisesRegex(cloud.CloudBackupError, 'retrieve_failed'):
                self.backups.retrieve_latest(self.root / 'retrieved')
        self.assertEqual(list(self.root.iterdir()), [])

    def test_failed_prune_removes_marker_before_dump(self):
        old = self.publish()
        self.store.fail = lambda method, key: method == 'DELETE' and key == old['key']
        with self.assertRaisesRegex(cloud.CloudBackupError, 'store_failed'):
            self.publish(retain=1)
        self.assertNotIn(self.marker(old), self.store.objects)
        self.assertIn(old['key'], self.store.objects)
        self.store.fail = None
        self.assertEqual(len(self.backups._completed()), 1)

    def test_unique_keys_even_at_identical_timestamp(self):
        first = self.publish()
        second = self.backups.publish(DSN, '/fixture/bin', temp_dir=self.root)
        self.assertNotEqual(first['key'], second['key'])
        self.assertEqual(first['created_at'], second['created_at'])

    def test_invalid_listing_pagination_is_rejected(self):
        for xml in (b'bad xml', b'<ListBucketResult/>',
                    b'<ListBucketResult><IsTruncated>true</IsTruncated></ListBucketResult>',
                    b'<ListBucketResult><IsTruncated>true</IsTruncated>'
                    b'<NextContinuationToken>same</NextContinuationToken></ListBucketResult>'):
            with self.subTest(xml=xml), patch.object(self.store, 'request', return_value=(200, xml, {})):
                with self.assertRaisesRegex(cloud.CloudBackupError, 'listing_invalid'):
                    self.backups._listing()

    def test_http_errors_and_invalid_configuration_are_sanitized(self):
        failure = UploadError(SECRET, method='GET', host='fixture', key='fixture', status=403)
        with patch.object(self.store, 'request', side_effect=failure):
            with self.assertRaisesRegex(cloud.CloudBackupError, '^cloud_backup.store_failed$'):
                self.backups._listing()
        with patch.object(cloud, '_resolve', side_effect=ValueError(SECRET)):
            with self.assertRaisesRegex(cloud.CloudBackupError, '^cloud_backup.configuration_invalid$'):
                cloud.CloudBackup.from_b2('invalid', escrow_file='/fixture/private')
        for namespace in ('../', '/', 'safe/../', '', 'safe'):
            if namespace == '':
                self.assertEqual(cloud.CloudBackup(self.store, encryption_key=KEY).prefix, cloud.PREFIX)
            else:
                with self.assertRaises(ValueError):
                    cloud.CloudBackup(self.store, encryption_key=KEY, namespace=namespace)

    def test_b2_factory_reuses_private_escrow_and_signed_client(self):
        resolved = {'prefix': 'private/'}
        with patch.object(cloud, '_resolve', return_value=(resolved, ('id', SECRET), KEY)), \
                patch.object(cloud, '_Client', return_value=self.store) as client:
            backups = cloud.CloudBackup.from_b2('b2://fixture/private/', escrow_file='/fixture/private')
        client.assert_called_once_with(resolved, ('id', SECRET), opener=None)
        self.assertEqual(backups.prefix, self.backups.prefix)

    def test_native_command_keeps_credentials_out_of_argv_and_errors(self):
        # Stand-in libpq option discovery makes this credential-boundary proof
        # hermetic while exercising the reused production command helper.
        names = ('host', 'user', 'password')
        pq = SimpleNamespace(Conninfo=SimpleNamespace(get_defaults=lambda: [
            SimpleNamespace(keyword=name.encode(), envvar=('PG' + name.upper()).encode()) for name in names]))
        conninfo = SimpleNamespace(conninfo_to_dict=lambda dsn: dict(zip(names, ('fixture', 'reader', SECRET))))
        modules = {'psycopg': SimpleNamespace(pq=pq), 'psycopg.conninfo': conninfo}
        with patch.dict('sys.modules', modules), patch.dict(os.environ, {'PGDATABASE': SECRET}), \
                patch('agentos.storage.native_backup.subprocess.run') as run:
            run.return_value = SimpleNamespace(returncode=0)
            cloud.database_command('/fixture/pg_dump', DSN, ['--format=custom', '--file', '/fixture/dump'])
            argv = run.call_args.args[0]
            self.assertNotIn(SECRET, str(argv))
            self.assertNotIn(DSN, argv)
            self.assertEqual(run.call_args.kwargs['env']['PGPASSWORD'], SECRET)
            self.assertNotIn('PGDATABASE', run.call_args.kwargs['env'])
            run.return_value = SimpleNamespace(returncode=1, stderr=SECRET.encode())
            with self.assertRaisesRegex(cloud.StorageError, '^storage.backup_command_failed$'):
                cloud.database_command('/fixture/pg_dump', DSN, [])
            # A whole-database dump gets hours, and running out of them says so.
            from agentos.storage import native_backup
            self.assertEqual(run.call_args.kwargs['timeout'], native_backup.DATABASE_COMMAND_SECONDS)
            self.assertGreaterEqual(native_backup.DATABASE_COMMAND_SECONDS, 3600)
            run.side_effect = subprocess.TimeoutExpired(['pg_dump'], 1)
            with self.assertRaisesRegex(cloud.StorageError, '^storage.backup_command_timed_out$'):
                cloud.database_command('/fixture/pg_dump', DSN, [])
            run.side_effect = FileNotFoundError('pg_dump')
            with self.assertRaisesRegex(cloud.StorageError, '^storage.backup_command_unavailable$'):
                cloud.database_command('/fixture/pg_dump', DSN, [])

    def test_native_dump_uses_read_only_exported_snapshot_and_sanitizes_connect_errors(self):
        driver = MagicMock()
        source = driver.connect.return_value.__enter__.return_value
        source.execute.return_value.fetchone.return_value = ['fixture-snapshot']
        with patch.dict('sys.modules', {'psycopg': driver}), patch.object(cloud, 'database_command') as command:
            # Use the real native path, bypassing only this class's dump stub.
            original_dump = self.native_dump
            original_dump(DSN, '/fixture/bin', self.root / 'database.dump')
            self.assertEqual([call.args[0] for call in source.execute.call_args_list], [
                'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY', 'SELECT pg_export_snapshot()'])
            args = command.call_args.args[2]
            self.assertEqual(args[args.index('--snapshot') + 1], 'fixture-snapshot')
            self.assertIn('--no-owner', args)
            self.assertIn('--no-privileges', args)
            self.assertNotIn('--roles-only', args)
            driver.connect.side_effect = RuntimeError(SECRET)
            with self.assertRaisesRegex(cloud.CloudBackupError, '^cloud_backup.dump_failed$'):
                original_dump(DSN, '/fixture/bin', self.root / 'database.dump')


class NativeRoundTripTests(unittest.TestCase):
    """Required host proof: no skips, disposable PostgreSQL, fake object store."""

    def test_read_only_snapshot_round_trip_and_source_unchanged(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo
        from agentos.storage.disposable_cluster import disposable_postgres
        from tests.native_case import postgres_binaries

        binaries = postgres_binaries()
        with disposable_postgres(binaries) as dsn, psycopg.connect(dsn, autocommit=True) as source:
            source.execute('CREATE TABLE fixture (id integer PRIMARY KEY, body text NOT NULL)')
            rows = [(1, 'first'), (2, 'Unicode: caf\u00e9'), (3, 'consistent data' * 1000)]
            with source.cursor() as cursor:
                cursor.executemany('INSERT INTO fixture VALUES (%s, %s)', rows)
            source.execute(sql.SQL('CREATE ROLE backup_reader LOGIN PASSWORD {}').format(sql.Literal(SECRET)))
            source.execute('ALTER ROLE backup_reader SET default_transaction_read_only = on')
            source.execute('GRANT USAGE ON SCHEMA public TO backup_reader')
            source.execute('GRANT SELECT ON fixture TO backup_reader')
            source.execute('CREATE DATABASE restored')
            backup_dsn = make_conninfo(dsn, user='backup_reader', password=SECRET)
            with tempfile.TemporaryDirectory(dir=os.environ.get('AGENTOS_STATE_ROOT')) as temporary:
                store = FakeStore(page_size=1)
                backups = cloud.CloudBackup(store, encryption_key=KEY)
                record = backups.publish(backup_dsn, binaries, temp_dir=temporary)
                target = Path(temporary) / 'retrieved.dump'
                self.assertEqual(backups.retrieve_latest(target), record)
                restored_dsn = make_conninfo(dsn, dbname='restored')
                cloud.database_command(binaries / 'pg_restore', restored_dsn,
                    ['--exit-on-error', '--no-owner', '--no-privileges', target])
                with psycopg.connect(restored_dsn) as restored:
                    self.assertEqual(restored.execute('SELECT * FROM fixture ORDER BY id').fetchall(), rows)
                self.assertEqual(source.execute('SELECT * FROM fixture ORDER BY id').fetchall(), rows)
                self.assertEqual(list(Path(temporary).iterdir()), [target])
                self.assertNotIn(SECRET, json.dumps(record))
                self.assertNotIn(SECRET.encode(), target.read_bytes())


def load_tests(loader, tests, pattern):
    """Canonical containment explicitly selects only the hermetic contract."""
    return loader.loadTestsFromTestCase(CloudBackupTests)


if __name__ == '__main__':
    unittest.main()
