"""Journaled credential rows for disposable governance database proofs."""

from agentos.storage.governance_rows import KEYS, capture
from agentos.storage.governance_journal import append
from tests.native_case import NativeCase


class GovernanceCase(NativeCase):
    """A fresh database per test, since account/audit state is installation-wide."""
    def setUp(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo
        from uuid import uuid4
        from agentos.storage.schema import install
        owner = self.__class__.admin
        name = 'governance_fixture_' + uuid4().hex
        owner.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        self.addCleanup(lambda: owner.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(name))))
        self.dsn = make_conninfo(self.__class__.dsn, dbname=name)
        self.runtime_dsn = make_conninfo(self.dsn, user='aos_runtime')
        self.admin = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.admin.close)
        install(self.admin, runtime_role='aos_runtime')
        super().setUp()


def seed_credential(case, table, **values):
    from psycopg import sql
    from psycopg.types.json import Jsonb
    assert table in ('auth_invitations', 'auth_passkeys', 'auth_recovery_codes', 'auth_sessions', 'auth_challenges')
    key = {field: values[field] for field in KEYS[table]}
    with case.identities_new.transaction() as (cursor, control):
        before = capture(cursor, table, **key)
        columns = list(values)
        cursor.execute(sql.SQL('INSERT INTO {} ({}) VALUES ({})').format(
            sql.Identifier('agentos', table),
            sql.SQL(',').join(map(sql.Identifier, columns)),
            sql.SQL(',').join(sql.Placeholder() for _ in columns)),
            [Jsonb(values[k]) if isinstance(values[k], dict) else values[k] for k in columns])
        append(cursor, control, operation='credential.stage',
               target=values.get('account_id', values.get('id', control['installation_id'])), captures=[before])
