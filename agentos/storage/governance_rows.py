"""Private-state commitments used for identity replay, never credential copies."""

from datetime import datetime, timezone
import hashlib
from uuid import UUID

from agentos.ids import content_digest

KEYS = {
    'governance_control': ('singleton',),
    'auth_accounts': ('id',),
    'account_principals': ('workspace_id', 'account_id'),
    'governance_principal_types': ('workspace_id', 'principal_id'),
    'governance_groups': ('workspace_id', 'id'),
    'governance_group_members': ('workspace_id', 'group_id', 'principal_id'),
    'governance_role_versions': ('workspace_id', 'id', 'version'),
    'governance_role_bindings': ('workspace_id', 'id'),
    'auth_invitations': ('id',),
    'auth_passkeys': ('credential_id',),
    'auth_recovery_codes': ('id',),
    'auth_sessions': ('id',),
    'auth_challenges': ('id',),
    'auth_settings': ('singleton',),
    'auth_session_evidence': ('session_id',),
    'auth_rate_buckets': ('bucket',),
    'auth_owner_setup': ('singleton',),
    'auth_enrollment_grants': ('id',),
}
# Profile text is deliberately mutable and outside the authority replay.
# Other private values are committed, not copied into immutable history.
COMMITTED = frozenset({'name', 'authority', 'binding', 'secret_hash', 'salt',
                       'verifier', 'public_key', 'credential_id', 'token_hash', 'challenge_hash'})


def plain(value):
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, (bytes, memoryview)):
        return {'sha256': hashlib.sha256(bytes(value)).hexdigest()}
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [plain(item) for item in value]
    return value


def projection(row):
    return {key: {'commitment': content_digest(plain(value))} if key in COMMITTED
            else plain(value) for key, value in row.items()}


def key_for(table, row):
    return {key: row[key] for key in KEYS[table]}


def stream(table, key):
    return table + ':' + content_digest(key)


def read(cursor, table, key, *, lock=False):
    from psycopg import sql
    if table not in KEYS or set(key) != set(KEYS[table]):
        raise ValueError('governance.invalid_state_key')
    condition = sql.SQL(' AND ').join(sql.SQL('{}=%s').format(sql.Identifier(k)) for k in KEYS[table])
    row = cursor.execute(sql.SQL('SELECT * FROM {} WHERE {}' + (' FOR UPDATE' if lock else ''))
                         .format(sql.Identifier('agentos', table), condition),
                         tuple(key[k] for k in KEYS[table])).fetchone()
    return projection(row) if row is not None else None


def capture(cursor, table, **key):
    """Capture before mutation while the caller holds the installation lock."""
    return (table, key, read(cursor, table, key, lock=True))


def changes(cursor, captures):
    result, seen = [], set()
    for table, raw_key, before in captures:
        key = projection(raw_key)
        ident = stream(table, key)
        if ident in seen:
            raise ValueError('governance.duplicate_state_change')
        seen.add(ident)
        after = read(cursor, table, raw_key)
        if before != after:
            result.append(dict(table=table, key=key, before=before, after=after))
    return result


def current(conn, *, tables=None):
    """Read the exact set of supported authority rows in the caller's snapshot."""
    from psycopg import sql
    from psycopg.rows import dict_row
    result = {}
    for table in KEYS:
        if tables is not None and table not in tables:
            continue
        with conn.cursor(name='governance_rows_' + table, row_factory=dict_row) as cursor:
            cursor.execute(sql.SQL('SELECT * FROM {}').format(sql.Identifier('agentos', table)))
            for raw in cursor:
                value = projection(raw)
                result[stream(table, key_for(table, value))] = value
    return result
