"""Encrypt a sealed recovery checkpoint and upload it to S3-compatible object storage.

Plan stage 4 (owner decision 3, 2026-09-30): every checkpoint that
``recovery_checkpoint.export`` seals is encrypted on this host before any
byte leaves it, then written to a Backblaze B2 bucket through B2's
S3-compatible endpoint. The code speaks plain S3, so any S3 endpoint works.

Encryption is AES-256-GCM from the ``cryptography`` package Agent OS already
depends on. One object per checkpoint member plus ``manifest.json``, each as
``AOSCKPT1`` (8 bytes) || nonce (12 bytes) || ciphertext+tag. The member's
relative path is the GCM associated data, so a ciphertext cannot be moved
under another member's key without the decryption failing.

A destination is the string ``b2://<bucket>/<prefix>``. Endpoint, region,
the bucket-scoped key id and application key, and the base64 32-byte data
key all live in one owner-controlled escrow JSON file that postgres.json
names (``checkpoint_upload.escrow_file``), read through
``runtime.private_text`` so a file readable by group or others is refused.
Nothing is read from the environment or the repository. No credential or
key byte reaches a log line or an exception: every failure is a StorageError
with a stable code plus, at most, method, host, bucket, object key and HTTP
status.

Requests are signed with AWS Signature Version 4 implemented here on the
standard library. ``sign_request`` is pure so it can be checked against the
vector AWS publishes.
"""

from __future__ import annotations

import base64
import binascii
import datetime as _dt
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .database import StorageError
from .recovery_checkpoint import SCHEMA as CHECKPOINT_SCHEMA, CheckpointVerificationError, verify
from .runtime import private_text, read_config, selected_config

RECEIPT_SCHEMA = 'agentos.checkpoint-upload-receipt.v1'
RECEIPT_FILE = 'checkpoint-upload.json'
ENCRYPTION = 'aes-256-gcm.v1'
POLICY_KEY = 'checkpoint.upload_after_export'
RPO_SECONDS = 30 * 60
MAGIC = b'AOSCKPT1'
NONCE_BYTES = 12
TAG_BYTES = 16
KEY_BYTES = 32
OVERHEAD = len(MAGIC) + NONCE_BYTES + TAG_BYTES
ESCROW_FIELDS = ('endpoint', 'region', 'bucket', 'key_id', 'application_key', 'encryption_key')
# Each distinct file is one object named by its sha256 under <prefix>objects/;
# a checkpoint is its manifest plus an index of every sealed file's digest.
LAYOUT = 'content-addressed.v1'
OBJECTS = 'objects/'
INDEX = 'index.json'
UPLOAD_WORKERS = 8
# Seconds between attempts of one request (five attempts in all); only
# connection failures and these statuses are retried.
RETRY_DELAYS = (2, 5, 15, 30)
TRANSIENT_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
# Eight parallel PUTs share the host's uplink: on jammy's 3.5 MB/s a 151 MB git
# bundle gets about 0.44 MB/s and needs about 340 s, so a fixed 120 s timeout
# failed every attempt (2026-10-09). Allow 120 s plus 50 KB/s for the body.
PUT_FLOOR_BYTES_PER_SECOND = 50_000


def put_timeout(size):
    return 120 + size / PUT_FLOOR_BYTES_PER_SECOND


def object_key(prefix, digest):
    return f'{prefix}{OBJECTS}{digest}'


def object_name(digest):
    """GCM associated data for a stored file: its digest, so an object cannot stand in for another."""
    return f'object:{digest}'
_BUCKET = re.compile(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]')
_PREFIX = re.compile(r'(?:[A-Za-z0-9._-]+/)*')
_REGION = re.compile(r'[a-z0-9-]{1,32}')
_KEY_TEXT = re.compile(r'[\x21-\x7e]{1,256}')
_SLUG_UNSAFE = re.compile(r'[^A-Za-z0-9._-]')
_LOOPBACK = {'127.0.0.1', 'localhost', '::1'}
_log = logging.getLogger(__name__)


class UploadError(StorageError):
    """One refused or unreachable object-storage request; never carries header or body text."""

    def __init__(self, code, *, method, host, key, status=None):
        self.code, self.method, self.host, self.key, self.status = code, method, host, key, status
        where = f'{method} {host} {key}' + (f' -> {status}' if status is not None else '')
        super().__init__(f'{code}: {where}')


def generate_encryption_key():
    """A fresh base64 32-byte data key for the escrow file's ``encryption_key``."""
    return base64.b64encode(secrets.token_bytes(KEY_BYTES)).decode('ascii')


def parse_destination(destination):
    """Split ``b2://<bucket>/<prefix>`` into its bucket and prefix (prefix empty or ending in '/')."""
    if not isinstance(destination, str):
        raise StorageError('storage.checkpoint_upload_destination_invalid')
    parts = urllib.parse.urlsplit(destination)
    prefix = parts.path[1:] if parts.path.startswith('/') else parts.path
    if (parts.scheme != 'b2' or parts.query or parts.fragment or parts.username is not None
            or parts.port is not None or not _BUCKET.fullmatch(parts.netloc or '')
            or not _PREFIX.fullmatch(prefix)):
        raise StorageError('storage.checkpoint_upload_destination_invalid')
    return parts.netloc, prefix


def _escrow(escrow_file):
    """Read and validate the private escrow JSON; return (public endpoint facts, credentials, data key)."""
    if not isinstance(escrow_file, (str, Path)) or not Path(escrow_file).is_absolute():
        raise StorageError('storage.checkpoint_upload_escrow_invalid')
    try:
        raw = json.loads(private_text(Path(escrow_file)))
    except (StorageError, json.JSONDecodeError):
        raise StorageError('storage.checkpoint_upload_escrow_unavailable') from None
    if not isinstance(raw, dict) or any(not isinstance(raw.get(k), str) or not raw[k] for k in ESCROW_FIELDS):
        raise StorageError('storage.checkpoint_upload_escrow_invalid')
    endpoint = urllib.parse.urlsplit(raw['endpoint'])
    if (endpoint.scheme not in ('https', 'http') or not endpoint.hostname or endpoint.path not in ('', '/')
            or endpoint.query or endpoint.fragment or not _REGION.fullmatch(raw['region'])
            or not _BUCKET.fullmatch(raw['bucket']) or not _KEY_TEXT.fullmatch(raw['key_id'])
            or not _KEY_TEXT.fullmatch(raw['application_key'])):
        raise StorageError('storage.checkpoint_upload_escrow_invalid')
    if endpoint.scheme == 'http' and endpoint.hostname not in _LOOPBACK:
        raise StorageError('storage.checkpoint_upload_endpoint_insecure')
    try:
        key = base64.b64decode(raw['encryption_key'], validate=True)
    except (binascii.Error, ValueError):
        key = b''
    if len(key) != KEY_BYTES:
        raise StorageError('storage.checkpoint_upload_key_invalid')
    public = {'endpoint': raw['endpoint'].rstrip('/'), 'host': endpoint.netloc,
              'region': raw['region'], 'bucket': raw['bucket']}
    return public, (raw['key_id'], raw['application_key']), key


def _resolve(destination, escrow_file):
    """Bind a b2:// destination to its escrow; the bucket must be the one the key is scoped to."""
    bucket, prefix = parse_destination(destination)
    public, credentials, key = _escrow(escrow_file)
    if public['bucket'] != bucket:
        raise StorageError('storage.checkpoint_upload_bucket_mismatch')
    return {**public, 'prefix': prefix, 'destination': destination}, credentials, key


def encrypt(key, name, plaintext):
    """AES-256-GCM seal of one member body, bound to its relative path."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(NONCE_BYTES)
    return MAGIC + nonce + AESGCM(key).encrypt(nonce, plaintext, name.encode('utf-8'))


def decrypt(key, name, blob):
    """Inverse of encrypt; fails closed on a wrong key, wrong path or any changed byte."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if len(blob) < OVERHEAD or blob[:len(MAGIC)] != MAGIC:
        raise StorageError('storage.checkpoint_upload_object_malformed')
    nonce = blob[len(MAGIC):len(MAGIC) + NONCE_BYTES]
    try:
        return AESGCM(key).decrypt(nonce, blob[len(MAGIC) + NONCE_BYTES:], name.encode('utf-8'))
    except InvalidTag:
        raise StorageError('storage.checkpoint_upload_object_tampered') from None


def _hmac(key, message):
    return hmac.new(key, message.encode('utf-8'), hashlib.sha256).digest()


def sign_request(*, method, path, headers, payload_hash, region, key_id, secret, amz_date, query=''):
    """AWS SigV4 Authorization header for one S3 request.

    ``headers`` are the lowercase header names and values that will be sent,
    including ``host``; all of them are signed. ``path`` is the decoded
    request path and ``query`` the already canonical query string.
    """
    canonical_headers = sorted((name.lower(), ' '.join(str(value).split())) for name, value in headers.items())
    signed = ';'.join(name for name, _ in canonical_headers)
    canonical_request = '\n'.join([
        method, urllib.parse.quote(path, safe='/-_.~'), query,
        ''.join(f'{name}:{value}\n' for name, value in canonical_headers), signed, payload_hash])
    scope = f'{amz_date[:8]}/{region}/s3/aws4_request'
    string_to_sign = '\n'.join(['AWS4-HMAC-SHA256', amz_date, scope,
                                hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()])
    signing_key = _hmac(_hmac(_hmac(_hmac(('AWS4' + secret).encode('utf-8'), amz_date[:8]), region),
                              's3'), 'aws4_request')
    signature = hmac.new(signing_key, string_to_sign.encode('utf-8'), hashlib.sha256).hexdigest()
    return f'AWS4-HMAC-SHA256 Credential={key_id}/{scope}, SignedHeaders={signed}, Signature={signature}'


class _Client:
    """Path-style S3 requests over urllib with SigV4; secrets stay in this object."""

    def __init__(self, resolved, credentials, *, opener=None, clock=None):
        self._resolved = resolved
        self._key_id, self._secret = credentials
        self._opener = opener or urllib.request.build_opener()
        self._clock = clock or (lambda: _dt.datetime.now(_dt.timezone.utc))
        self._sleep = time.sleep

    def request(self, method, key, body=b'', *, timeout=120, query=None):
        """One S3 request, retried with backoff on transient failures.

        B2 answers some requests with 500/503 and expects the client to retry;
        the first scheduled upload (2026-10-09 01:15 PT) stopped on one such 500
        after nine minutes. Each attempt is signed afresh. A refusal such as
        403 or 404 is never retried.
        """
        for delay in (*RETRY_DELAYS, None):
            try:
                return self._request_once(method, key, body, timeout=timeout, query=query)
            except UploadError as exc:
                transient = (exc.code == 'storage.checkpoint_upload_unreachable'
                             or exc.status in TRANSIENT_STATUSES)
                if delay is None or not transient:
                    raise
            self._sleep(delay)

    def _request_once(self, method, key, body=b'', *, timeout=120, query=None):
        resolved = self._resolved
        path = f"/{resolved['bucket']}/{key}" if key else f"/{resolved['bucket']}"
        payload_hash = hashlib.sha256(body).hexdigest()
        amz_date = self._clock().strftime('%Y%m%dT%H%M%SZ')
        signed_headers = {'host': resolved['host'], 'x-amz-content-sha256': payload_hash,
                          'x-amz-date': amz_date}
        canonical_query = '&'.join(f"{urllib.parse.quote(name, safe='-_.~')}={urllib.parse.quote(value, safe='-_.~')}"
                                   for name, value in sorted((query or {}).items()))
        authorization = sign_request(method=method, path=path, headers=signed_headers,
            payload_hash=payload_hash, region=resolved['region'], key_id=self._key_id,
            secret=self._secret, amz_date=amz_date, query=canonical_query)
        sent = {name: value for name, value in signed_headers.items() if name != 'host'}
        sent['Authorization'] = authorization
        url = resolved['endpoint'] + urllib.parse.quote(path, safe='/-_.~')
        request = urllib.request.Request(url + (f'?{canonical_query}' if canonical_query else ''),
            data=body if method == 'PUT' else None, method=method, headers=sent)
        try:
            with self._opener.open(request, timeout=timeout) as response:
                payload = response.read() if method == 'GET' else b''
                return response.status, payload, {name.lower(): value for name, value in response.headers.items()}
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.close()  # the response body may echo request details; never read or kept
            raise UploadError('storage.checkpoint_upload_rejected', method=method,
                              host=resolved['host'], key=key, status=status) from None
        except (urllib.error.URLError, OSError, ValueError):
            raise UploadError('storage.checkpoint_upload_unreachable', method=method,
                              host=resolved['host'], key=key) from None

    def list(self, prefix):
        """Every object key under ``prefix`` with its size (ListObjectsV2, all pages)."""
        import xml.etree.ElementTree as ElementTree
        found, token = {}, None
        while True:
            query = {'list-type': '2', 'prefix': prefix, 'max-keys': '1000'}
            if token:
                query['continuation-token'] = token
            _, payload, _ = self.request('GET', '', query=query)
            try:
                root = ElementTree.fromstring(payload)
            except ElementTree.ParseError:
                raise UploadError('storage.checkpoint_upload_listing_invalid', method='GET',
                                  host=self._resolved['host'], key=prefix) from None
            space = root.tag[:root.tag.index('}') + 1] if root.tag.startswith('{') else ''
            for item in root.iter(f'{space}Contents'):
                found[item.findtext(f'{space}Key')] = int(item.findtext(f'{space}Size') or 0)
            token = root.findtext(f'{space}NextContinuationToken')
            if root.findtext(f'{space}IsTruncated') != 'true' or not token:
                return found


def _slug(value):
    return _SLUG_UNSAFE.sub('-', str(value))[:80] or 'unknown'


def remote_prefix(prefix, manifest):
    """Object-key prefix for one checkpoint, derived from the manifest alone."""
    return f"{prefix}{_slug(manifest['exported_at'])}-{_slug(manifest['journal_head'])}/"


def _manifest(manifest):
    if isinstance(manifest, dict):
        document = manifest
    else:
        path = Path(manifest)
        path = path / 'manifest.json' if path.is_dir() else path
        try:
            document = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError) as exc:
            raise StorageError('storage.checkpoint_manifest_unavailable') from exc
    if (document.get('schema') != CHECKPOINT_SCHEMA or not isinstance(document.get('members'), dict)
            or not document['members']):
        raise StorageError('storage.checkpoint_manifest_invalid')
    return document


def upload(checkpoint_dir, destination, *, escrow_file, opener=None, clock=None):
    """Verify, encrypt and upload every member plus manifest.json; read the manifest back.

    ``destination`` is ``b2://<bucket>/<prefix>``; ``escrow_file`` names the
    private JSON holding endpoint, region, bucket, key id, application key
    and the base64 data key. Returns the receipt (time, digests, sizes,
    remote location). Raises before any request when the checkpoint fails
    local verification or the escrow file is missing, shared, or malformed.
    """
    from concurrent.futures import ThreadPoolExecutor
    from agentos.ids import utc_now
    from .checkpoint_delta import sealed_digests

    checkpoint_dir = Path(checkpoint_dir).resolve()
    manifest = verify(checkpoint_dir)
    index = sealed_digests(checkpoint_dir)
    resolved, credentials, key = _resolve(destination, escrow_file)
    client = _Client(resolved, credentials, opener=opener, clock=clock)
    prefix = remote_prefix(resolved['prefix'], manifest)

    # Content-addressed: each distinct file is stored once, so a later
    # checkpoint sends only what changed since any earlier upload.
    present = client.list(resolved['prefix'] + OBJECTS)
    wanted = {}
    for name, digest in sorted(index.items()):
        wanted.setdefault(digest, name)
    missing = [(digest, name) for digest, name in sorted(wanted.items())
               if present.get(object_key(resolved['prefix'], digest), 0) < OVERHEAD]

    def put(item):
        digest, name = item
        body = (checkpoint_dir / name).read_bytes()
        if hashlib.sha256(body).hexdigest() != digest:
            raise CheckpointVerificationError([{'member': name, 'problem': 'changed_during_upload'}])
        blob = encrypt(key, object_name(digest), body)
        client.request('PUT', object_key(resolved['prefix'], digest), blob, timeout=put_timeout(len(blob)))
        return len(body), len(blob)

    plaintext_bytes = ciphertext_bytes = 0
    with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as pool:
        for plain, sealed in pool.map(put, missing):
            plaintext_bytes += plain
            ciphertext_bytes += sealed
    manifest_bytes = (checkpoint_dir / 'manifest.json').read_bytes()
    index_bytes = json.dumps(index, sort_keys=True).encode('utf-8')
    client.request('PUT', prefix + INDEX, encrypt(key, INDEX, index_bytes))
    client.request('PUT', prefix + 'manifest.json', encrypt(key, 'manifest.json', manifest_bytes))
    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()

    remote = verify_remote(destination, checkpoint_dir, escrow_file=escrow_file, opener=opener, clock=clock)
    if remote['manifest_sha256'] != manifest_sha256:
        raise CheckpointVerificationError([{'member': 'manifest.json', 'problem': 'mismatch',
            'expected': manifest_sha256, 'observed': remote['manifest_sha256']}])
    _log.info('checkpoint upload verified: %d new of %d objects to %s %s%s', len(missing), len(wanted),
              resolved['host'], destination, prefix[len(resolved['prefix']):])
    return {
        'schema': RECEIPT_SCHEMA, 'uploaded_at': utc_now(), 'checkpoint': str(checkpoint_dir),
        'exported_at': manifest['exported_at'], 'journal_head': manifest['journal_head'],
        'deployed_commit': manifest['deployed_commit'], 'manifest_sha256': manifest_sha256,
        'layout': LAYOUT, 'sealed_files': len(index), 'objects': len(wanted), 'uploaded_objects': len(missing),
        'plaintext_bytes': plaintext_bytes, 'ciphertext_bytes': ciphertext_bytes,
        'encryption': ENCRYPTION, 'verified': True,
        'remote': {'destination': destination, 'host': resolved['host'], 'key_prefix': prefix},
    }


def verify_remote(destination, manifest, *, escrow_file, opener=None, clock=None):
    """Read the remote manifest back, decrypt it, and compare every digest to ``manifest``.

    ``manifest`` is the sealed manifest dict or a checkpoint directory. Every
    member object must also exist remotely with at least the encryption
    overhead in length. Raises CheckpointVerificationError listing every
    mismatched, missing or unexpected member.
    """
    from .checkpoint_delta import sealed_digests

    local = sealed_digests(manifest) if isinstance(manifest, (str, Path)) and Path(manifest).is_dir() else None
    manifest = _manifest(manifest)
    resolved, credentials, key = _resolve(destination, escrow_file)
    client = _Client(resolved, credentials, opener=opener, clock=clock)
    prefix = remote_prefix(resolved['prefix'], manifest)

    _, blob, _ = client.request('GET', prefix + 'manifest.json')
    remote_bytes = decrypt(key, 'manifest.json', blob)
    _, index_blob, _ = client.request('GET', prefix + INDEX)
    try:
        remote = json.loads(remote_bytes)
        index = json.loads(decrypt(key, INDEX, index_blob))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise StorageError('storage.checkpoint_upload_remote_manifest_invalid') from None
    remote_members = remote.get('members') if isinstance(remote.get('members'), dict) else {}
    index = index if isinstance(index, dict) else {}

    problems = [{'member': 'manifest.json', 'problem': 'mismatch', 'field': field}
                for field in ('schema', 'journal_head', 'deployed_commit', 'schema_version', 'exported_at')
                if remote.get(field) != manifest.get(field)]
    for name, reference in sorted(manifest['members'].items()):
        expected = (reference or {}).get('sha256')
        observed = (remote_members.get(name) or {}).get('sha256')
        if observed != expected:
            problems.append({'member': name, 'problem': 'mismatch', 'expected': expected, 'observed': observed})
    problems.extend({'member': name, 'problem': 'unexpected'}
                    for name in sorted(set(remote_members) - set(manifest['members'])))

    for name, reference in sorted(manifest['members'].items()):
        if index.get(name) != (reference or {}).get('sha256'):
            problems.append({'member': name, 'problem': 'index_mismatch'})
    if local is not None and index != local:
        problems.append({'member': INDEX, 'problem': 'mismatch'})

    stored = client.list(resolved['prefix'] + OBJECTS)
    ciphertext_bytes = len(blob) + len(index_blob)
    for digest in sorted(set(index.values())):
        length = stored.get(object_key(resolved['prefix'], digest))
        if length is None:
            problems.append({'member': digest, 'problem': 'missing'})
        elif length < OVERHEAD:
            problems.append({'member': digest, 'problem': 'malformed', 'observed_bytes': length})
        else:
            ciphertext_bytes += length
    if problems:
        raise CheckpointVerificationError(problems)
    return {'manifest_sha256': hashlib.sha256(remote_bytes).hexdigest(), 'objects': len(set(index.values())),
            'sealed_files': len(index), 'ciphertext_bytes': ciphertext_bytes, 'key_prefix': prefix}


def list_remote(destination, *, escrow_file, opener=None, clock=None):
    """The checkpoint names stored under ``destination``, oldest first (each holds manifest.json)."""
    resolved, credentials, _ = _resolve(destination, escrow_file)
    client = _Client(resolved, credentials, opener=opener, clock=clock)
    names = []
    for key in client.list(resolved['prefix']):
        rest = key[len(resolved['prefix']):]
        if rest.endswith('/manifest.json') and rest.count('/') == 1 and not rest.startswith(OBJECTS):
            names.append(rest[:-len('/manifest.json')])
    return sorted(names)


def download(destination, name, target, *, escrow_file, opener=None, clock=None):
    """Rebuild the sealed checkpoint ``name`` from object storage at ``target``; all or nothing.

    Every object is decrypted with the digest it is stored under and
    re-hashed; the staged result must match the uploaded index exactly and
    pass the restore preflight before it is renamed into place. A host with
    no access to the lost core or its volume restores from this.
    """
    from concurrent.futures import ThreadPoolExecutor
    from .checkpoint_delta import _directories, _inside, _mkdirs, _write_member, sealed_digests
    from .recovery_restore import preflight

    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,200}', name):
        raise StorageError('storage.checkpoint_download_name_invalid')
    target = Path(os.path.abspath(target))
    # Resolve the parent so the path guard sees real directories (macOS /var is a link).
    target = target.parent.resolve() / target.name
    if target.exists() or target.is_symlink():
        raise StorageError('storage.checkpoint_download_target_occupied')
    resolved, credentials, key = _resolve(destination, escrow_file)
    client = _Client(resolved, credentials, opener=opener, clock=clock)
    prefix = f"{resolved['prefix']}{name}/"
    manifest_bytes = decrypt(key, 'manifest.json', client.request('GET', prefix + 'manifest.json')[1])
    try:
        index = json.loads(decrypt(key, INDEX, client.request('GET', prefix + INDEX)[1]))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise StorageError('storage.checkpoint_upload_remote_manifest_invalid') from None
    if not isinstance(index, dict) or not all(isinstance(v, str) and re.fullmatch(r'[0-9a-f]{64}', v)
                                              for v in index.values()):
        raise StorageError('storage.checkpoint_upload_remote_manifest_invalid')
    staging = target.with_name(f'.{target.name}.partial')
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(mode=0o700, parents=False)
    try:
        by_digest = {}
        for member, digest in sorted(index.items()):
            path = _inside(staging, member)
            # Parents first, serially: concurrent fetches would race to create them.
            _mkdirs(path.parent)
            by_digest.setdefault(digest, []).append(path)

        def fetch(item):
            digest, paths = item
            body = decrypt(key, object_name(digest), client.request('GET', object_key(resolved['prefix'], digest))[1])
            if hashlib.sha256(body).hexdigest() != digest:
                raise StorageError('storage.checkpoint_download_digest_mismatch')
            for path in paths:
                _write_member(path, lambda stream: stream.write(body))
            return len(body)

        with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as pool:
            plaintext_bytes = sum(pool.map(fetch, sorted(by_digest.items())))
        _write_member(staging / 'manifest.json', lambda stream: stream.write(manifest_bytes))
        _directories(staging, index)
        if sealed_digests(staging) != index:
            raise StorageError('storage.checkpoint_download_index_mismatch')
        manifest = preflight(staging)
        os.replace(staging, target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {'ok': True, 'checkpoint': str(target), 'journal_head': manifest['journal_head'],
            'sealed_files': len(index), 'objects': len(by_digest), 'plaintext_bytes': plaintext_bytes}


def receipt_path(state_root):
    return Path(state_root) / RECEIPT_FILE


def record_receipt(state_root, receipt):
    """Replace the latest-upload receipt atomically with owner-only permissions."""
    path = receipt_path(state_root)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        os.chmod(temporary, 0o600)
        json.dump(receipt, stream, sort_keys=True, default=str)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    return path


def last_receipt(state_root):
    """The latest recorded upload receipt, or None when absent or unreadable."""
    try:
        receipt = json.loads(receipt_path(state_root).read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None
    return receipt if isinstance(receipt, dict) and receipt.get('schema') == RECEIPT_SCHEMA else None


def protection_status(state_root, now=None):
    """Age of the newest verified upload against the 30-minute recovery point objective.

    Readiness and attention surfaces read this instead of the raw receipt.
    ``protected`` is True only when a verified upload exists and its
    checkpoint was exported within RPO_SECONDS of ``now``.
    """
    receipt = last_receipt(state_root)
    status = {'protected': False, 'rpo_seconds': RPO_SECONDS, 'receipt': receipt}
    if receipt is None or receipt.get('verified') is not True:
        return {**status, 'reason': 'no_verified_upload'}
    try:
        exported = _dt.datetime.strptime(str(receipt.get('exported_at')), '%Y-%m-%dT%H:%M:%S.%fZ')
    except ValueError:
        return {**status, 'reason': 'exported_at_invalid'}
    now = now if now is not None else _dt.datetime.now(_dt.timezone.utc)
    if isinstance(now, (int, float)):
        now = _dt.datetime.fromtimestamp(now, _dt.timezone.utc)
    age = int((now - exported.replace(tzinfo=_dt.timezone.utc)).total_seconds())
    return {**status, 'protected': 0 <= age <= RPO_SECONDS, 'age_seconds': age}


def destination_from_config(config):
    """(destination, escrow_file) from postgres.json's ``checkpoint_upload`` stanza, or None when unset.

    The stanza names ``escrow_file`` (absolute path) and an optional
    ``prefix``; the bucket comes from the escrow file, so the destination is
    ``b2://<escrow bucket>/<prefix>``.
    """
    raw = config.get('checkpoint_upload') if isinstance(config, dict) else None
    if raw is None:
        return None
    prefix = raw.get('prefix', '') if isinstance(raw, dict) else None
    if (not isinstance(raw, dict) or not isinstance(raw.get('escrow_file'), str)
            or not Path(raw['escrow_file']).is_absolute()
            or not isinstance(prefix, str) or not _PREFIX.fullmatch(prefix)):
        raise StorageError('storage.checkpoint_upload_destination_invalid')
    public, _, _ = _escrow(raw['escrow_file'])
    return f"b2://{public['bucket']}/{prefix}", raw['escrow_file']


def destination_for(state_root):
    """The (destination, escrow_file) postgres.json names under ``state_root``; raises when there is none."""
    selected = selected_config(state_root)
    bound = destination_from_config(read_config(selected)) if selected is not None else None
    if bound is None:
        raise StorageError('storage.checkpoint_upload_destination_required')
    return bound


PROTECT_PREFIX = 'agentos-checkpoint-'
PROTECT_MIN_FREE = 20 * 1024 ** 3


def _tree_bytes(path):
    return sum(entry.stat().st_size for entry in Path(path).rglob('*') if entry.is_file() and not entry.is_symlink())


def protect(state_root, work_dir, *, export=None, clock=None, disk_usage=shutil.disk_usage):
    """One scheduled protection run: export, upload, verify, keep only the newest local checkpoint.

    ``work_dir`` must lie outside the state root, so a checkpoint never
    captures an earlier one. The run refuses before exporting when free
    space is under twice the previous checkpoint (at least 20 GiB). The
    newest local checkpoint stays as the next cutover delta basis.
    """
    from .recovery_checkpoint import export as export_checkpoint

    state_root = Path(state_root).resolve()
    work = Path(work_dir)
    if not work.is_absolute():
        raise StorageError('storage.checkpoint_protect_work_dir_invalid')
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    work = work.resolve()
    if work == state_root or work.is_relative_to(state_root) or state_root.is_relative_to(work):
        raise StorageError('storage.checkpoint_protect_work_dir_invalid')
    destination, escrow_file = destination_for(state_root)
    previous = sorted(path for path in work.iterdir() if path.name.startswith(PROTECT_PREFIX) and path.is_dir())
    needed = max(PROTECT_MIN_FREE, 2 * _tree_bytes(previous[-1])) if previous else PROTECT_MIN_FREE
    if disk_usage(work).free < needed:
        raise StorageError('storage.checkpoint_protect_disk_low')
    now = (clock or (lambda: _dt.datetime.now(_dt.timezone.utc)))()
    target = work / f"{PROTECT_PREFIX}{now.strftime('%Y%m%dT%H%M%SZ')}"
    (export or export_checkpoint)(state_root, target)
    receipt = upload(target, destination, escrow_file=escrow_file)
    record_receipt(state_root, receipt)
    for old in previous:
        shutil.rmtree(old)
    return {'receipt': receipt, 'checkpoint': str(target), 'removed': [str(old) for old in previous]}


def after_export(state_root, checkpoint_dir):
    """Follow a successful export with an upload when policy and postgres.json both ask for it.

    This is the hook an exporter calls once ``recovery_checkpoint.export``
    has sealed ``checkpoint_dir``. It returns ``{'uploaded': False, 'reason':
    ...}`` when the ``checkpoint.upload_after_export`` policy is off (the
    default) or postgres.json names no ``checkpoint_upload`` stanza, and
    ``{'uploaded': True, 'receipt': ...}`` after the upload is verified and
    its receipt recorded. Upload failures raise; the checkpoint on disk
    stays intact either way.
    """
    from agentos import policy

    if not policy.get_bool(POLICY_KEY):
        return {'uploaded': False, 'reason': 'policy_off', 'policy': POLICY_KEY}
    selected = selected_config(state_root)
    bound = destination_from_config(read_config(selected)) if selected is not None else None
    if bound is None:
        return {'uploaded': False, 'reason': 'no_destination'}
    destination, escrow_file = bound
    receipt = upload(checkpoint_dir, destination, escrow_file=escrow_file)
    record_receipt(state_root, receipt)
    return {'uploaded': True, 'receipt': receipt}
