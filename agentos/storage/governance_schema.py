"""Explicit, opt-in identity schema expansion; ordinary server startup skips it.

The legacy schema version stays unchanged. This extension has its own immutable
digest and requires the database administration role. Installation neither
enrolls credentials nor enables multi-user admission.
"""

import hashlib

VERSION = 2
TABLES = (
    'governance_control', 'auth_accounts', 'auth_profiles', 'account_principals',
    'governance_principal_types', 'governance_groups', 'governance_group_members',
    'governance_role_versions', 'governance_role_bindings', 'auth_invitations',
    'auth_passkeys', 'auth_recovery_codes', 'auth_sessions', 'auth_challenges',
    'installation_security_head', 'installation_security_journal',
)

DDL = """
ALTER TABLE agentos.journal DROP CONSTRAINT catalog_journal_scope;
ALTER TABLE agentos.journal ADD CONSTRAINT catalog_journal_scope CHECK (
 (project_id IS NOT NULL AND principal_id IS NOT NULL AND kind NOT LIKE 'catalog.%'
  AND kind NOT IN ('credential.bearer','governance.catalog_reference'))
 OR (project_id IS NULL AND principal_id IS NULL
     AND kind IN ('catalog.changed','credential.bearer','governance.catalog_reference')));
CREATE TABLE agentos.governance_control(
 singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
 schema_version integer NOT NULL, schema_digest text NOT NULL,
 installation_id uuid NOT NULL UNIQUE, bootstrap_actor uuid NOT NULL UNIQUE,
 catalog_digest text NOT NULL, recovery_generation uuid NOT NULL,
 recovery_required boolean NOT NULL DEFAULT false,
 mode text NOT NULL DEFAULT 'legacy' CHECK(mode IN ('legacy','shadow','enforced')),
 authority_epoch bigint NOT NULL DEFAULT 0 CHECK(authority_epoch>=0));
CREATE TABLE agentos.auth_accounts(
 id uuid PRIMARY KEY, status text NOT NULL DEFAULT 'enrollment'
 CHECK(status IN ('enrollment','active','suspended')),
 authority_epoch bigint NOT NULL DEFAULT 0 CHECK(authority_epoch>=0),
 version bigint NOT NULL DEFAULT 0 CHECK(version>=0),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp());
CREATE TABLE agentos.auth_profiles(
 account_id uuid PRIMARY KEY REFERENCES agentos.auth_accounts(id),
 display_name text NOT NULL CHECK(length(display_name) BETWEEN 1 AND 256));
ALTER TABLE agentos.principals ALTER COLUMN person_id DROP NOT NULL;
ALTER TABLE agentos.principals ADD CONSTRAINT governance_machine_person
 CHECK(person_id IS NOT NULL OR provider IN ('agentos-service','agentos-workload'));
ALTER TABLE agentos.principals ADD CONSTRAINT governance_person_binding
 UNIQUE(workspace_id,id,person_id);
CREATE TABLE agentos.governance_principal_types(
 workspace_id uuid NOT NULL, principal_id uuid NOT NULL,
 kind text NOT NULL CHECK(kind IN ('human','service','agent_workload')),
 person_id uuid, authority_epoch bigint NOT NULL DEFAULT 0 CHECK(authority_epoch>=0),
 PRIMARY KEY(workspace_id,principal_id), UNIQUE(workspace_id,principal_id,person_id),
 CHECK((kind='human')=(person_id IS NOT NULL)),
 FOREIGN KEY(workspace_id,principal_id) REFERENCES agentos.principals(workspace_id,id),
 FOREIGN KEY(workspace_id,principal_id,person_id) REFERENCES agentos.principals(workspace_id,id,person_id));
CREATE TABLE agentos.account_principals(
 workspace_id uuid NOT NULL, account_id uuid NOT NULL REFERENCES agentos.auth_accounts(id),
 principal_id uuid NOT NULL, person_id uuid NOT NULL,
 PRIMARY KEY(workspace_id,account_id), UNIQUE(workspace_id,principal_id),
 FOREIGN KEY(workspace_id,principal_id,person_id)
 REFERENCES agentos.governance_principal_types(workspace_id,principal_id,person_id));
CREATE TABLE agentos.governance_groups(
 workspace_id uuid NOT NULL REFERENCES agentos.workspaces(id), id uuid NOT NULL,
 name text NOT NULL CHECK(length(name) BETWEEN 1 AND 256),
 version bigint NOT NULL DEFAULT 0 CHECK(version>=0),
 PRIMARY KEY(workspace_id,id));
CREATE TABLE agentos.governance_group_members(
 workspace_id uuid NOT NULL, group_id uuid NOT NULL, principal_id uuid NOT NULL,
 PRIMARY KEY(workspace_id,group_id,principal_id),
 FOREIGN KEY(workspace_id,group_id) REFERENCES agentos.governance_groups(workspace_id,id),
 FOREIGN KEY(workspace_id,principal_id) REFERENCES agentos.governance_principal_types(workspace_id,principal_id));
CREATE TABLE agentos.governance_role_versions(
 workspace_id uuid NOT NULL REFERENCES agentos.workspaces(id), id uuid NOT NULL,
 version bigint NOT NULL CHECK(version>=1), name text NOT NULL CHECK(length(name) BETWEEN 1 AND 256),
 permissions jsonb NOT NULL CHECK(jsonb_typeof(permissions)='array'),
 builtin boolean NOT NULL DEFAULT false, digest text NOT NULL,
 PRIMARY KEY(workspace_id,id,version));
CREATE TABLE agentos.governance_role_bindings(
 workspace_id uuid NOT NULL, id uuid NOT NULL, project_id uuid,
 principal_id uuid, group_id uuid, role_id uuid NOT NULL, role_version bigint NOT NULL,
 PRIMARY KEY(workspace_id,id), CHECK((principal_id IS NULL)<>(group_id IS NULL)),
 FOREIGN KEY(workspace_id,project_id) REFERENCES agentos.projects(workspace_id,id),
 FOREIGN KEY(workspace_id,principal_id) REFERENCES agentos.governance_principal_types(workspace_id,principal_id),
 FOREIGN KEY(workspace_id,group_id) REFERENCES agentos.governance_groups(workspace_id,id),
 FOREIGN KEY(workspace_id,role_id,role_version) REFERENCES agentos.governance_role_versions(workspace_id,id,version));
CREATE TABLE agentos.auth_invitations(
 id uuid PRIMARY KEY, workspace_id uuid NOT NULL REFERENCES agentos.workspaces(id),
 token_hash bytea NOT NULL UNIQUE CHECK(octet_length(token_hash)=32),
 authority jsonb NOT NULL CHECK(jsonb_typeof(authority)='object'),
 created_at timestamptz NOT NULL, expires_at timestamptz NOT NULL,
 consumed_at timestamptz, revoked_at timestamptz,
 CHECK(expires_at>created_at AND expires_at<=created_at+interval '24 hours'));
CREATE TABLE agentos.auth_passkeys(
 credential_id bytea PRIMARY KEY, account_id uuid NOT NULL REFERENCES agentos.auth_accounts(id),
 public_key bytea NOT NULL, sign_count bigint NOT NULL CHECK(sign_count>=0),
 backup_eligible boolean NOT NULL, backed_up boolean NOT NULL,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), revoked_at timestamptz,
 CHECK(octet_length(credential_id) BETWEEN 1 AND 1024),
 CHECK(octet_length(public_key) BETWEEN 1 AND 16384), CHECK(NOT backed_up OR backup_eligible));
CREATE TABLE agentos.auth_recovery_codes(
 id uuid PRIMARY KEY, account_id uuid NOT NULL REFERENCES agentos.auth_accounts(id),
 salt bytea NOT NULL CHECK(octet_length(salt)=32), verifier bytea NOT NULL CHECK(octet_length(verifier)=64),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), consumed_at timestamptz, revoked_at timestamptz);
CREATE TABLE agentos.auth_sessions(
 id uuid PRIMARY KEY, account_id uuid NOT NULL REFERENCES agentos.auth_accounts(id), workspace_id uuid,
 UNIQUE(id,account_id),
 client text NOT NULL CHECK(client IN ('web','cli','native','recovery')),
 secret_hash bytea NOT NULL UNIQUE CHECK(octet_length(secret_hash)=32),
 authority_epoch bigint NOT NULL CHECK(authority_epoch>=0),
 created_at timestamptz NOT NULL, last_seen_at timestamptz NOT NULL, expires_at timestamptz NOT NULL,
 revoked_at timestamptz,
 CHECK(last_seen_at>=created_at AND last_seen_at<=expires_at),
 CHECK(expires_at>created_at AND expires_at<=created_at+interval '24 hours'),
 CHECK(client NOT IN ('cli','native') OR workspace_id IS NOT NULL),
 CHECK(client<>'recovery' OR workspace_id IS NULL),
 FOREIGN KEY(workspace_id,account_id) REFERENCES agentos.account_principals(workspace_id,account_id));
CREATE TABLE agentos.auth_challenges(
 id uuid PRIMARY KEY, account_id uuid REFERENCES agentos.auth_accounts(id),
 session_id uuid, CHECK(session_id IS NULL OR account_id IS NOT NULL),
 FOREIGN KEY(session_id,account_id) REFERENCES agentos.auth_sessions(id,account_id),
 purpose text NOT NULL CHECK(purpose IN ('bootstrap','login','enroll','recover','step_up','device')),
 challenge_hash bytea NOT NULL UNIQUE CHECK(octet_length(challenge_hash)=32),
 binding jsonb NOT NULL CHECK(jsonb_typeof(binding)='object'),
 created_at timestamptz NOT NULL, expires_at timestamptz NOT NULL, consumed_at timestamptz, revoked_at timestamptz,
 CHECK(expires_at>created_at AND expires_at<=created_at+interval '5 minutes'));
CREATE TABLE agentos.installation_security_head(
 singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
 position bigint NOT NULL DEFAULT 0 CHECK(position>=0), hash text NOT NULL DEFAULT '');
INSERT INTO agentos.installation_security_head(singleton) VALUES(true);
CREATE TABLE agentos.installation_security_journal(
 position bigint PRIMARY KEY CHECK(position>0), id uuid NOT NULL UNIQUE,
 actor uuid NOT NULL, body bytea NOT NULL, hash text NOT NULL,
 recorded_at timestamptz NOT NULL, changes jsonb NOT NULL CHECK(jsonb_typeof(changes)='array'));
CREATE INDEX installation_security_changes ON agentos.installation_security_journal USING gin(changes jsonb_path_ops);
CREATE FUNCTION agentos.governance_immutable() RETURNS trigger
 LANGUAGE plpgsql SET search_path=pg_catalog AS $$
 BEGIN RAISE EXCEPTION USING ERRCODE='42501', MESSAGE='governance.append_only'; END $$;
REVOKE ALL ON FUNCTION agentos.governance_immutable() FROM PUBLIC;
CREATE TRIGGER immutable_installation_security BEFORE UPDATE OR DELETE ON agentos.installation_security_journal
 FOR EACH ROW EXECUTE FUNCTION agentos.governance_immutable();
CREATE TRIGGER immutable_governance_roles BEFORE UPDATE OR DELETE ON agentos.governance_role_versions
 FOR EACH ROW EXECUTE FUNCTION agentos.governance_immutable();
CREATE TRIGGER no_truncate_installation_security BEFORE TRUNCATE ON agentos.installation_security_journal
 FOR EACH STATEMENT EXECUTE FUNCTION agentos.governance_immutable();
CREATE TRIGGER no_truncate_governance_roles BEFORE TRUNCATE ON agentos.governance_role_versions
 FOR EACH STATEMENT EXECUTE FUNCTION agentos.governance_immutable();
CREATE FUNCTION agentos.governance_person_consistent() RETURNS trigger
 LANGUAGE plpgsql SET search_path=pg_catalog,agentos AS $$
 BEGIN
 IF TG_TABLE_NAME='principals' THEN
  IF EXISTS(SELECT 1 FROM agentos.governance_principal_types t WHERE t.workspace_id=NEW.workspace_id
    AND t.principal_id=NEW.id AND t.person_id IS DISTINCT FROM NEW.person_id) THEN
   RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='governance.person_mismatch';
  END IF;
 ELSE
  IF NOT EXISTS(SELECT 1 FROM agentos.principals p WHERE p.workspace_id=NEW.workspace_id
    AND p.id=NEW.principal_id AND p.person_id IS NOT DISTINCT FROM NEW.person_id) THEN
   RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='governance.person_mismatch';
  END IF;
 END IF;
 RETURN NEW;
 END $$;
REVOKE ALL ON FUNCTION agentos.governance_person_consistent() FROM PUBLIC;
CREATE TRIGGER governance_principal_person BEFORE UPDATE OF person_id ON agentos.principals
 FOR EACH ROW EXECUTE FUNCTION agentos.governance_person_consistent();
CREATE TRIGGER governance_type_person BEFORE INSERT OR UPDATE ON agentos.governance_principal_types
 FOR EACH ROW EXECUTE FUNCTION agentos.governance_person_consistent();
"""
from .schema import DDL as CORE_DDL
ACCESS_BODY = CORE_DDL.split('CREATE FUNCTION require_access(', 1)[1].split(' AS $$', 1)[1].split('$$;', 1)[0]
GUARDED_ACCESS_BODY = ACCESS_BODY.replace('\nBEGIN\n', "\nBEGIN\n IF NOT EXISTS(SELECT 1 FROM agentos.governance_control WHERE singleton AND NOT recovery_required)\n AND NOT pg_has_role(session_user,(SELECT nspowner FROM pg_namespace WHERE nspname='agentos'),'MEMBER') THEN\n  RAISE EXCEPTION USING ERRCODE='42501', MESSAGE='governance.restore_fenced';\n END IF;\n", 1)
DIGEST = hashlib.sha256((DDL + repr(TABLES) + GUARDED_ACCESS_BODY + 'administration-only.v2').encode()).hexdigest()


def require_recovery_coverage(conn):
    """Verify all installed identity state; incomplete/old extensions refuse."""
    from .governance_recovery import verify
    return verify(conn)


def install(conn, *, runtime_role):
    """Atomic explicit expansion. An unknown existing extension is never adopted."""
    from psycopg import sql
    from uuid import uuid4
    from .schema import expected_versions

    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('agentos.governance.schema'))")
        owner = conn.execute("SELECT pg_get_userbyid(nspowner), pg_has_role(current_user,nspowner,'MEMBER') "
                             "FROM pg_namespace WHERE nspname='agentos'").fetchone()
        if not owner or not owner[1]:
            raise ValueError('governance.administration_required')
        role = conn.execute("SELECT rolsuper,rolbypassrls,pg_has_role(%s,%s,'MEMBER') "
                            "FROM pg_roles WHERE rolname=%s", (runtime_role, owner[0], runtime_role)).fetchone()
        if not role or any(role):
            raise ValueError('governance.privileged_runtime_role')
        if conn.execute('SELECT version,digest FROM agentos.schema_versions ORDER BY version').fetchall() != expected_versions():
            raise ValueError('governance.core_schema_mismatch')
        if conn.execute("SELECT to_regclass('agentos.governance_control')").fetchone()[0]:
            if conn.execute('SELECT schema_version,schema_digest FROM agentos.governance_control').fetchall() != [(VERSION,DIGEST)]:
                raise ValueError('governance.schema_mismatch')
            return
        body = conn.execute("SELECT prosrc FROM pg_proc WHERE oid='agentos.require_access(uuid,boolean)'::regprocedure").fetchone()[0]
        if body != ACCESS_BODY:
            raise ValueError('governance.access_guard_incompatible')
        conn.execute(DDL)
        conn.execute(sql.SQL('CREATE OR REPLACE FUNCTION agentos.require_access(project uuid,writing boolean) RETURNS void '
                            'LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,agentos AS {}')
                     .format(sql.Literal(GUARDED_ACCESS_BODY)))
        for table in TABLES:
            name = sql.Identifier('agentos', table)
            conn.execute(sql.SQL('ALTER TABLE {} ENABLE ROW LEVEL SECURITY').format(name))
            conn.execute(sql.SQL('ALTER TABLE {} FORCE ROW LEVEL SECURITY').format(name))
            conn.execute(sql.SQL('REVOKE ALL ON {} FROM PUBLIC, {}').format(name, sql.Identifier(runtime_role)))
            conn.execute(sql.SQL('CREATE POLICY administration ON {} TO {} USING(true) WITH CHECK(true)')
                         .format(name, sql.Identifier(owner[0])))
        from .governance_layout import signature
        from .governance_journal import append
        from psycopg.rows import dict_row
        layout = signature(conn, TABLES)
        conn.execute('INSERT INTO agentos.governance_control(singleton,schema_version,schema_digest,installation_id,bootstrap_actor,catalog_digest,recovery_generation) '
                     'VALUES(true,%s,%s,%s,%s,%s,%s)', (VERSION, DIGEST, uuid4(), uuid4(), layout, uuid4()))
        with conn.cursor(row_factory=dict_row) as cursor:
            control = cursor.execute('SELECT * FROM agentos.governance_control WHERE singleton').fetchone()
            append(cursor, control, operation='schema.install', target=control['installation_id'],
                   captures=[('governance_control', {'singleton': True}, None)])
