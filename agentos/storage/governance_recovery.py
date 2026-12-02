"""Identity snapshot verification and explicit, non-activating restore fences."""

from uuid import uuid4

from .database import StorageError
from . import governance_schema as schema, governance_rows as state, governance_journal as journal
from .governance_layout import signature


def schema_definition(version):
    from . import governance_auth_schema as authentication, governance_owner_schema as owner
    return {schema.VERSION:schema,authentication.VERSION:authentication,owner.VERSION:owner}.get(version,schema)


def control_state(conn):
    from . import governance_auth_schema as authentication
    from psycopg.rows import dict_row
    with conn.cursor(row_factory=dict_row) as cursor:
        names = {r['relname'] for r in cursor.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='agentos' AND c.relkind IN ('r','p','v','m','f')")
            if r['relname'].startswith(('governance_', 'auth_', 'installation_security_'))
            or r['relname'] == 'account_principals'}
        if not names:
            return None
        if 'governance_control' not in names:
            raise StorageError('governance.schema_incomplete')
        rows = cursor.execute('SELECT * FROM agentos.governance_control').fetchall()
        selected = schema_definition(rows[0]['schema_version']) if len(rows)==1 else schema
        if len(rows) != 1 or rows[0]['schema_version'] != selected.VERSION or rows[0]['schema_digest'] != selected.DIGEST:
            raise StorageError('governance.schema_mismatch')
        if names != set(selected.TABLES):
            raise StorageError('governance.schema_incomplete')
        if rows[0]['catalog_digest'] != signature(conn, selected.TABLES):
            raise StorageError('governance.schema_layout_mismatch')
        if cursor.execute('SELECT count(*) AS n FROM agentos.installation_security_head').fetchone()['n'] != 1:
            raise StorageError('governance.journal_head_mismatch')
        return rows[0]


def _transition(states, changes):
    if type(changes) is not list or not changes:
        raise StorageError('governance.transition_invalid')
    seen = set()
    for change in changes:
        if type(change) is not dict or set(change) != {'table', 'key', 'before', 'after'}:
            raise StorageError('governance.transition_invalid')
        table, key = change['table'], change['key']
        if type(table) is not str or table not in state.KEYS or type(key) is not dict or set(key) != set(state.KEYS[table]):
            raise StorageError('governance.transition_invalid')
        ident = state.stream(table, key)
        if ident in seen or states.get(ident) != change['before']:
            raise StorageError('governance.transition_prior_mismatch')
        seen.add(ident)
        for value in (change['before'], change['after']):
            if value is not None and (type(value) is not dict or any(value.get(k) != v for k, v in key.items())):
                raise StorageError('governance.transition_key_mismatch')
        if change['before'] == change['after']:
            raise StorageError('governance.transition_no_change')
        if change['after'] is None:
            states.pop(ident, None)
        else:
            states[ident] = change['after']


def _references(conn, expected):
    from .journal import verified_envelope
    from psycopg.rows import tuple_row
    observed = {}
    with conn.cursor(name='governance_references', row_factory=tuple_row) as cursor:
        cursor.execute("SELECT j.workspace_id,j.position,j.id,j.project_id,j.principal_id,j.stream,j.version,j.kind,"
                       "j.body,j.hash,j.recorded_at,p.hash FROM agentos.journal j LEFT JOIN agentos.journal p "
                       "ON p.workspace_id=j.workspace_id AND p.position=j.position-1 WHERE j.kind='governance.catalog_reference'")
        for row in cursor:
            workspace, position, _, project, principal, stream, version = row[:7]
            if project is not None or principal is not None or stream != 'governance:installation' or (position > 1 and row[-1] is None):
                raise StorageError('governance.reference_invalid')
            envelope = verified_envelope(workspace, row[1:-1], position, row[-1] or '')
            key = (str(workspace), version)
            if key in observed:
                raise StorageError('governance.reference_duplicate')
            observed[key] = envelope['payload']
    if observed != expected:
        raise StorageError('governance.reference_mismatch')


def verify(conn, *, expected_head=None):
    """Verify one consistent installation. A self-consistent old copy is not current."""
    from psycopg.rows import dict_row
    if expected_head is not None and (type(expected_head) is not dict
            or set(expected_head) != {'installation_id', 'position', 'hash'}
            or type(expected_head['position']) is not int or expected_head['position'] < 1
            or type(expected_head['installation_id']) is not str or type(expected_head['hash']) is not str):
        raise StorageError('governance.expected_head_invalid')
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        control = control_state(conn)
        if control is None:
            if expected_head is not None:
                raise StorageError('governance.expected_installation_missing')
            return None
        cursor.execute('SELECT position FROM agentos.installation_security_head WHERE singleton FOR SHARE')
        # A writer may have committed after the initial presence/layout check.
        # Read report fields only after acquiring the same lock as all writers.
        control = control_state(conn)
        states, references, count, digest = {}, {}, 0, ''
        try:
            for body, digest in journal.verified_events(conn, control):
                if body['changes']:
                    _transition(states, body['changes'])
                count += 1
                if body['workspace_id'] is not None:
                    references[(body['workspace_id'], body['position'])] = dict(
                        installation_event=body['id'], installation_position=body['position'],
                        installation_hash=digest, operation=body['operation'])
        except (ValueError, TypeError, KeyError) as exc:
            raise StorageError('governance.journal_invalid') from exc
        from . import governance_auth_schema as authentication
        tables = schema_definition(control['schema_version']).TABLES
        if states != state.current(conn, tables=tables):
            raise StorageError('governance.state_mismatch')
        _references(conn, references)
        head = {'installation_id': str(control['installation_id']), 'position': count, 'hash': digest}
        if expected_head is not None and expected_head != head:
            raise StorageError('governance.expected_head_mismatch')
        return dict(consistent=True, head=head, authority_rows=len(states),
                    trusted_head_match=True if expected_head is not None else None,
                    freshness='matched_supplied_head' if expected_head is not None else 'unknown',
                    mutable_profiles_verified=False, activation_ready=False,
                    recovery_required=control['recovery_required'], generation=str(control['recovery_generation']))


def fence(conn, *, expected_head=None):
    """Invalidate every supported restored credential after verifying its history.

    This is an explicit recovery operation, never a restore activation grant.
    Old unknown suffix revocations are handled conservatively: every passkey
    and recovery code is revoked, even if it was valid in the saved snapshot.
    """
    from psycopg import sql
    from psycopg.rows import dict_row
    revoke = ('auth_sessions', 'auth_challenges', 'auth_invitations', 'auth_passkeys', 'auth_recovery_codes')
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        control = control_state(conn)
        if control is None:
            return None
        if control['schema_version']>=4:
            revoke = (*revoke,'auth_enrollment_grants')
        cursor.execute('SELECT position FROM agentos.installation_security_head WHERE singleton FOR UPDATE')
        control = cursor.execute('SELECT * FROM agentos.governance_control WHERE singleton FOR UPDATE').fetchone()
        before = verify(conn, expected_head=expected_head)
        captures, counts = [], {}
        for table in ('governance_control', 'auth_accounts', 'governance_principal_types', *revoke):
            rows = cursor.execute(sql.SQL('SELECT * FROM {} FOR UPDATE').format(sql.Identifier('agentos', table))).fetchall()
            counts[table] = len(rows)
            captures.extend(state.capture(cursor, table, **{k: row[k] for k in state.KEYS[table]}) for row in rows)
        generation = uuid4()
        cursor.execute('UPDATE agentos.governance_control SET recovery_required=true, recovery_generation=%s, '
                       'authority_epoch=authority_epoch+1 WHERE singleton', (generation,))
        cursor.execute("UPDATE agentos.auth_accounts SET status='suspended',authority_epoch=authority_epoch+1,version=version+1")
        cursor.execute('UPDATE agentos.governance_principal_types SET authority_epoch=authority_epoch+1')
        for table in revoke:
            cursor.execute(sql.SQL('UPDATE {} SET revoked_at=coalesce(revoked_at,clock_timestamp())')
                           .format(sql.Identifier('agentos', table)))
        journal.append(cursor, control, operation='restore.fence', target=control['installation_id'], captures=captures)
        after = verify(conn)
        return dict(snapshot=before, fenced_state=after, generation=str(generation),
                    credential_fencing=True, counts=counts, external_effects_reconciled=False,
                    activation_ready=False)
