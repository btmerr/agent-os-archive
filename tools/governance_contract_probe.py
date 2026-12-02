#!/usr/bin/env python3
"""Read-only JSON probe for private governance acceptance; synthetic inputs only.

The trusted parent supplies inputs and compares exact output. The candidate
does not import or read the private suite or its expected results.
"""

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentos import governance_contracts as contracts
from agentos import governance_audit as audit
from agentos.governance_authorization import authorize

VALIDATORS = {name: getattr(contracts, name) for name in ('subject', 'rule', 'decision', 'approval')}
VALIDATORS.update(event=audit.event, checkpoint=audit.checkpoint)
FIELDS = ('result', 'reason', 'quorum', 'required_capabilities', 'step_up_seconds', 'break_glass')
STORAGE_MODES = ('state_projection', 'state_replay', 'storage_event')
PASSKEY_MODES = ('passkey_registration', 'passkey_authentication')
OWNER_MODES = ('signed_checkpoint', 'auth_csrf')


def passkey_probe(mode, value):
    """Decode synthetic wire fields; invoke the real pinned protocol adapter."""
    from uuid import UUID
    from agentos import governance_webauthn as edge
    rp = edge.RelyingParty(**value['rp'])
    challenge = bytes.fromhex(value['challenge'])
    if mode == 'passkey_registration':
        result = edge.register(rp,value['response'],challenge)
        return dict(credential_id=result.credential_id.hex(),public_key=result.public_key.hex(),
                    sign_count=result.sign_count,backup_eligible=result.backup_eligible,backed_up=result.backed_up)
    stored = dict(value['stored'])
    stored.update(credential_id=bytes.fromhex(stored['credential_id']),public_key=bytes.fromhex(stored['public_key']))
    return edge.authenticate(rp,value['response'],challenge,account=UUID(value['account']),stored=edge.Passkey(**stored))


def storage_probe(mode, value):
    """Expose production pure functions; expected results stay in the parent.

    Projection accepts a JSON row. Replay accepts a list of event change lists.
    Event validation accepts body, typed-row fields (ISO recorded_at), control,
    previous_hash and expected_position; only the DB timestamp is decoded here.
    """
    from datetime import datetime
    import hashlib
    from agentos.ids import canonical_json
    from agentos.storage import governance_rows, governance_recovery, governance_journal
    if mode == 'state_projection':
        return governance_rows.projection(value)
    if mode == 'state_replay':
        states = {}
        for changes in value:
            governance_recovery._transition(states, changes)
        return {'states': states}
    row = {**value['row'], 'recorded_at': datetime.fromisoformat(value['row']['recorded_at'])}
    digest = hashlib.sha256(value['previous_hash'].encode('ascii') + canonical_json(value['body']).encode('utf-8')).hexdigest()
    return {'valid': governance_journal.valid_event(value['body'], row, value['control'], value['expected_position'], digest)}


def owner_probe(mode, value):
    """Invoke signing and request binding with synthetic public inputs only."""
    if mode == 'signed_checkpoint':
        from agentos.governance_signing import verify_checkpoint
        return verify_checkpoint(value['checkpoint'],trusted_public_key=value['trusted_public_key'])
    from email.message import Message
    from types import SimpleNamespace
    from agentos.governance_http_transport import check_csrf
    headers = Message()
    for name, content in value['headers']:
        headers[name] = content
    check_csrf(SimpleNamespace(headers=headers),value['key'],value['context'],value['cookie'])
    return {'valid': True}


def probe(mode, value):
    from agentos.storage.database import StorageError
    try:
        if mode in OWNER_MODES:
            return owner_probe(mode, value)
        if mode in PASSKEY_MODES:
            return passkey_probe(mode, value)
        if mode in STORAGE_MODES:
            return storage_probe(mode, value)
        if mode == 'authorize':
            result = authorize(**value)
            return {field: result[field] for field in FIELDS}
        VALIDATORS[mode](value)
        return {'valid': True}
    except (ValueError, StorageError) as exc:
        return {'error': str(exc)}


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('authorize', 'batch', *VALIDATORS, *STORAGE_MODES, *PASSKEY_MODES, *OWNER_MODES))
    parser.add_argument('input', nargs='+', help='JSON objects containing synthetic contract data')
    args = parser.parse_args(argv)
    if args.mode != 'batch' and len(args.input) != 1:
        parser.error('single-contract modes require one JSON object')
    for raw in args.input:
        value = json.loads(raw)
        result = probe(value['mode'], value['input']) if args.mode == 'batch' else probe(args.mode, value)
        print(json.dumps(result, sort_keys=True, separators=(',', ':')))


if __name__ == '__main__':
    main()
