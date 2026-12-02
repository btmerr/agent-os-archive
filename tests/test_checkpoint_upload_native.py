"""Native evidence for the checkpoint upload hook: real export, fake S3, receipt, RPO age.

The checkpoint is exported through the real dump path (pg_dumpall and
pg_dump against the disposable cluster NativeCase provides), then
after_export encrypts and uploads it to the in-process fake S3 endpoint
from tests.test_checkpoint_upload. No network beyond 127.0.0.1, no live
state root, no live cluster.
"""

from __future__ import annotations

import datetime
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agentos import cli
from agentos.storage import checkpoint_upload as up
from agentos.storage.blobs import BlobStore
from agentos.storage.checkpoint_delta import sealed_digests
from tests.native_case import NativeCase, postgres_binaries
from tests.test_checkpoint_upload import (
    APPLICATION_KEY, BUCKET, DATA_KEY, DATA_KEY_B64, KEY_ID, SECRETS, FakeS3Handler,
)


def _private(path, text):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(text, encoding='utf-8')
    os.chmod(path, 0o600)
    return path


class CheckpointUploadNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        from psycopg.conninfo import make_conninfo

        self.tmp = tempfile.TemporaryDirectory(prefix='aos-checkpoint-upload-native-')
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.state = root / 'state'
        self.state.mkdir(mode=0o700)
        host = self.identities.host(self.scope.workspace, 'checkpoint upload fixture')
        _private(self.state / 'continuous-deploy.json', json.dumps({'deployed_commit': 'a' * 40}))
        blobs = BlobStore(self.state / 'blobs')
        self.blob_digest = blobs.put(b'native checkpoint upload blob body')['sha256']

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), FakeS3Handler)
        self.server.store, self.server.requests, self.server.reject_all = {}, [], False
        self.server.page_size = 1000
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.escrow_file = _private(root / 'escrow' / 'b2-checkpoints.json', json.dumps({
            'endpoint': f'http://127.0.0.1:{self.server.server_address[1]}', 'region': 'us-west-004',
            'bucket': BUCKET, 'key_id': KEY_ID, 'application_key': APPLICATION_KEY,
            'encryption_key': DATA_KEY_B64}))
        self.config = {
            'version': 1, 'workspace': str(self.scope.workspace), 'principal': str(self.scope.principal),
            'project': str(self.project), 'host': str(host),
            'dsn_file': str(_private(self.state / 'runtime.dsn', self.runtime_dsn)),
            'backup_dsn_file': str(_private(self.state / 'backup.dsn', self.dsn)),
            'postgres_bin': str(postgres_binaries()), 'blobs_dir': str(blobs.root),
            'checkpoint_upload': {'escrow_file': str(self.escrow_file), 'prefix': 'agent-os-v1/'},
        }
        _private(self.state / 'postgres.json', json.dumps(self.config))
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop('AGENTOS_POSTGRES_CONFIG', None)
        self.destination = Path(self.tmp.name) / 'checkpoint'

    def _export(self):
        from agentos.storage.recovery_checkpoint import export
        return export(self.state, self.destination)

    def test_real_export_is_uploaded_encrypted_and_its_receipt_measures_the_rpo(self):
        manifest = self._export()
        self.assertIn('database.dump', manifest['members'])
        self.assertIn(f'blobs/{self.blob_digest}', manifest['members'])

        with mock.patch('agentos.policy.get_bool', return_value=True):
            result = up.after_export(self.state, self.destination)
        self.assertTrue(result['uploaded'], result)
        receipt = result['receipt']
        sealed = sealed_digests(self.destination)
        self.assertEqual(receipt['sealed_files'], len(sealed))
        self.assertEqual(receipt['objects'], len(set(sealed.values())))
        self.assertEqual(receipt['journal_head'], manifest['journal_head'])
        self.assertEqual(receipt['remote']['destination'], f'b2://{BUCKET}/agent-os-v1/')

        for name, digest in sealed.items():
            on_wire = self.server.store[f'/{BUCKET}/agent-os-v1/objects/{digest}']
            plaintext = (self.destination / name).read_bytes()
            self.assertNotEqual(on_wire, plaintext)
            self.assertEqual(up.decrypt(DATA_KEY, up.object_name(digest), on_wire), plaintext)
        dump_on_wire = self.server.store[f"/{BUCKET}/agent-os-v1/objects/{sealed['database.dump']}"]
        self.assertNotIn(b'PGDMP', dump_on_wire)
        self.assertEqual(up.verify_remote(result['receipt']['remote']['destination'], self.destination,
                                          escrow_file=self.escrow_file)['objects'], receipt['objects'])

        # Object storage alone rebuilds a checkpoint the real restore preflight accepts.
        name = up.list_remote(receipt['remote']['destination'], escrow_file=self.escrow_file)[-1]
        rebuilt = Path(self.tmp.name) / 'from-object-storage'
        downloaded = up.download(receipt['remote']['destination'], name, rebuilt, escrow_file=self.escrow_file)
        self.assertEqual(downloaded['journal_head'], manifest['journal_head'])
        self.assertEqual(sealed_digests(rebuilt), sealed)

        self.assertEqual(up.last_receipt(self.state), receipt)
        receipt_text = up.receipt_path(self.state).read_text(encoding='utf-8')
        for secret in SECRETS:
            self.assertNotIn(secret, receipt_text)
        status = up.protection_status(self.state)
        self.assertTrue(status['protected'], status)
        self.assertLess(status['age_seconds'], 300)
        exported = datetime.datetime.strptime(manifest['exported_at'], '%Y-%m-%dT%H:%M:%S.%fZ')
        later = exported.replace(tzinfo=datetime.timezone.utc) + datetime.timedelta(seconds=up.RPO_SECONDS + 1)
        self.assertFalse(up.protection_status(self.state, now=later)['protected'])

    def test_policy_off_leaves_the_real_export_unuploaded(self):
        self._export()
        result = up.after_export(self.state, self.destination)
        self.assertEqual(result['reason'], 'policy_off')
        self.assertEqual(self.server.requests, [])
        self.assertIsNone(up.last_receipt(self.state))
        self.assertEqual(up.protection_status(self.state)['reason'], 'no_verified_upload')

    def test_cli_export_follows_through_the_hook_and_verify_remote_reads_back(self):
        out = io.StringIO()
        with mock.patch('agentos.policy.get_bool', return_value=True), mock.patch('sys.stdout', out):
            code = cli.main(['checkpoint', 'export', str(self.destination), '--state-root', str(self.state)])
        self.assertEqual(code, 0, out.getvalue())
        payload = json.loads(out.getvalue())
        self.assertTrue(payload['ok'])
        self.assertTrue(payload['upload']['uploaded'])
        self.assertEqual(payload['upload']['receipt'], up.last_receipt(self.state))
        for secret in SECRETS:
            self.assertNotIn(secret, out.getvalue())

        out = io.StringIO()
        with mock.patch('sys.stdout', out):
            code = cli.main(['checkpoint', 'verify-remote', str(self.destination), '--state-root', str(self.state)])
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(json.loads(out.getvalue())['remote']['manifest_sha256'],
                         payload['upload']['receipt']['manifest_sha256'])


if __name__ == '__main__':
    unittest.main()
