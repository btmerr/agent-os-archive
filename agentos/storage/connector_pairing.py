"""Signed pairing challenges bind owner, project, registration and restore epoch."""

from datetime import timedelta
from secrets import token_urlsafe

from agentos import connector_devices as devices
from agentos.ids import canonical_json
from .connector_registry import device
from . import connector_history as history


def issue(registry, identity, *, ttl_seconds):
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 3600:
        raise devices.ConnectorDeviceError('pairing challenge TTL must be 1 through 3600 seconds')
    with registry.access(write=True) as tx:
        now = devices._as_utc(registry.clock())
        row = history.get(tx, 'device', identity)
        current = device(row)
        if current.revoked_at or (current.expires_at and now >= devices._parse_time(current.expires_at)):
            raise devices.DeviceUnavailable('connector device is unavailable')
        if current.paired_at and row['epoch'] == registry.epoch:
            raise devices.ConnectorDeviceError('connector device is already paired')
        expires = now + timedelta(seconds=ttl_seconds)
        if current.expires_at:
            expires = min(expires, devices._parse_time(current.expires_at))
        expires = devices._timestamp(expires)
        challenge = canonical_json(dict(domain='agentos.connector_device.pairing.v2',
            workspace=str(tx.scope.workspace), project=str(tx.project), epoch=registry.epoch,
            registration_evidence_id=current.registration_evidence_id,
            identity=identity, nonce=token_urlsafe(32), expires_at=expires))
        decision = tx.put_node('Decision', dict(kind=devices.PAIRING_KIND, identity=identity,
            challenge=challenge, expires_at=expires, title='Pair connector device?',
            question='Approve this customer-owned connector device after it proves possession of its private key?',
            options=['approve', 'reject'], owner_required=True), registry.provenance)
        tx.put_edge(decision.id, current.registration_evidence_id, 'decides')
        history.consume_pending(tx, identity, devices._timestamp(now), 'superseded')
        history.record(tx, 'challenge', decision.id, identity, decision.id, registry.epoch,
            dict(challenge=challenge, expires_at=expires, registration_evidence_id=current.registration_evidence_id,
                 consumed_at=None, result=None))
        return devices.PairingChallenge(decision.id, identity, challenge, expires)


def refusal(registry, tx, row, current, now, signature, choice):
    body = row['body']
    if body['consumed_at'] is not None:
        return 'replayed'
    if row['epoch'] != registry.epoch:
        return 'restored'
    if current is None or current['body']['removed']:
        return 'removed'
    registered = device(current)
    if registered.registration_evidence_id != body['registration_evidence_id']:
        return 'registration_changed'
    if registered.revoked_at:
        return 'revoked'
    if now >= devices._parse_time(body['expires_at']) or (registered.expires_at and now >= devices._parse_time(registered.expires_at)):
        return 'expired'
    decision = tx.require(row['key'])
    if (decision.type != 'Decision' or decision.payload.get('kind') != devices.PAIRING_KIND
            or decision.payload.get('challenge') != body['challenge']
            or decision.payload.get('identity') != row['identity']
            or decision.payload.get('expires_at') != body['expires_at']
            or list(decision.payload.get('options', ())) != ['approve', 'reject']
            or decision.payload.get('owner_required') is not True):
        return 'decision_mismatch'
    bindings = tx.neighbors(decision.id, edge_type='decides', limit=2)
    if len(bindings) != 1 or bindings[0][1].id != registered.registration_evidence_id:
        return 'registration_mismatch'
    if choice == 'approve':
        try:
            devices._verify_signature(registered.public_key, signature, body['challenge'].encode())
        except devices.PairingRejected:
            return 'invalid_signature'
    return None


def answer(registry, decision_id, *, choice, signature):
    if choice not in ('approve', 'reject'):
        raise devices.ConnectorDeviceError('pairing choice is invalid')
    with registry.access(write=True) as tx:
        row = history.get(tx, 'challenge', decision_id)
        if row is None:
            raise devices.PairingRejected('pairing challenge is unavailable')
        now = devices._as_utc(registry.clock())
        current = history.get(tx, 'device', row['identity'])
        reason = refusal(registry, tx, row, current, now, signature, choice)
        timestamp = devices._timestamp(now)
        if reason:
            if row['body']['consumed_at'] is None:
                history.consume(tx, row, timestamp, reason)
            devices._pairing_attempt(tx, decision_id, row['identity'], reason, choice)
        else:
            payload = dict(kind=devices.PAIRING_KIND, identity=row['identity'], decision_id=decision_id, choice=choice)
            if choice == 'approve':
                payload['proof'] = 'verified_public_key_signature'
            evidence = tx.put_node('Answer', payload, registry.provenance)
            tx.put_edge(evidence.id, decision_id, 'answers')
            history.consume(tx, row, timestamp, 'approved' if choice == 'approve' else 'rejected')
            if choice == 'approve':
                history.record(tx, 'device', row['identity'], row['identity'], current['evidence_id'], registry.epoch,
                    {**current['body'], 'paired_at': timestamp, 'pairing_answer_id': evidence.id})
            result = device(history.get(tx, 'device', row['identity']))
    # A denial consumes the challenge and records evidence before reporting it.
    if reason:
        raise devices.PairingRejected('pairing rejected: ' + reason)
    return result
