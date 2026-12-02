"""Encrypted checkpoint upload: ciphertext on the wire, digest read-back, secret hygiene.

Hermetic: a ThreadingHTTPServer on loopback plays the S3 endpoint and keeps
every object in memory. It accepts a request only when the SigV4
Authorization header is present and the signed payload hash matches the
body, the two things a real endpoint rejects first. No subprocess, no
cluster, no network beyond 127.0.0.1.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import io
import json
import logging
import os
import tempfile
import threading
import unittest
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agentos import cli
from agentos.storage import checkpoint_upload as up
from agentos.storage import recovery_checkpoint as rc
from agentos.storage.database import StorageError

KEY_ID = '0041a2b3c4d5e6f0000000007'
APPLICATION_KEY = 'K004SecretApplicationKeyMaterialThatMustNeverLeak'
DATA_KEY = bytes([0x7f]) * 32
DATA_KEY_B64 = base64.b64encode(DATA_KEY).decode('ascii')
SECRETS = (KEY_ID, APPLICATION_KEY, DATA_KEY_B64)
BUCKET = 'agentos-recovery'
DESTINATION = f'b2://{BUCKET}/core/'
MEMBERS = {'database.dump': b'PGDMP-fixture-bytes-' * 40, 'blobs/aa': b'blob-body',
           'host-inventory.json': b'{"hosts": []}'}


class FakeS3Handler(BaseHTTPRequestHandler):
    def _accepted(self, body):
        header = self.headers.get('Authorization', '')
        if self.server.reject_all or not header.startswith('AWS4-HMAC-SHA256 Credential=') \
                or 'Signature=' not in header or not self.headers.get('x-amz-date'):
            return 403
        if hashlib.sha256(body).hexdigest() != self.headers.get('x-amz-content-sha256'):
            return 400
        return None

    def _reply(self, status, body=b'', head=False):
        self.send_response(status)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def do_PUT(self):
        body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        self.server.requests.append(('PUT', self.path, dict(self.headers)))
        refused = self._accepted(body)
        if refused:
            return self._reply(refused, b'<Error><Code>Refused</Code></Error>')
        if getattr(self.server, 'fail_puts', 0) > 0:
            self.server.fail_puts -= 1
            return self._reply(500, b'<Error><Code>InternalError</Code></Error>')
        self.server.store[self.path] = body
        self._reply(200)

    def _listing(self, path, query):
        """ListObjectsV2 with continuation tokens, page_size keys per page."""
        bucket = f"/{path.strip('/')}/"
        keys = sorted(key for key in self.server.store if key.startswith(bucket + query.get('prefix', [''])[0]))
        start = int(query.get('continuation-token', ['0'])[0])
        page = keys[start:start + self.server.page_size]
        more = start + len(page) < len(keys)
        items = ''.join(f'<Contents><Key>{key[len(bucket):]}</Key><Size>{len(self.server.store[key])}</Size></Contents>'
                        for key in page)
        token = f'<NextContinuationToken>{start + len(page)}</NextContinuationToken>' if more else ''
        return (f'<?xml version="1.0" encoding="UTF-8"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                f'<IsTruncated>{"true" if more else "false"}</IsTruncated>{items}{token}</ListBucketResult>').encode()

    def do_GET(self):
        self.server.requests.append(('GET', self.path, dict(self.headers)))
        refused = self._accepted(b'')
        if refused:
            return self._reply(refused, b'<Error/>')
        parts = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parts.query)
        if query.get('list-type') == ['2']:
            return self._reply(200, self._listing(parts.path, query))
        body = self.server.store.get(self.path)
        self._reply(200, body) if body is not None else self._reply(404, b'<Error><Code>NoSuchKey</Code></Error>')

    def do_HEAD(self):
        self.server.requests.append(('HEAD', self.path, dict(self.headers)))
        refused = self._accepted(b'')
        if refused:
            return self._reply(refused, head=True)
        body = self.server.store.get(self.path)
        self._reply(200, body, head=True) if body is not None else self._reply(404, head=True)

    def log_message(self, *_args):
        return None


class UploadFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.checkpoint = root / 'checkpoint'
        for name, body in MEMBERS.items():
            (self.checkpoint / name).parent.mkdir(parents=True, exist_ok=True)
            (self.checkpoint / name).write_bytes(body)
        self.manifest = rc.build_manifest(self.checkpoint, journal_head='77:ABCDEF',
            deployed_commit='b' * 40, schema_version='31', exported_at='2026-10-07T12:00:00.000Z')
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), FakeS3Handler)
        self.server.store, self.server.requests, self.server.reject_all = {}, [], False
        self.server.page_size = 2
        delays = mock.patch.object(up, 'RETRY_DELAYS', (0, 0, 0, 0))
        delays.start()
        self.addCleanup(delays.stop)
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.endpoint = f'http://127.0.0.1:{self.server.server_address[1]}'
        self.escrow_dir = root / 'escrow'
        self.escrow_dir.mkdir(mode=0o700)
        self.escrow_file = self.escrow_dir / 'b2-checkpoints.json'
        self._write_escrow()
        self.prefix = f'/{BUCKET}/core/2026-10-07T12-00-00.000Z-77-ABCDEF/'

    def _write_escrow(self, **overrides):
        escrow = {'endpoint': self.endpoint, 'region': 'us-west-004', 'bucket': BUCKET, 'key_id': KEY_ID,
                  'application_key': APPLICATION_KEY, 'encryption_key': DATA_KEY_B64, **overrides}
        self._private(self.escrow_file, json.dumps({k: v for k, v in escrow.items() if v is not None}))

    @staticmethod
    def _private(path, text):
        path.write_text(text, encoding='utf-8')
        os.chmod(path, 0o600)

    def _upload(self, destination=DESTINATION):
        return up.upload(self.checkpoint, destination, escrow_file=self.escrow_file)

    def _verify(self, manifest=None):
        return up.verify_remote(DESTINATION, self.checkpoint if manifest is None else manifest,
                                escrow_file=self.escrow_file)

    def _stored(self, name):
        return self.server.store[self.prefix + name]

    @staticmethod
    def _digest(name):
        return hashlib.sha256(MEMBERS[name]).hexdigest()

    def _object_path(self, name):
        return f'/{BUCKET}/core/objects/{self._digest(name)}'

    def _object(self, name):
        return self.server.store[self._object_path(name)]

    def _assert_no_secret(self, text):
        for secret in SECRETS:
            self.assertNotIn(secret, text)


class EncryptionOnTheWireTest(UploadFixture):
    def test_every_member_is_encrypted_before_upload_and_decrypts_back(self):
        receipt = self._upload()
        for name, plaintext in MEMBERS.items():
            on_wire = self._object(name)
            self.assertNotEqual(on_wire, plaintext)
            self.assertNotIn(plaintext[:16], on_wire)
            self.assertTrue(on_wire.startswith(up.MAGIC))
            self.assertEqual(len(on_wire), len(plaintext) + up.OVERHEAD)
            self.assertEqual(up.decrypt(DATA_KEY, up.object_name(self._digest(name)), on_wire), plaintext)
        manifest_bytes = (self.checkpoint / 'manifest.json').read_bytes()
        self.assertNotIn(b'"members"', self._stored('manifest.json'))
        self.assertEqual(up.decrypt(DATA_KEY, 'manifest.json', self._stored('manifest.json')), manifest_bytes)
        index = json.loads(up.decrypt(DATA_KEY, up.INDEX, self._stored(up.INDEX)))
        self.assertEqual(index, {name: self._digest(name) for name in MEMBERS})
        self.assertEqual((receipt['objects'], receipt['uploaded_objects'], receipt['sealed_files']),
                         (len(MEMBERS), len(MEMBERS), len(MEMBERS)))
        self.assertEqual(receipt['layout'], up.LAYOUT)
        self.assertEqual(receipt['plaintext_bytes'], sum(map(len, MEMBERS.values())))
        self.assertEqual(receipt['ciphertext_bytes'], receipt['plaintext_bytes'] + up.OVERHEAD * len(MEMBERS))
        self.assertEqual(receipt['manifest_sha256'], hashlib.sha256(manifest_bytes).hexdigest())
        self.assertEqual(receipt['exported_at'], '2026-10-07T12:00:00.000Z')
        self.assertTrue(receipt['verified'])
        self.assertEqual(receipt['remote'], {'destination': DESTINATION, 'host': self.endpoint[7:],
                                             'key_prefix': self.prefix[len(f'/{BUCKET}/'):]})

    def test_ciphertext_is_bound_to_its_digest_and_key(self):
        self._upload()
        blob = self._object('blobs/aa')
        with self.assertRaises(StorageError) as moved:
            up.decrypt(DATA_KEY, up.object_name(self._digest('database.dump')), blob)
        self.assertEqual(str(moved.exception), 'storage.checkpoint_upload_object_tampered')
        with self.assertRaises(StorageError):
            up.decrypt(b'\x00' * 32, up.object_name(self._digest('blobs/aa')), blob)
        with self.assertRaises(StorageError) as short:
            up.decrypt(DATA_KEY, 'blobs/aa', b'nope')
        self.assertEqual(str(short.exception), 'storage.checkpoint_upload_object_malformed')

    def test_a_later_checkpoint_uploads_only_files_no_earlier_upload_holds(self):
        self._upload()
        (self.checkpoint / 'manifest.json').unlink()
        (self.checkpoint / 'blobs' / 'bb').write_bytes(b'new-blob-body')
        (self.checkpoint / 'blobs' / 'copy').write_bytes(MEMBERS['blobs/aa'])
        rc.build_manifest(self.checkpoint, journal_head='78:ABCDEF', deployed_commit='b' * 40,
                          schema_version='31', exported_at='2026-10-07T12:30:00.000Z')
        puts = len([r for r in self.server.requests if r[0] == 'PUT'])
        receipt = self._upload()
        self.assertEqual((receipt['sealed_files'], receipt['objects'], receipt['uploaded_objects']), (5, 4, 1))
        self.assertEqual(receipt['plaintext_bytes'], len(b'new-blob-body'))
        # One new object, then the index and the manifest.
        self.assertEqual(len([r for r in self.server.requests if r[0] == 'PUT']) - puts, 3)
        self.assertEqual(up.list_remote(DESTINATION, escrow_file=self.escrow_file),
                         ['2026-10-07T12-00-00.000Z-77-ABCDEF', '2026-10-07T12-30-00.000Z-78-ABCDEF'])

    def test_transient_server_errors_are_retried_and_refusals_are_not(self):
        # B2 answered one PUT with 500 and the first scheduled upload stopped (2026-10-09).
        self.server.fail_puts = 3
        receipt = self._upload()
        self.assertTrue(receipt['verified'])
        self.assertEqual(self.server.fail_puts, 0)
        self.server.fail_puts = 5
        with self.assertRaises(up.UploadError) as caught:
            up.upload(self.checkpoint, DESTINATION, escrow_file=self.escrow_file)
        self.assertEqual(caught.exception.status, 500)
        self.server.fail_puts = 0
        self.server.reject_all = True
        before = len(self.server.requests)
        with self.assertRaises(up.UploadError) as refused:
            self._upload()
        self.assertEqual(refused.exception.status, 403)
        self.assertEqual(len(self.server.requests) - before, 1)

    def test_large_objects_get_a_timeout_that_fits_a_shared_slow_uplink(self):
        # A 151 MB bundle timed out at a fixed 120 s on every attempt (2026-10-09).
        self.assertEqual(up.put_timeout(0), 120)
        self.assertGreater(up.put_timeout(151 * 1024 ** 2), 3000)
        seen = []
        original = up._Client._request_once

        def spy(client, method, key, body=b'', *, timeout=120, query=None):
            seen.append((method, len(body), timeout))
            return original(client, method, key, body, timeout=timeout, query=query)

        with mock.patch.object(up._Client, '_request_once', spy):
            self._upload()
        puts = [row for row in seen if row[0] == 'PUT' and row[1] == len(MEMBERS['database.dump']) + up.OVERHEAD]
        self.assertEqual(puts[0][2], up.put_timeout(len(MEMBERS['database.dump']) + up.OVERHEAD))

    def test_every_request_is_signed_and_carries_the_payload_hash(self):
        self._upload()
        self.assertEqual({method for method, _, _ in self.server.requests}, {'PUT', 'GET'})
        for _, _, headers in self.server.requests:
            self.assertRegex(headers['Authorization'],
                r'^AWS4-HMAC-SHA256 Credential=' + KEY_ID + r'/\d{8}/us-west-004/s3/aws4_request, '
                r'SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature=[0-9a-f]{64}$')
            self.assertNotIn(APPLICATION_KEY, json.dumps(headers))

    def test_keygen_prints_a_fresh_base64_32_byte_key_each_time(self):
        first, second = up.generate_encryption_key(), up.generate_encryption_key()
        self.assertNotEqual(first, second)
        for key in (first, second):
            self.assertEqual(len(base64.b64decode(key, validate=True)), 32)
        self._write_escrow(encryption_key=first)
        self._upload()
        self.assertEqual(up.decrypt(base64.b64decode(first), up.object_name(self._digest('blobs/aa')),
                                    self._object('blobs/aa')), MEMBERS['blobs/aa'])


class VerifyRemoteTest(UploadFixture):
    def test_intact_upload_verifies_by_manifest_digest(self):
        self._upload()
        remote = self._verify()
        self.assertEqual(remote['manifest_sha256'],
                         hashlib.sha256((self.checkpoint / 'manifest.json').read_bytes()).hexdigest())
        self.assertEqual(remote['objects'], len(MEMBERS))

    def test_remote_manifest_with_a_changed_digest_fails_closed(self):
        self._upload()
        altered = json.loads(json.dumps(self.manifest))
        altered['members']['database.dump']['sha256'] = 'f' * 64
        self.server.store[self.prefix + 'manifest.json'] = up.encrypt(
            DATA_KEY, 'manifest.json', json.dumps(altered).encode('utf-8'))
        with self.assertRaises(rc.CheckpointVerificationError) as caught:
            self._verify(self.manifest)
        self.assertEqual([(p['member'], p['problem']) for p in caught.exception.problems],
                         [('database.dump', 'mismatch')])
        self.assertEqual(caught.exception.problems[0]['observed'], 'f' * 64)

    def test_missing_object_unexpected_member_and_a_changed_index_are_all_reported(self):
        self._upload()
        del self.server.store[self._object_path('blobs/aa')]
        extra = json.loads(json.dumps(self.manifest))
        extra['members']['stray.bin'] = {'sha256': '0' * 64}
        self.server.store[self.prefix + 'manifest.json'] = up.encrypt(
            DATA_KEY, 'manifest.json', json.dumps(extra).encode('utf-8'))
        with self.assertRaises(rc.CheckpointVerificationError) as caught:
            self._verify()
        self.assertEqual(sorted((p['member'], p['problem']) for p in caught.exception.problems),
                         [(self._digest('blobs/aa'), 'missing'), ('stray.bin', 'unexpected')])
        index = {name: self._digest(name) for name in MEMBERS}
        index['database.dump'] = 'e' * 64
        self.server.store[self.prefix + up.INDEX] = up.encrypt(DATA_KEY, up.INDEX, json.dumps(index).encode())
        with self.assertRaises(rc.CheckpointVerificationError) as caught:
            self._verify()
        self.assertIn((up.INDEX, 'mismatch'), [(p['member'], p['problem']) for p in caught.exception.problems])

    def test_tampered_ciphertext_on_the_remote_is_refused(self):
        self._upload()
        blob = bytearray(self._stored('manifest.json'))
        blob[-1] ^= 0x01
        self.server.store[self.prefix + 'manifest.json'] = bytes(blob)
        with self.assertRaises(StorageError) as caught:
            self._verify()
        self.assertEqual(str(caught.exception), 'storage.checkpoint_upload_object_tampered')

    def test_upload_refuses_a_locally_tampered_checkpoint_before_any_request(self):
        (self.checkpoint / 'blobs' / 'aa').write_bytes(b'changed')
        with self.assertRaises(rc.CheckpointVerificationError):
            self._upload()
        self.assertEqual(self.server.requests, [])


class DownloadTest(UploadFixture):
    """Rebuild a checkpoint from object storage alone; all or nothing."""

    NAME = '2026-10-07T12-00-00.000Z-77-ABCDEF'

    def _download(self, target, name=NAME):
        with mock.patch('agentos.storage.recovery_restore.preflight',
                        side_effect=lambda staging: json.loads((Path(staging) / 'manifest.json').read_text())):
            return up.download(DESTINATION, name, target, escrow_file=self.escrow_file)

    def test_download_rebuilds_every_sealed_file_and_the_manifest(self):
        self._upload()
        target = Path(self.tmp.name) / 'restored'
        result = self._download(target)
        self.assertEqual(result['journal_head'], '77:ABCDEF')
        self.assertEqual(result['sealed_files'], len(MEMBERS))
        for name, body in MEMBERS.items():
            self.assertEqual((target / name).read_bytes(), body)
            self.assertEqual((target / name).stat().st_mode & 0o777, 0o600)
        self.assertEqual((target / 'manifest.json').read_bytes(), (self.checkpoint / 'manifest.json').read_bytes())
        rc.verify(target)

    def test_many_files_in_one_new_directory_download_in_parallel(self):
        # Concurrent fetches once raced to create the same parent (live B2 smoke, 2026-10-08).
        (self.checkpoint / 'manifest.json').unlink()
        for number in range(40):
            (self.checkpoint / 'host' / 'runs' / f'r{number}.json').parent.mkdir(parents=True, exist_ok=True)
            (self.checkpoint / 'host' / 'runs' / f'r{number}.json').write_bytes(f'run {number}'.encode())
        rc.build_manifest(self.checkpoint, journal_head='77:ABCDEF', deployed_commit='b' * 40,
                          schema_version='31', exported_at='2026-10-07T12:00:00.000Z')
        self._upload()
        target = Path(self.tmp.name) / 'restored'
        self.assertEqual(self._download(target)['sealed_files'], len(MEMBERS) + 40)
        self.assertEqual((target / 'host' / 'runs' / 'r39.json').read_bytes(), b'run 39')

    def test_a_tampered_or_substituted_object_leaves_no_target(self):
        self._upload()
        target = Path(self.tmp.name) / 'restored'
        dump, blob = self._object_path('database.dump'), self._object_path('blobs/aa')
        self.server.store[dump] = self.server.store[blob]
        with self.assertRaises(StorageError) as caught:
            self._download(target)
        self.assertEqual(str(caught.exception), 'storage.checkpoint_upload_object_tampered')
        self.assertFalse(target.exists())
        self.assertEqual([p.name for p in Path(self.tmp.name).iterdir() if 'restored' in p.name], [])

    def test_download_refuses_an_occupied_target_and_a_bad_name(self):
        self._upload()
        occupied = Path(self.tmp.name) / 'occupied'
        occupied.mkdir()
        with self.assertRaises(StorageError) as caught:
            self._download(occupied)
        self.assertEqual(str(caught.exception), 'storage.checkpoint_download_target_occupied')
        for bad in ('../escape', 'a/b', ''):
            with self.assertRaises(StorageError) as caught:
                self._download(Path(self.tmp.name) / 'fresh', name=bad)
            self.assertEqual(str(caught.exception), 'storage.checkpoint_download_name_invalid')


class EscrowHygieneTest(UploadFixture):
    def test_missing_escrow_file_refuses_without_contacting_the_endpoint(self):
        self.escrow_file.unlink()
        with self.assertRaises(StorageError) as caught:
            self._upload()
        self.assertEqual(str(caught.exception), 'storage.checkpoint_upload_escrow_unavailable')
        self.assertEqual(self.server.requests, [])

    def test_group_readable_escrow_is_refused(self):
        os.chmod(self.escrow_file, 0o640)
        with self.assertRaises(StorageError) as caught:
            self._upload()
        self.assertEqual(str(caught.exception), 'storage.checkpoint_upload_escrow_unavailable')
        self.assertEqual(self.server.requests, [])

    def test_missing_or_malformed_escrow_fields_are_refused(self):
        for field in up.ESCROW_FIELDS:
            self._write_escrow(**{field: None})
            with self.assertRaises(StorageError, msg=field) as caught:
                self._upload()
            self.assertEqual(str(caught.exception), 'storage.checkpoint_upload_escrow_invalid', field)
        for bad_key in ('not-base64!', base64.b64encode(b'short').decode('ascii')):
            self._write_escrow(encryption_key=bad_key)
            with self.assertRaises(StorageError) as caught:
                self._upload()
            self.assertEqual(str(caught.exception), 'storage.checkpoint_upload_key_invalid')
        self.assertEqual(self.server.requests, [])

    def test_destination_bucket_must_match_the_escrowed_bucket(self):
        with self.assertRaises(StorageError) as caught:
            self._upload('b2://other-bucket/core/')
        self.assertEqual(str(caught.exception), 'storage.checkpoint_upload_bucket_mismatch')
        self.assertEqual(self.server.requests, [])

    def test_plaintext_endpoint_off_loopback_is_refused(self):
        self._write_escrow(endpoint='http://backup.example.net')
        with self.assertRaises(StorageError) as caught:
            self._upload()
        self.assertEqual(str(caught.exception), 'storage.checkpoint_upload_endpoint_insecure')
        self.assertEqual(self.server.requests, [])

    def test_no_key_material_in_logs_or_errors_when_the_endpoint_rejects(self):
        self.server.reject_all = True
        sink = io.StringIO()
        handler = logging.StreamHandler(sink)
        root_logger = logging.getLogger()
        previous = root_logger.level
        root_logger.addHandler(handler)
        root_logger.setLevel(logging.DEBUG)
        self.addCleanup(root_logger.removeHandler, handler)
        self.addCleanup(root_logger.setLevel, previous)
        with self.assertRaises(up.UploadError) as caught:
            self._upload()
        exc = caught.exception
        self.assertEqual(exc.status, 403)
        self.assertEqual(exc.code, 'storage.checkpoint_upload_rejected')
        self.assertIsNone(exc.__cause__)
        self.assertTrue(exc.__suppress_context__)
        for text in (str(exc), repr(exc), repr(vars(exc)), sink.getvalue()):
            self._assert_no_secret(text)
        # The first request lists what the destination already holds.
        self.assertIn('GET', str(exc))
        self.assertIn('-> 403', str(exc))

    def test_successful_upload_logs_no_secret_either(self):
        with self.assertLogs('agentos.storage.checkpoint_upload', level='INFO') as logs:
            self._upload()
        self._assert_no_secret('\n'.join(logs.output))


class SignatureVectorTest(unittest.TestCase):
    """The GET Object example from the AWS S3 SigV4 documentation."""

    def test_signature_matches_the_published_aws_example(self):
        empty = hashlib.sha256(b'').hexdigest()
        header = up.sign_request(
            method='GET', path='/test.txt',
            headers={'host': 'examplebucket.s3.amazonaws.com', 'range': 'bytes=0-9',
                     'x-amz-content-sha256': empty, 'x-amz-date': '20130524T000000Z'},
            payload_hash=empty, region='us-east-1', key_id='AKIAIOSFODNN7EXAMPLE',
            secret='wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY', amz_date='20130524T000000Z')
        self.assertEqual(header,
            'AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, '
            'SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, '
            'Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41')

    def test_destination_strings_parse_or_are_refused(self):
        self.assertEqual(up.parse_destination('b2://agentos-recovery/agent-os-v1/'), ('agentos-recovery', 'agent-os-v1/'))
        self.assertEqual(up.parse_destination('b2://agentos-recovery'), ('agentos-recovery', ''))
        self.assertEqual(up.parse_destination('b2://agentos-recovery/'), ('agentos-recovery', ''))
        for bad in ('s3://agentos-recovery/x/', 'b2://A/x/', 'b2://agentos-recovery/no-slash',
                    'b2://agentos-recovery/x/?v=1', 'b2://user@agentos-recovery/x/', 42):
            with self.assertRaises(StorageError, msg=repr(bad)):
                up.parse_destination(bad)


class SchedulerHookTest(UploadFixture):
    def setUp(self):
        super().setUp()
        self.state_root = Path(self.tmp.name) / 'state'
        self.state_root.mkdir(mode=0o700)
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop('AGENTOS_POSTGRES_CONFIG', None)

    def _write_config(self, stanza=None):
        config = {'version': 1, 'workspace': str(uuid.uuid4()), 'principal': str(uuid.uuid4()),
                  'project': str(uuid.uuid4()), 'host': str(uuid.uuid4()),
                  'dsn_file': str(self.state_root / 'runtime.dsn'),
                  'blobs_dir': str(self.state_root / 'blobs')}
        if stanza is not None:
            config['checkpoint_upload'] = stanza
        self._private(self.state_root / 'postgres.json', json.dumps(config))

    def _stanza(self):
        return {'escrow_file': str(self.escrow_file), 'prefix': 'core/'}

    def test_policy_off_by_default_means_no_upload_and_no_request(self):
        self._write_config(self._stanza())
        result = up.after_export(self.state_root, self.checkpoint)
        self.assertEqual(result, {'uploaded': False, 'reason': 'policy_off', 'policy': up.POLICY_KEY})
        self.assertEqual(self.server.requests, [])
        self.assertIsNone(up.last_receipt(self.state_root))

    def test_policy_on_without_destination_records_the_reason(self):
        self._write_config()
        with mock.patch('agentos.policy.get_bool', return_value=True):
            result = up.after_export(self.state_root, self.checkpoint)
        self.assertEqual(result, {'uploaded': False, 'reason': 'no_destination'})
        self.assertEqual(self.server.requests, [])

    def test_stanza_resolves_to_the_escrowed_bucket_and_rejects_bad_shapes(self):
        self._write_config(self._stanza())
        self.assertEqual(up.destination_for(self.state_root), (DESTINATION, str(self.escrow_file)))
        for bad in ({'escrow_file': 'relative.json'}, {'prefix': 'core/'},
                    {'escrow_file': str(self.escrow_file), 'prefix': 'no-slash'}, 'text'):
            self._write_config(bad)
            with self.assertRaises(StorageError, msg=repr(bad)) as caught:
                up.destination_for(self.state_root)
            self.assertEqual(str(caught.exception), 'storage.checkpoint_upload_destination_invalid')

    def test_policy_on_with_destination_uploads_and_records_a_readable_receipt(self):
        self._write_config(self._stanza())
        with mock.patch('agentos.policy.get_bool', return_value=True):
            result = up.after_export(self.state_root, self.checkpoint)
        self.assertTrue(result['uploaded'])
        receipt = up.last_receipt(self.state_root)
        self.assertEqual(receipt, result['receipt'])
        self.assertEqual(oct(up.receipt_path(self.state_root).stat().st_mode & 0o777), '0o600')
        self._assert_no_secret(up.receipt_path(self.state_root).read_text(encoding='utf-8'))
        exported = datetime.datetime(2026, 10, 7, 12, tzinfo=datetime.timezone.utc).timestamp()
        fresh = up.protection_status(self.state_root, now=exported + 10 * 60)
        self.assertTrue(fresh['protected'])
        self.assertEqual(fresh['age_seconds'], 600)
        stale = up.protection_status(self.state_root, now=exported + up.RPO_SECONDS + 1)
        self.assertFalse(stale['protected'])
        self.assertEqual(stale['rpo_seconds'], 1800)

    def _copy_export(self):
        import shutil as _shutil
        return mock.Mock(side_effect=lambda _root, target: _shutil.copytree(self.checkpoint, target))

    def test_protect_exports_uploads_and_keeps_only_the_newest_local_checkpoint(self):
        self._write_config(self._stanza())
        work = Path(self.tmp.name) / 'checkpoints'
        clock = iter([datetime.datetime(2026, 10, 8, 1, 15, tzinfo=datetime.timezone.utc),
                      datetime.datetime(2026, 10, 9, 1, 15, tzinfo=datetime.timezone.utc)])
        roomy = mock.Mock(return_value=mock.Mock(free=10 ** 12))
        first = up.protect(self.state_root, work, export=self._copy_export(), clock=lambda: next(clock),
                           disk_usage=roomy)
        self.assertEqual(Path(first['checkpoint']).name, 'agentos-checkpoint-20261008T011500Z')
        self.assertEqual(up.last_receipt(self.state_root), first['receipt'])
        second = up.protect(self.state_root, work, export=self._copy_export(), clock=lambda: next(clock),
                            disk_usage=roomy)
        self.assertEqual(second['removed'], [first['checkpoint']])
        self.assertEqual([p.name for p in work.iterdir()], ['agentos-checkpoint-20261009T011500Z'])
        self.assertEqual(second['receipt']['uploaded_objects'], 0)

    def test_protect_refuses_a_work_dir_in_the_state_root_and_low_disk_before_exporting(self):
        self._write_config(self._stanza())
        export = self._copy_export()
        for bad in (self.state_root / 'checkpoints', Path('relative/checkpoints')):
            with self.assertRaises(StorageError) as caught:
                up.protect(self.state_root, bad, export=export)
            self.assertEqual(str(caught.exception), 'storage.checkpoint_protect_work_dir_invalid')
        with self.assertRaises(StorageError) as caught:
            up.protect(self.state_root, Path(self.tmp.name) / 'checkpoints', export=export,
                       disk_usage=mock.Mock(return_value=mock.Mock(free=1024)))
        self.assertEqual(str(caught.exception), 'storage.checkpoint_protect_disk_low')
        export.assert_not_called()
        self.assertEqual(self.server.requests, [])

    def test_protection_status_without_a_receipt_is_unprotected(self):
        self.assertEqual(up.protection_status(self.state_root)['reason'], 'no_verified_upload')

    def _cli(self, *argv):
        out = io.StringIO()
        with mock.patch('sys.stdout', out):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_cli_upload_verify_remote_and_keygen_subcommands(self):
        self._write_config(self._stanza())
        code, text = self._cli('checkpoint', 'upload', str(self.checkpoint), '--state-root', str(self.state_root))
        self.assertEqual(code, 0, text)
        payload = json.loads(text)
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['receipt'], up.last_receipt(self.state_root))
        self._assert_no_secret(text)

        code, text = self._cli('checkpoint', 'verify-remote', str(self.checkpoint),
                               '--state-root', str(self.state_root))
        self.assertEqual(code, 0, text)
        self.assertEqual(json.loads(text)['remote']['objects'], len(MEMBERS))

        code, text = self._cli('checkpoint', 'list-remote', '--state-root', str(self.state_root))
        self.assertEqual(code, 0, text)
        self.assertEqual(json.loads(text)['checkpoints'], ['2026-10-07T12-00-00.000Z-77-ABCDEF'])

        target = Path(self.tmp.name) / 'from-b2'
        with mock.patch('agentos.storage.recovery_restore.preflight',
                        side_effect=lambda staging: json.loads((Path(staging) / 'manifest.json').read_text())):
            code, text = self._cli('checkpoint', 'download', '2026-10-07T12-00-00.000Z-77-ABCDEF', str(target),
                                   '--state-root', str(self.state_root))
        self.assertEqual(code, 0, text)
        self.assertEqual(json.loads(text)['download']['journal_head'], '77:ABCDEF')
        self.assertEqual((target / 'database.dump').read_bytes(), MEMBERS['database.dump'])

        del self.server.store[self._object_path('database.dump')]
        code, text = self._cli('checkpoint', 'verify-remote', str(self.checkpoint),
                               '--state-root', str(self.state_root))
        self.assertEqual(code, 1)
        failed = json.loads(text)
        self.assertFalse(failed['ok'])
        self.assertEqual(failed['problems'], [{'member': self._digest('database.dump'), 'problem': 'missing'}])

        code, text = self._cli('checkpoint', 'keygen')
        self.assertEqual(code, 0)
        self.assertEqual(len(base64.b64decode(text.strip(), validate=True)), 32)

    def test_cli_upload_without_a_destination_names_the_requirement(self):
        self._write_config()
        code, text = self._cli('checkpoint', 'upload', str(self.checkpoint), '--state-root', str(self.state_root))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(text), {'ok': False, 'error': 'storage.checkpoint_upload_destination_required'})
        self.assertEqual(self.server.requests, [])


if __name__ == '__main__':
    unittest.main()
