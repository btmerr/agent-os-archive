"""Local Ed25519 identity and signed installation-head observations."""

import hashlib
from .ids import canonical_json


def new_key():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes_raw()
    return dict(private_key=private.private_bytes_raw().hex(),public_key=public.hex(),
                key_id='sha256:'+hashlib.sha256(public).hexdigest())


def identity(key):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    private = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(key['private_key']))
    public = private.public_key().public_bytes_raw()
    expected = dict(public_key=public.hex(),key_id='sha256:'+hashlib.sha256(public).hexdigest())
    if any(key[name]!=value for name,value in expected.items()):
        raise ValueError('governance.signing_identity_mismatch')
    return private,expected


def checkpoint(key, head):
    private, public = identity(key)
    body = dict(schema='agentos.governance.initial_checkpoint.v1',head=head,**public,
                assurance='recorded-installation-chain-head; freshness requires an independently retained checkpoint')
    return dict(body=body,signature=private.sign(canonical_json(body).encode()).hex())


def verify_checkpoint(value, *, trusted_public_key):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.exceptions import InvalidSignature
    try:
        body = value['body']
        public = bytes.fromhex(trusted_public_key)
        if (body['schema']!='agentos.governance.initial_checkpoint.v1' or body['public_key']!=trusted_public_key
                or body['key_id']!='sha256:'+hashlib.sha256(public).hexdigest()):
            raise ValueError()
        Ed25519PublicKey.from_public_bytes(public).verify(bytes.fromhex(value['signature']),canonical_json(body).encode())
    except (InvalidSignature,ValueError,TypeError,KeyError):
        raise ValueError('governance.checkpoint_invalid') from None
    return body['head']
