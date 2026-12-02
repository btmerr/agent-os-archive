"""Synthetic authenticator for real verifier tests; no browser or real credential."""

import base64
import hashlib
import json
import secrets


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b'=').decode()


class Authenticator:
    def __init__(self, account, *, backup=True):
        from cryptography.hazmat.primitives.asymmetric import ec
        import cbor2
        self.account, self.backup = account, backup
        self.ident = secrets.token_bytes(32)
        self.key = ec.generate_private_key(ec.SECP256R1())
        public = self.key.public_key().public_numbers()
        self.public = cbor2.dumps({1:2,3:-7,-1:1,-2:public.x.to_bytes(32,'big'),-3:public.y.to_bytes(32,'big')})

    def client(self, challenge, *, registration, origin, **extra):
        return json.dumps(dict(type='webauthn.create' if registration else 'webauthn.get',
                              origin=origin,challenge=b64(challenge),**extra),separators=(',',':')).encode()

    def data(self, rp_id, count, uv, *, registration, backed_up=False):
        flags = 1 | (4 if uv else 0) | (8 if self.backup else 0) | (16 if backed_up else 0) | (64 if registration else 0)
        value = hashlib.sha256(rp_id.encode()).digest()+bytes([flags])+count.to_bytes(4,'big')
        if registration:
            value += bytes(16)+len(self.ident).to_bytes(2,'big')+self.ident+self.public
        return value

    def registration(self, challenge, *, origin='https://login.example.test', rp_id='example.test', uv=True, count=0, **extra):
        import cbor2
        client = self.client(challenge,registration=True,origin=origin,**extra)
        attestation = cbor2.dumps(dict(fmt='none',attStmt={},authData=self.data(rp_id,count,uv,registration=True)))
        return dict(id=b64(self.ident),rawId=b64(self.ident),type='public-key',
                    response=dict(clientDataJSON=b64(client),attestationObject=b64(attestation)))

    def assertion(self, challenge, *, origin='https://login.example.test', rp_id='example.test', uv=True, count=0,
                  handle=True, backed_up=False, **extra):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        client = self.client(challenge,registration=False,origin=origin,**extra)
        data = self.data(rp_id,count,uv,registration=False,backed_up=backed_up)
        signature = self.key.sign(data+hashlib.sha256(client).digest(),ec.ECDSA(hashes.SHA256()))
        return dict(id=b64(self.ident),rawId=b64(self.ident),type='public-key',response=dict(clientDataJSON=b64(client),
            authenticatorData=b64(data),signature=b64(signature),userHandle=b64(self.account.bytes) if handle else None))
