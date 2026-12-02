"""Owner-authorized native connector registry with restore-epoch fencing."""

from contextlib import contextmanager

from agentos import connector_devices as devices
from .database import StorageError, require_project
from .graph import GraphStore
from .launch_reservations import epoch
from . import connector_history as history


def device(row):
    if row is None or row['body']['removed']:
        raise devices.DeviceUnavailable('connector device is unavailable')
    return devices.ConnectorDevice(**{key: row['body'][key] for key in devices.ConnectorDevice.__dataclass_fields__})


class PostgresConnectorRegistry:
    def __init__(self, graph, *, clock=devices._utc_now):
        self.graph, self.clock = graph, clock
        with graph.database.transaction(graph.scope) as conn:
            require_project(conn, graph.scope, graph.project)
            self.epoch = epoch(conn, graph.scope, graph.project)

    @contextmanager
    def access(self, *, write=False):
        with self.graph.database.transaction(self.graph.scope) as conn:
            require_project(conn, self.graph.scope, self.graph.project, write=write)
            if write:
                role = conn.execute("SELECT role FROM memberships WHERE workspace_id=%s AND project_id=%s AND principal_id=%s",
                    (self.graph.scope.workspace, self.graph.project, self.graph.scope.principal)).fetchone()
                if role is None or role['role'] != 'owner':
                    raise StorageError('storage.connector_owner_required')
            if epoch(conn, self.graph.scope, self.graph.project) != self.epoch:
                raise StorageError('storage.connector_worker_fenced')
            yield GraphStore(conn, self.graph.scope, self.graph.project, project_only=True)

    @property
    def provenance(self):
        return {'creator': str(self.graph.scope.principal)}

    def register(self, identity, public_key, metadata=None, *, expires_at=None, actor='connector-owner'):
        identity, key, metadata, registered, expiry, _ = devices.registration_values(
            identity=identity, public_key=public_key, metadata=metadata, expires_at=expires_at,
            actor=str(self.graph.scope.principal), now=self.clock())
        with self.access(write=True) as tx:
            existing = history.get(tx, 'device', identity)
            if existing and not existing['body']['removed']:
                current = device(existing)
                if (current.public_key, current.metadata, current.expires_at) == (key, metadata, expiry):
                    return current
                raise devices.ConnectorDeviceError('device identity is already registered')
            body = dict(identity=identity, public_key=key, metadata=metadata,
                        registered_at=devices._timestamp(registered), expires_at=expiry)
            evidence = tx.put_node('Evidence', {'kind': devices.REGISTRATION_KIND, **body}, self.provenance)
            body.update(registration_evidence_id=evidence.id, paired_at=None, pairing_answer_id=None,
                        revoked_at=None, revocation_evidence_id=None, removed=False)
            history.record(tx, 'device', identity, identity, evidence.id, self.epoch, body)
            return device(history.get(tx, 'device', identity))

    def issue_pairing_challenge(self, identity, *, ttl_seconds=300, actor='agentos'):
        from .connector_pairing import issue
        return issue(self, identity, ttl_seconds=ttl_seconds)

    def answer_pairing(self, decision_id, *, choice, signature=None, owner='owner'):
        from .connector_pairing import answer
        return answer(self, decision_id, choice=choice, signature=signature)

    def revoke(self, identity, *, owner='owner', reason='owner_revoked'):
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 256:
            raise devices.ConnectorDeviceError('revocation reason is invalid')
        with self.access(write=True) as tx:
            row = history.get(tx, 'device', identity)
            current = device(row)
            if current.revoked_at:
                return current
            now = devices._timestamp(devices._as_utc(self.clock()))
            evidence = tx.put_node('Evidence', dict(kind=devices.REVOCATION_KIND, identity=identity,
                reason=reason, revoked_at=now, registration_evidence_id=current.registration_evidence_id), self.provenance)
            tx.put_edge(evidence.id, current.registration_evidence_id, 'derived_from')
            history.record(tx, 'device', identity, identity, row['evidence_id'], row['epoch'],
                {**row['body'], 'revoked_at': now, 'revocation_evidence_id': evidence.id})
            history.consume_pending(tx, identity, now, 'revoked')
            return device(history.get(tx, 'device', identity))

    def remove(self, identity, *, owner='owner'):
        with self.access(write=True) as tx:
            row = history.get(tx, 'device', identity)
            if row is None or row['body']['removed']:
                return False
            current = device(row)
            now = devices._timestamp(devices._as_utc(self.clock()))
            evidence = tx.put_node('Evidence', dict(kind=devices.REMOVAL_KIND, identity=identity,
                removed_at=now, registration_evidence_id=current.registration_evidence_id,
                was_revoked=current.revoked_at is not None), self.provenance)
            tx.put_edge(evidence.id, current.registration_evidence_id, 'derived_from')
            history.record(tx, 'device', identity, identity, row['evidence_id'], row['epoch'],
                {**row['body'], 'removed': True, 'removal_evidence_id': evidence.id})
            history.consume_pending(tx, identity, now, 'removed')
            return True

    def require_eligible(self, identity):
        with self.access() as tx:
            row = history.get(tx, 'device', identity)
            current = device(row)
            if row['epoch'] != self.epoch or not current.eligible_at(devices._as_utc(self.clock())):
                raise devices.DeviceUnavailable('connector device is unavailable')
            return current

    def eligible(self, identity):
        try:
            self.require_eligible(identity)
            return True
        except devices.DeviceUnavailable:
            return False
