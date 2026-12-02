"""Database-only encrypted B2 backups, with completion markers and bounded retention.

Use ``CloudBackup.from_b2`` with an existing private checkpoint escrow and a
private bucket. Objects live beneath a dedicated database-backups/ namespace;
no public ACLs, credentials, roles, host files or runtime configuration are
published. Unique timestamp/UUID keys are never reused. A completion marker
is written last, after reading and verifying the uploaded dump.

The injected store speaks checkpoint_upload._Client.request, allowing proofs
without a network. Publication and pruning should have a single writer per
namespace; this component does not schedule work or restore a live database.
"""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4
import xml.etree.ElementTree as ET

from .storage.checkpoint_upload import (
    _Client, _resolve, decrypt, encrypt, OVERHEAD, put_timeout, UploadError,
)
from .storage.database import StorageError
from .storage.native_backup import database_command, file_record

SCHEMA = 'agentos.cloud-database-backup.v1'
PREFIX = 'database-backups/'
DEFAULT_RETAIN = 14
_IDENTIFIER = r'\d{8}T\d{12}Z-[0-9a-f]{32}'


class CloudBackupError(StorageError):
    """A stable error code; provider payloads and credentials are never exposed."""


class _Invalid(CloudBackupError):
    pass


class _Missing(CloudBackupError):
    pass


def _dump(dsn, binaries, target):
    """Export one read-only PostgreSQL snapshot; psycopg is native-path only."""
    try:
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as source:
            with source.transaction():
                source.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
                snapshot = source.execute('SELECT pg_export_snapshot()').fetchone()[0]
                database_command(Path(binaries) / 'pg_dump', dsn,
                    ['--format=custom', '--no-owner', '--no-privileges',
                     '--snapshot', snapshot, '--file', target])
    except Exception:
        raise CloudBackupError('cloud_backup.dump_failed') from None


class CloudBackup:
    """Publish and retrieve dumps; ``namespace`` is a dedicated bucket subpath.

    ``encryption_key`` is the escrow's 32-byte AES key. ``retrieve_latest``
    atomically replaces its destination only after full integrity verification.
    Invalid, missing or corrupt backups are rejected and older ones tried;
    transport/authorization failures stop the operation instead of hiding them.
    """

    def __init__(self, store, *, encryption_key, namespace='', clock=None):
        if (not isinstance(namespace, str)
                or not re.fullmatch(r'(?:[A-Za-z0-9_-][A-Za-z0-9._-]*/)*', namespace)):
            raise ValueError('cloud_backup.namespace_invalid')
        if not isinstance(encryption_key, bytes) or len(encryption_key) != 32:
            raise ValueError('cloud_backup.encryption_key_invalid')
        self._store, self._key = store, encryption_key
        self.prefix = namespace + PREFIX
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @classmethod
    def from_b2(cls, destination, *, escrow_file, opener=None):
        """Reuse private B2 escrow validation, AES encryption and signed requests."""
        try:
            resolved, credentials, key = _resolve(destination, escrow_file)
            return cls(_Client(resolved, credentials, opener=opener),
                       encryption_key=key, namespace=resolved['prefix'])
        except Exception:
            raise CloudBackupError('cloud_backup.configuration_invalid') from None

    def _request(self, method, key, body=b'', **options):
        try:
            status, payload, _ = self._store.request(method, key, body, **options)
        except UploadError as exc:
            if exc.status == 404:
                raise _Missing('cloud_backup.object_missing') from None
            raise CloudBackupError('cloud_backup.store_failed') from None
        except Exception:
            raise CloudBackupError('cloud_backup.store_failed') from None
        if status == 404:
            raise _Missing('cloud_backup.object_missing')
        if not 200 <= status < 300:
            raise CloudBackupError('cloud_backup.store_failed')
        return payload

    def _seal(self, key, body):
        return encrypt(self._key, key, body)

    def _read(self, key):
        body = self._request('GET', key)
        try:
            return decrypt(self._key, key, body)
        except Exception:
            raise _Invalid('cloud_backup.integrity_failed') from None

    def _listing(self):
        found, seen, token = {}, set(), None
        while True:
            query = {'list-type': '2', 'prefix': self.prefix, 'max-keys': '1000'}
            if token is not None:
                query['continuation-token'] = token
            payload = self._request('GET', '', query=query)
            try:
                root = ET.fromstring(payload)
                space = root.tag.split('}')[0] + '}' if root.tag.startswith('{') else ''
                for item in root.findall(space + 'Contents'):
                    key = item.findtext(space + 'Key')
                    size = int(item.findtext(space + 'Size'))
                    if key.startswith(self.prefix) and size >= 0:
                        found[key] = size
                truncated = root.findtext(space + 'IsTruncated')
                token = root.findtext(space + 'NextContinuationToken')
                if truncated not in ('true', 'false'):
                    raise ValueError
                if truncated == 'false':
                    return found
                if not token or token in seen:
                    raise ValueError
                seen.add(token)
            except (ET.ParseError, ValueError, TypeError, AttributeError):
                raise CloudBackupError('cloud_backup.listing_invalid') from None

    def _metadata(self, marker, identifier):
        try:
            record = json.loads(self._read(marker))
            timestamp = datetime.strptime(identifier.split('-')[0], '%Y%m%dT%H%M%S%fZ')
            expected = timestamp.isoformat(timespec='microseconds') + 'Z'
            if (record['schema'] != SCHEMA or record['created_at'] != expected
                    or record['key'] != self.prefix + identifier + '/database.dump'
                    or type(record['size']) is not int or record['size'] < 1
                    or not re.fullmatch('[0-9a-f]{64}', record['sha256'])):
                raise ValueError
            # Return only known fields, never provider-supplied arbitrary text.
            return {name: record[name] for name in ('schema', 'created_at', 'key', 'size', 'sha256')}
        except (ValueError, KeyError, TypeError):
            raise _Invalid('cloud_backup.metadata_invalid') from None

    def _completed(self):
        listing, completed = self._listing(), []
        pattern = re.compile(re.escape(self.prefix) + '(' + _IDENTIFIER + r')/complete.json')
        for marker in listing:
            match = pattern.fullmatch(marker)
            if match is None:
                continue
            try:
                record = self._metadata(marker, match[1])
                if listing.get(record['key']) == record['size'] + OVERHEAD:
                    completed.append((marker, record))
            except (_Invalid, _Missing):
                continue
        return sorted(completed, key=lambda item: (item[1]['created_at'], item[0]), reverse=True)

    def _download(self, record):
        body = self._read(record['key'])
        if len(body) != record['size'] or hashlib.sha256(body).hexdigest() != record['sha256']:
            raise _Invalid('cloud_backup.integrity_failed')
        return body

    def publish(self, dsn, postgres_bin, *, retain=DEFAULT_RETAIN, temp_dir=None):
        """Dump the database, verify its upload, commit metadata, then prune.

        Retention counts completed backups only. An interrupted publication
        leaves no selectable marker and never prunes older completed backups.
        All local staging files are private and removed on every failure.
        """
        if type(retain) is not int or retain < 1:
            raise ValueError('cloud_backup.retention_invalid')
        now = self._clock().astimezone(timezone.utc)
        identifier = now.strftime('%Y%m%dT%H%M%S%fZ') + '-' + uuid4().hex
        base = self.prefix + identifier + '/'
        try:
            with tempfile.TemporaryDirectory(prefix='cloud-backup-', dir=temp_dir) as temporary:
                target = Path(temporary) / 'database.dump'
                target.touch(mode=0o600)
                _dump(dsn, postgres_bin, target)
                measured = file_record(target)
                if measured['bytes'] < 1:
                    raise CloudBackupError('cloud_backup.dump_empty')
                record = {'schema': SCHEMA, 'created_at': now.isoformat(timespec='microseconds').replace('+00:00', 'Z'),
                          'key': base + 'database.dump', 'size': measured['bytes'], 'sha256': measured['sha256']}
                sealed = self._seal(record['key'], target.read_bytes())
                self._request('PUT', record['key'], sealed, timeout=put_timeout(len(sealed)))
                self._download(record)
                marker = base + 'complete.json'
                self._request('PUT', marker, self._seal(marker, json.dumps(record, sort_keys=True).encode()))
                if self._metadata(marker, identifier) != record:
                    raise CloudBackupError('cloud_backup.completion_failed')
            for marker, old in self._completed()[retain:]:
                # Remove completion first: a failed delete never advertises a
                # dump that this pruning operation has already removed.
                self._request('DELETE', marker)
                self._request('DELETE', old['key'])
            return record
        except CloudBackupError:
            raise
        except Exception:
            raise CloudBackupError('cloud_backup.publish_failed') from None

    def retrieve_latest(self, destination):
        """Return metadata for the newest intact backup, writing a private dump."""
        try:
            for _, record in self._completed():
                try:
                    body = self._download(record)
                except (_Invalid, _Missing):
                    continue
                destination = Path(destination)
                with tempfile.TemporaryDirectory(prefix='.cloud-retrieve-', dir=destination.parent) as temporary:
                    target = Path(temporary) / 'database.dump'
                    with target.open('xb') as stream:
                        target.chmod(0o600)
                        stream.write(body)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(target, destination)
                return record
            raise CloudBackupError('cloud_backup.no_intact_backup')
        except CloudBackupError:
            raise
        except Exception:
            raise CloudBackupError('cloud_backup.retrieve_failed') from None
