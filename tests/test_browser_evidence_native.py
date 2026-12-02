"""Browser evidence uses disposable native identities and private blob storage."""

import base64
import hashlib
import struct
import zlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
from psycopg.errors import InsufficientPrivilege

from agentos.browser_evidence import BrowserEvidence, BrowserEvidenceError, OBSERVATION_KIND
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Scope, StorageError
from agentos.storage.project_graph import ProjectGraph
from tests.native_case import NativeCase

def png_chunk(kind, body):
    return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body))


PNG = (b'\x89PNG\r\n\x1a\n' + png_chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
       + png_chunk(b'IDAT', zlib.compress(b'\x00\xff\x00\x00')) + png_chunk(b'IEND', b''))


class BrowserEvidenceNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.blobs = BlobStore(Path(self.tmp.name) / 'blobs')
        self.graph = ProjectGraph(self.database, self.scope, self.project, blobs=self.blobs)
        goal = self.graph.put_node('Memory', {'statement': 'Inspect this deployed task'}, {'creator': 'owner'})
        self.binding = dict(goal_id=goal.id, goal_digest=goal.digest, project_id=str(self.project),
            principal_id=str(self.scope.principal), work_id=None, mission_id='mission-fixture',
            canonical_origin='http://127.0.0.1:4747', serving_commit='a' * 40)
        self.current = dict(self.binding)
        self.evidence = BrowserEvidence(self.graph, actor='operator-brain',
                                       current_authority=lambda _binding: self.current)
        self.observation = dict(binding=dict(self.binding), session_id='session', observation_id='observation',
            digest='page-digest', url='/work', title='Current task', dom='The result', controls=[], console=[],
            viewport={'width': 390, 'height': 844}, truncated=False,
            screenshot={'data': PNG, 'mime_type': 'image/png', 'sha256': hashlib.sha256(PNG).hexdigest()})

    def test_bytes_are_verified_and_text_record_contains_only_scoped_reference(self):
        record = self.evidence.record(self.binding, self.observation)
        data, reference = self.evidence.load(record['event_id'], binding=self.binding)
        self.assertEqual(data, PNG)
        self.assertEqual(reference['sha256'], hashlib.sha256(PNG).hexdigest())
        event = self.graph.require(record['event_id'])
        self.assertEqual(event.payload['kind'], OBSERVATION_KIND)
        self.assertNotIn(base64.b64encode(PNG).decode(), str(event.payload))
        self.assertNotIn('data', event.payload['image'])
        self.assertEqual(record['image']['source_id'], event.id)
        image = self.evidence.input_image(event.id, binding=self.binding)
        self.assertEqual(image.data, PNG)
        self.assertEqual(image.source_id, event.id)

    def test_changed_goal_principal_project_or_build_cannot_load_previous_image(self):
        record = self.evidence.record(self.binding, self.observation)
        for key in ('goal_id', 'goal_digest', 'principal_id', 'project_id', 'serving_commit'):
            with self.subTest(key=key):
                self.current = {**self.binding, key: 'changed'}
                with mock.patch.object(self.blobs, 'read') as read:
                    with self.assertRaisesRegex(BrowserEvidenceError, 'authority_changed'):
                        self.evidence.load(record['event_id'], binding=self.binding)
                    read.assert_not_called()

    def test_revocation_during_blob_read_refuses_the_result(self):
        record = self.evidence.record(self.binding, self.observation)
        read = self.blobs.read
        def revoke(reference):
            data = read(reference)
            self.current = {}
            return data
        with mock.patch.object(self.blobs, 'read', side_effect=revoke):
            with self.assertRaisesRegex(BrowserEvidenceError, 'authority_changed'):
                self.evidence.load(record['event_id'], binding=self.binding)

    def test_private_project_reference_does_not_reach_blob_storage(self):
        record = self.evidence.record(self.binding, self.observation)
        foreign = ProjectGraph(self.database, Scope(self.scope.workspace, self.reader), self.private,
                               blobs=self.blobs)
        binding = {**self.binding, 'project_id': str(self.private), 'principal_id': str(self.reader)}
        evidence = BrowserEvidence(foreign, actor='operator-brain', current_authority=lambda _: binding)
        with mock.patch.object(self.blobs, 'read') as read:
            with self.assertRaises(InsufficientPrivilege):
                evidence.load(record['event_id'], binding=binding)
            read.assert_not_called()

    def test_image_or_binding_mismatch_never_records_observation(self):
        for observation in (
                {**self.observation, 'binding': {**self.binding, 'goal_id': 'foreign'}},
                {**self.observation, 'screenshot': {**self.observation['screenshot'], 'sha256': '0' * 64}}):
            with self.assertRaises(BrowserEvidenceError):
                self.evidence.record(self.binding, observation)
        self.assertEqual(self.graph.events_with_kind_prefix(kind_prefix=OBSERVATION_KIND), [])

    def test_blob_corruption_is_not_forwarded_to_model(self):
        record = self.evidence.record(self.binding, self.observation)
        self.blobs.path(record['image']['sha256']).write_bytes(b'corrupt')
        with self.assertRaisesRegex(StorageError, 'storage.blob_invalid'):
            self.evidence.load(record['event_id'], binding=self.binding)
