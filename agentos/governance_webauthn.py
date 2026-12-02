"""First-party passkey protocol edge. Verification never issues authority.

Callers supply persisted, trusted ceremony/credential state. Only a database
transaction may consume a challenge and turn this evidence into a session.
"""

from dataclasses import dataclass
import ipaddress
import json
import re
from urllib.parse import urlsplit
from uuid import UUID


class AuthenticationError(ValueError):
    def __init__(self, code='authentication_failed'):
        self.code = code
        super().__init__('governance.' + code)


@dataclass(frozen=True)
class RelyingParty:
    origin: str
    rp_id: str

    def __post_init__(self):
        if type(self.origin) is not str or type(self.rp_id) is not str:
            raise ValueError('governance.invalid_relying_party')
        parsed = urlsplit(self.origin)
        labels = self.rp_id.split('.')
        if (type(self.origin) is not str or type(self.rp_id) is not str
                or parsed.scheme != 'https' or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment
                or not parsed.hostname or len(self.rp_id) > 253 or len(labels) < 2
                or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', x) for x in labels)
                or not (parsed.hostname == self.rp_id or parsed.hostname.endswith('.' + self.rp_id))
                or self.origin != 'https://' + parsed.hostname + (':' + str(parsed.port) if parsed.port else '')):
            raise ValueError('governance.invalid_relying_party')
        try:
            ipaddress.ip_address(self.rp_id)
        except ValueError:
            return
        raise ValueError('governance.invalid_relying_party')


@dataclass(frozen=True)
class Passkey:
    credential_id: bytes
    public_key: bytes
    sign_count: int
    backup_eligible: bool
    backed_up: bool


def _library():
    from .governance_webauthn_dependency import load
    return load()


def _challenge(value):
    if type(value) is not bytes or len(value) != 32:
        raise ValueError('governance.invalid_challenge')
    return value


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise AuthenticationError()
        result[key] = value
    return result


def _credential(value, *, registration):
    """Bound input before parsing; inspect but never rewrite signed client bytes."""
    from webauthn.helpers import parse_registration_credential_json, parse_authentication_credential_json
    from webauthn.helpers.exceptions import WebAuthnException
    try:
        if type(value) is not dict or len(json.dumps(value, allow_nan=False).encode()) > 65536:
            raise AuthenticationError()
        parser = parse_registration_credential_json if registration else parse_authentication_credential_json
        parsed = parser(value)
        client = json.loads(parsed.response.client_data_json, object_pairs_hook=_unique)
        if (type(client) is not dict or client.get('crossOrigin', False) is not False
                or 'topOrigin' in client or not 1 <= len(parsed.raw_id) <= 1024):
            raise AuthenticationError()
        return parsed
    except (WebAuthnException, ValueError, TypeError, KeyError, AttributeError, RecursionError, UnicodeError):
        raise AuthenticationError() from None


def registration_options(rp, account, challenge, *, exclude=()):
    library = _library()
    from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, ResidentKeyRequirement,
        UserVerificationRequirement, PublicKeyCredentialDescriptor)
    if not isinstance(account, UUID):
        raise ValueError('governance.invalid_identity')
    options = library.generate_registration_options(rp_id=rp.rp_id, rp_name='Agent OS',
        user_id=account.bytes, user_name=account.hex, challenge=_challenge(challenge), timeout=300000,
        authenticator_selection=AuthenticatorSelectionCriteria(resident_key=ResidentKeyRequirement.REQUIRED,
            require_resident_key=True, user_verification=UserVerificationRequirement.REQUIRED),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=item) for item in exclude])
    return json.loads(library.options_to_json(options))


def authentication_options(rp, challenge):
    library = _library()
    from webauthn.helpers.structs import UserVerificationRequirement
    return json.loads(library.options_to_json(library.generate_authentication_options(
        rp_id=rp.rp_id, challenge=_challenge(challenge), timeout=300000,
        user_verification=UserVerificationRequirement.REQUIRED)))


def credential_id(value):
    """An unverified lookup key, never an authenticated identity."""
    _library()
    return _credential(value, registration=False).raw_id


def register(rp, credential, challenge):
    library = _library()
    from webauthn.helpers.exceptions import WebAuthnException
    parsed = _credential(credential, registration=True)
    try:
        verified = library.verify_registration_response(credential=parsed, expected_challenge=_challenge(challenge),
            expected_rp_id=rp.rp_id, expected_origin=rp.origin, require_user_presence=True, require_user_verification=True)
    except (WebAuthnException, ValueError, TypeError, KeyError):
        raise AuthenticationError() from None
    return Passkey(verified.credential_id, verified.credential_public_key, verified.sign_count,
                   verified.credential_device_type.value == 'multi_device', verified.credential_backed_up)


def authenticate(rp, credential, challenge, *, account, stored, discoverable=True):
    library = _library()
    from webauthn.helpers.exceptions import WebAuthnException
    parsed = _credential(credential, registration=False)
    handle = parsed.response.user_handle
    if (parsed.raw_id != stored.credential_id or not isinstance(account, UUID)
            or (handle is None and discoverable) or (handle is not None and handle != account.bytes)
            or type(stored.sign_count) is not int or not 0 <= stored.sign_count <= 0xffffffff):
        raise AuthenticationError()
    try:
        # Verify every signature first. The locked-state caller handles counter
        # risk explicitly instead of treating a pre-signature library error as proof.
        verified = library.verify_authentication_response(credential=parsed, expected_challenge=_challenge(challenge),
            expected_rp_id=rp.rp_id, expected_origin=rp.origin, credential_public_key=stored.public_key,
            credential_current_sign_count=0, require_user_verification=True)
    except (WebAuthnException, ValueError, TypeError, KeyError):
        raise AuthenticationError() from None
    eligible = verified.credential_device_type.value == 'multi_device'
    if eligible != stored.backup_eligible:
        raise AuthenticationError()
    counter_risk = ((verified.new_sign_count != 0 or stored.sign_count != 0)
                    and verified.new_sign_count <= stored.sign_count)
    return {'sign_count': max(stored.sign_count, verified.new_sign_count),
            'backed_up': verified.credential_backed_up, 'counter_risk': counter_risk}
