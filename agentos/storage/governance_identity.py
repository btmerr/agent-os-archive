"""Explicit host bootstrap of typed identity; no login or runtime grants.

Uses the separately authenticated database administration connection and is
disabled once the installation leaves legacy mode. Future request handlers
must use authenticated governance commands, never this bootstrap adapter.
"""

from contextlib import contextmanager
from uuid import UUID, uuid4

from agentos.governance_catalog import permissions
from agentos.ids import content_digest
from . import governance_journal as journal
from .catalog import record, row
from .governance_rows import capture


def _uuid(value):
    if not isinstance(value, UUID):
        raise ValueError('governance.invalid_identity')
    return value


def _label(value):
    if type(value) is not str or not 1 <= len(value.strip()) <= 256:
        raise ValueError('governance.invalid_label')
    return value.strip()


class BootstrapIdentities:
    def __init__(self, conn):
        self.conn = conn

    @contextmanager
    def transaction(self, workspace=None):
        from psycopg.rows import dict_row
        with self.conn.transaction(), self.conn.cursor(row_factory=dict_row) as cursor:
            allowed = cursor.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') AS allowed "
                                     "FROM pg_namespace WHERE nspname='agentos'").fetchone()
            if not allowed or not allowed['allowed']:
                raise ValueError('governance.administration_required')
            cursor.execute('SET LOCAL search_path TO agentos,pg_catalog')
            cursor.execute('SELECT position FROM agentos.installation_security_head WHERE singleton FOR UPDATE')
            control = cursor.execute('SELECT * FROM agentos.governance_control WHERE singleton FOR SHARE').fetchone()
            if control['mode'] != 'legacy' or control['recovery_required']:
                raise ValueError('governance.bootstrap_closed')
            if workspace is not None:
                _uuid(workspace)
                if not cursor.execute('SELECT position FROM agentos.journal_heads WHERE workspace_id=%s FOR UPDATE',
                                      (workspace,)).fetchone():
                    raise ValueError('governance.workspace_unavailable')
            yield cursor, control

    def create_account(self, display_name, *, identity=None):
        name, account = _label(display_name), uuid4() if identity is None else _uuid(identity)
        with self.transaction() as (cursor, control):
            prior = capture(cursor, 'auth_accounts', id=account)
            cursor.execute('INSERT INTO agentos.auth_accounts(id) VALUES(%s)', (account,))
            cursor.execute('INSERT INTO agentos.auth_profiles VALUES(%s,%s)', (account, name))
            journal.append(cursor, control, operation='account.stage', target=account,
                           after={'status': 'enrollment', 'authority_epoch': 0}, captures=[prior])
        return account

    def link_human(self, account, workspace, principal):
        _uuid(account), _uuid(principal)
        with self.transaction(workspace) as (cursor, control):
            changes = [capture(cursor, 'governance_principal_types', workspace_id=workspace, principal_id=principal),
                       capture(cursor, 'account_principals', workspace_id=workspace, account_id=account)]
            person = cursor.execute('SELECT person_id,revoked FROM agentos.principals '
                                    'WHERE workspace_id=%s AND id=%s FOR UPDATE', (workspace, principal)).fetchone()
            if not person or person['revoked'] or person['person_id'] is None:
                raise ValueError('governance.human_principal_required')
            account_row = cursor.execute('SELECT status FROM agentos.auth_accounts WHERE id=%s FOR UPDATE', (account,)).fetchone()
            if not account_row or account_row['status'] == 'suspended':
                raise ValueError('governance.account_unavailable')
            cursor.execute("INSERT INTO agentos.governance_principal_types(workspace_id,principal_id,kind,person_id) "
                           "VALUES(%s,%s,'human',%s) ON CONFLICT DO NOTHING", (workspace, principal, person['person_id']))
            cursor.execute('INSERT INTO agentos.account_principals VALUES(%s,%s,%s,%s)',
                           (workspace, account, principal, person['person_id']))
            journal.append(cursor, control, operation='account.link', target=account, workspace=workspace,
                           after={'principal_id': str(principal), 'person_id': str(person['person_id'])}, captures=changes)

    def create_machine(self, workspace, *, kind, subject):
        if kind not in ('service', 'agent_workload'):
            raise ValueError('governance.machine_kind_required')
        subject, principal = _label(subject), uuid4()
        provider = 'agentos-service' if kind == 'service' else 'agentos-workload'
        with self.transaction(workspace) as (cursor, control):
            prior = capture(cursor, 'governance_principal_types', workspace_id=workspace, principal_id=principal)
            cursor.execute('INSERT INTO agentos.principals(workspace_id,id,person_id,provider,subject) VALUES(%s,%s,NULL,%s,%s)',
                           (workspace, principal, provider, subject))
            record(self.conn, workspace, 'principals', None, row(self.conn, workspace, 'principals', id=principal))
            cursor.execute('INSERT INTO agentos.governance_principal_types(workspace_id,principal_id,kind) VALUES(%s,%s,%s)',
                           (workspace, principal, kind))
            journal.append(cursor, control, operation='principal.stage', target=principal, workspace=workspace,
                           after={'kind': kind, 'provider': provider}, captures=[prior])
        return principal

    def create_group(self, workspace, name):
        name, identity = _label(name), uuid4()
        with self.transaction(workspace) as (cursor, control):
            prior = capture(cursor, 'governance_groups', workspace_id=workspace, id=identity)
            cursor.execute('INSERT INTO agentos.governance_groups(workspace_id,id,name) VALUES(%s,%s,%s)',
                           (workspace, identity, name))
            journal.append(cursor, control, operation='group.create', target=identity, workspace=workspace,
                           after={'version': 0}, captures=[prior])
        return identity

    def add_group_member(self, workspace, group, principal):
        _uuid(group), _uuid(principal)
        with self.transaction(workspace) as (cursor, control):
            changes = [capture(cursor, 'governance_group_members', workspace_id=workspace, group_id=group, principal_id=principal),
                       capture(cursor, 'governance_groups', workspace_id=workspace, id=group)]
            cursor.execute('INSERT INTO agentos.governance_group_members VALUES(%s,%s,%s)', (workspace, group, principal))
            cursor.execute('UPDATE agentos.governance_groups SET version=version+1 WHERE workspace_id=%s AND id=%s',
                           (workspace, group))
            journal.append(cursor, control, operation='group.member_add', target=group, workspace=workspace,
                           after={'principal_id': str(principal)}, captures=changes)

    def define_role(self, workspace, name, capabilities, *, role_id=None):
        from psycopg.types.json import Jsonb
        values = sorted(permissions(capabilities, custom=True))
        name, role_id = _label(name), uuid4() if role_id is None else _uuid(role_id)
        with self.transaction(workspace) as (cursor, control):
            latest = cursor.execute('SELECT max(version) AS version FROM agentos.governance_role_versions '
                                    'WHERE workspace_id=%s AND id=%s', (workspace, role_id)).fetchone()['version'] or 0
            version = latest + 1
            prior = capture(cursor, 'governance_role_versions', workspace_id=workspace, id=role_id, version=version)
            body = {'id': str(role_id), 'version': version, 'name': name, 'permissions': values, 'builtin': False}
            cursor.execute('INSERT INTO agentos.governance_role_versions VALUES(%s,%s,%s,%s,%s,false,%s)',
                           (workspace, role_id, version, name, Jsonb(values), content_digest(body)))
            journal.append(cursor, control, operation='role.define', target=role_id, workspace=workspace, after=body, captures=[prior])
        return role_id, version

    def bind_role(self, workspace, role, version, *, principal=None, group=None, project=None):
        _uuid(role)
        if (principal is None) == (group is None) or type(version) is not int or version < 1:
            raise ValueError('governance.invalid_role_binding')
        for identity in (principal, group, project):
            if identity is not None:
                _uuid(identity)
        binding = uuid4()
        with self.transaction(workspace) as (cursor, control):
            prior = capture(cursor, 'governance_role_bindings', workspace_id=workspace, id=binding)
            cursor.execute('INSERT INTO agentos.governance_role_bindings VALUES(%s,%s,%s,%s,%s,%s,%s)',
                           (workspace, binding, project, principal, group, role, version))
            journal.append(cursor, control, operation='role.bind', target=binding, workspace=workspace,
                           after={'role': str(role), 'version': version, 'principal': str(principal) if principal else None,
                                  'group': str(group) if group else None, 'project': str(project) if project else None}, captures=[prior])
        return binding

    def suspend_account(self, account):
        _uuid(account)
        with self.transaction() as (cursor, control):
            changes = [capture(cursor, 'auth_accounts', id=account),capture(cursor,'governance_control',singleton=True)]
            sessions = cursor.execute('SELECT id FROM agentos.auth_sessions WHERE account_id=%s ORDER BY id', (account,)).fetchall()
            changes += [capture(cursor, 'auth_sessions', id=s['id']) for s in sessions]
            row = cursor.execute('SELECT status,authority_epoch FROM agentos.auth_accounts WHERE id=%s FOR UPDATE', (account,)).fetchone()
            if not row:
                raise ValueError('governance.account_unavailable')
            cursor.execute("UPDATE agentos.auth_accounts SET status='suspended',authority_epoch=authority_epoch+1,version=version+1 WHERE id=%s", (account,))
            cursor.execute('UPDATE agentos.governance_control SET authority_epoch=authority_epoch+1 WHERE singleton')
            cursor.execute('UPDATE agentos.auth_sessions SET revoked_at=coalesce(revoked_at,clock_timestamp()) WHERE account_id=%s', (account,))
            journal.append(cursor, control, operation='account.suspend', target=account, before=dict(row),
                           after={'status': 'suspended', 'authority_epoch': row['authority_epoch'] + 1}, captures=changes)
