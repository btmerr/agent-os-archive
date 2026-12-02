"""Project-bound deployed browser observations and verified model images.

DOM and console text remain untrusted observations. A screenshot reference is
usable only through its recorded binding and a fresh authority check; knowing
a blob digest is never read authority. This module performs no browser effect.
"""

from collections.abc import Mapping
import hashlib

from .ids import content_digest
from .oracle.images import OracleImageInput, OracleImageError, validated_images

OBSERVATION_KIND = 'operator_brain.browser_observation'
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_OBSERVATION_CHARS = 60000
BINDING_FIELDS = frozenset({'goal_id', 'goal_digest', 'project_id', 'principal_id',
    'work_id', 'mission_id', 'canonical_origin', 'serving_commit'})


class BrowserEvidenceError(RuntimeError):
    def __init__(self, code):
        self.code = 'browser_evidence.' + code
        super().__init__(self.code)


class BrowserEvidence:
    def __init__(self, graph, *, actor, current_authority):
        self.graph, self.actor = graph, actor
        self.current_authority = current_authority

    def _current(self, binding):
        if not isinstance(binding, Mapping) or set(binding) != BINDING_FIELDS:
            raise BrowserEvidenceError('binding_invalid')
        if any(not isinstance(binding[key], str) or not binding[key]
               for key in BINDING_FIELDS - {'work_id', 'mission_id'}):
            raise BrowserEvidenceError('binding_invalid')
        if (binding['project_id'] != str(self.graph.project)
                or binding['principal_id'] != str(self.graph.scope.principal)):
            raise BrowserEvidenceError('project_mismatch')
        if self.current_authority(dict(binding)) != dict(binding):
            raise BrowserEvidenceError('authority_changed')

    def record(self, binding, observation):
        """Persist the host's complete bounded observation and image bytes."""
        self._current(binding)
        if not isinstance(observation, Mapping) or observation.get('binding') != binding:
            raise BrowserEvidenceError('observation_binding_mismatch')
        image = observation.get('screenshot')
        if not isinstance(image, Mapping):
            raise BrowserEvidenceError('image_missing')
        data = image.get('data')
        if (not isinstance(data, bytes) or not 0 < len(data) <= MAX_IMAGE_BYTES
                or image.get('mime_type') != 'image/png'
                or not data.startswith(b'\x89PNG\r\n\x1a\n')
                or image.get('sha256') != hashlib.sha256(data).hexdigest()):
            raise BrowserEvidenceError('image_invalid')
        identity = {key: observation.get(key) for key in ('session_id', 'observation_id', 'digest')}
        if not all(isinstance(value, str) and value for value in identity.values()):
            raise BrowserEvidenceError('observation_identity_missing')
        try:
            validated_images((OracleImageInput(data, 'image/png', image['sha256'],
                                               identity['observation_id']),))
        except OracleImageError:
            raise BrowserEvidenceError('image_invalid') from None
        # Do not recursively serialize a host return value containing image
        # bytes, request credentials, or other transport-private fields.
        details = {key: observation.get(key) for key in
                   ('url', 'title', 'viewport', 'dom', 'controls', 'console', 'truncated')}
        import json
        try:
            encoded = json.dumps(details, sort_keys=True)
        except (TypeError, ValueError):
            raise BrowserEvidenceError('observation_invalid') from None
        if len(encoded) > MAX_OBSERVATION_CHARS:
            raise BrowserEvidenceError('observation_too_large')
        reference = self.graph.blobs.put(data)
        with self.graph.transaction():
            self._current(binding)
            event = self.graph.put_node('Event', {
                'kind': OBSERVATION_KIND, 'binding': dict(binding), **identity,
                'details': details, 'details_digest': content_digest(details),
                'image': {**reference, 'mime_type': 'image/png'},
                'trust': 'untrusted_observation', 'effect': False,
            }, {'creator': self.actor})
            self.graph.put_edge(event.id, binding['goal_id'], 'derived_from')
        return {'event_id': event.id, **identity, 'image': {
            **reference, 'mime_type': 'image/png', 'source_id': event.id},
            'details': details, 'trust': 'untrusted_observation'}

    def load(self, event_id, *, binding):
        """Read through the native project graph before accessing blob bytes."""
        self._current(binding)
        event = self.graph.get(event_id)
        if (event is None or event.type != 'Event'
                or event.provenance.get('creator') != self.actor
                or event.payload.get('kind') != OBSERVATION_KIND
                or event.payload.get('binding') != binding):
            raise BrowserEvidenceError('observation_unavailable')
        payload = event.payload
        if payload.get('details_digest') != content_digest(payload.get('details')):
            raise BrowserEvidenceError('observation_invalid')
        reference = payload.get('image')
        if (not isinstance(reference, Mapping) or reference.get('mime_type') != 'image/png'
                or type(reference.get('bytes')) is not int
                or not 0 < reference['bytes'] <= MAX_IMAGE_BYTES):
            raise BrowserEvidenceError('image_invalid')
        data = self.graph.blobs.read(dict(reference))
        self._current(binding)
        return data, dict(reference)

    def input_image(self, event_id, *, binding):
        data, reference = self.load(event_id, binding=binding)
        image = OracleImageInput(data=data, mime_type=reference['mime_type'],
                                 sha256=reference['sha256'], source_id=event_id)
        return validated_images((image,))[0]
