"""Versioned shared-team schema, installed only with migration authority."""

from __future__ import annotations

import hashlib

from .query_schema import DDL as QUERY_DDL


VERSION = 42
DDL = """
CREATE SCHEMA agentos;
REVOKE ALL ON SCHEMA agentos FROM PUBLIC;
SET LOCAL search_path TO agentos, pg_catalog;
CREATE TABLE schema_versions(version integer PRIMARY KEY, digest text NOT NULL);
CREATE TABLE workspaces(id uuid PRIMARY KEY, name text NOT NULL);
CREATE TABLE people(
 workspace_id uuid REFERENCES workspaces(id), id uuid NOT NULL, name text NOT NULL,
 PRIMARY KEY(workspace_id,id));
CREATE TABLE principals(
 workspace_id uuid NOT NULL, id uuid NOT NULL, person_id uuid NOT NULL,
 provider text NOT NULL, subject text NOT NULL, revoked boolean NOT NULL DEFAULT false,
 PRIMARY KEY(workspace_id,id), UNIQUE(workspace_id,provider,subject),
 FOREIGN KEY(workspace_id,person_id) REFERENCES people(workspace_id,id));
CREATE TABLE projects(
 workspace_id uuid REFERENCES workspaces(id), id uuid NOT NULL, name text NOT NULL,
 provider text, provider_repository_id text,
 PRIMARY KEY(workspace_id,id), UNIQUE(workspace_id,provider,provider_repository_id),
 CHECK((provider IS NULL) = (provider_repository_id IS NULL)));
CREATE TABLE hosts(
 workspace_id uuid REFERENCES workspaces(id), id uuid NOT NULL, name text NOT NULL,
 PRIMARY KEY(workspace_id,id));
CREATE TABLE checkouts(
 workspace_id uuid NOT NULL, host_id uuid NOT NULL, root text NOT NULL,
 project_id uuid NOT NULL, PRIMARY KEY(workspace_id,host_id,root),
 FOREIGN KEY(workspace_id,host_id) REFERENCES hosts(workspace_id,id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES projects(workspace_id,id));
CREATE TABLE memberships(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, principal_id uuid NOT NULL,
 role text NOT NULL CHECK(role IN ('reader','writer','owner')),
 PRIMARY KEY(workspace_id,project_id,principal_id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES projects(workspace_id,id),
 FOREIGN KEY(workspace_id,principal_id) REFERENCES principals(workspace_id,id));
CREATE TABLE journal_heads(
 workspace_id uuid PRIMARY KEY REFERENCES workspaces(id),
 position bigint NOT NULL DEFAULT 0 CHECK(position>=0), hash text NOT NULL DEFAULT '');
CREATE TABLE journal(
 workspace_id uuid NOT NULL, position bigint NOT NULL, id uuid NOT NULL,
 project_id uuid NOT NULL, principal_id uuid NOT NULL,
 stream text NOT NULL, version bigint NOT NULL CHECK(version>=0),
 kind text NOT NULL, body bytea NOT NULL, hash text NOT NULL,
 recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(workspace_id,position), UNIQUE(workspace_id,id),
 UNIQUE(workspace_id,stream,version),
 FOREIGN KEY(workspace_id,project_id) REFERENCES projects(workspace_id,id),
 FOREIGN KEY(workspace_id,principal_id) REFERENCES principals(workspace_id,id));
CREATE INDEX journal_project_position ON journal(workspace_id,project_id,position);
CREATE TABLE graph_heads(
 workspace_id uuid PRIMARY KEY REFERENCES workspaces(id), node_position bigint NOT NULL DEFAULT 0,
 node_hash text NOT NULL DEFAULT '', envelope_hash text NOT NULL DEFAULT '',
 edge_position bigint NOT NULL DEFAULT 0, edge_hash text NOT NULL DEFAULT '');
CREATE TABLE graph_nodes(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, id text NOT NULL,
 source_order bigint NOT NULL, type text NOT NULL, schema_version integer NOT NULL,
 payload bytea NOT NULL, provenance bytea NOT NULL, digest text NOT NULL,
 chain_hash text, envelope_commitment text, envelope_chain_hash text, created_at text NOT NULL,
 PRIMARY KEY(workspace_id,id), UNIQUE(workspace_id,source_order),
 FOREIGN KEY(workspace_id,project_id) REFERENCES projects(workspace_id,id));
CREATE INDEX graph_nodes_type ON graph_nodes(workspace_id,project_id,type,id);
CREATE TABLE graph_edges(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, id bigint NOT NULL,
 src text NOT NULL, dst text NOT NULL, type text NOT NULL,
 kind text NOT NULL CHECK(kind IN ('asserted','derived')),
 weight double precision, method text, created_at text NOT NULL, commitment text, chain_hash text,
 PRIMARY KEY(workspace_id,id),
 FOREIGN KEY(workspace_id,src) REFERENCES graph_nodes(workspace_id,id),
 FOREIGN KEY(workspace_id,dst) REFERENCES graph_nodes(workspace_id,id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES projects(workspace_id,id));
CREATE INDEX graph_edges_src ON graph_edges(workspace_id,src,type,id);
CREATE INDEX graph_edges_dst ON graph_edges(workspace_id,dst,type,id);
CREATE TABLE missions(
 workspace_id uuid NOT NULL, id text NOT NULL, project_id uuid NOT NULL,
 state text NOT NULL, version bigint NOT NULL CHECK(version>=0),
 run_id text, blocked_reason text, goal text NOT NULL,
 source_position bigint NOT NULL, updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(workspace_id,id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES projects(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES journal(workspace_id,position));
CREATE INDEX missions_project_state ON missions(workspace_id,project_id,state,updated_at,id);
CREATE TABLE commands(
 workspace_id uuid NOT NULL, principal_id uuid NOT NULL, operation text NOT NULL,
 key text NOT NULL, project_id uuid NOT NULL, digest text NOT NULL, result jsonb,
 PRIMARY KEY(workspace_id,principal_id,operation,key),
 FOREIGN KEY(workspace_id,project_id) REFERENCES projects(workspace_id,id),
 FOREIGN KEY(workspace_id,principal_id) REFERENCES principals(workspace_id,id));
CREATE TABLE effects(
 workspace_id uuid NOT NULL, id uuid NOT NULL, project_id uuid NOT NULL,
 mission_id text NOT NULL, source_position bigint NOT NULL, ordinal integer NOT NULL,
 effect text NOT NULL, state text NOT NULL DEFAULT 'pending'
   CHECK(state IN ('pending','claimed','delivered','ambiguous','failed')),
 claim_token uuid, lease_until timestamptz, attempts integer NOT NULL DEFAULT 0,
 receipt_id text, version bigint NOT NULL DEFAULT 0, PRIMARY KEY(workspace_id,id),
 UNIQUE(workspace_id,source_position,ordinal),
 FOREIGN KEY(workspace_id,mission_id) REFERENCES missions(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES journal(workspace_id,position),
 FOREIGN KEY(workspace_id,project_id) REFERENCES projects(workspace_id,id));
CREATE INDEX effects_pending ON effects(workspace_id,project_id,state,source_position);
CREATE TABLE jobs(
 workspace_id uuid NOT NULL, id text NOT NULL, project_id uuid NOT NULL, kind text NOT NULL,
 request_ref jsonb NOT NULL, meta jsonb NOT NULL, result_ref jsonb,
 status text NOT NULL CHECK(status IN ('queued','running','done','error')),
 version bigint NOT NULL, current_attempt integer NOT NULL,
 claim_token uuid, lease_until timestamptz, source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES projects(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES journal(workspace_id,position));
CREATE INDEX jobs_project_status ON jobs(workspace_id,project_id,status,id);
CREATE TABLE job_attempts(
 workspace_id uuid NOT NULL, job_id text NOT NULL, project_id uuid NOT NULL, attempt integer NOT NULL,
 status text NOT NULL, error_code text, retry_reason text,
 started_at timestamptz, finished_at timestamptz,
 PRIMARY KEY(workspace_id,job_id,attempt),
 FOREIGN KEY(workspace_id,job_id) REFERENCES jobs(workspace_id,id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES projects(workspace_id,id));
CREATE TABLE projection_generations(
 workspace_id uuid NOT NULL REFERENCES workspaces(id), id uuid NOT NULL,
 version integer NOT NULL, position bigint NOT NULL DEFAULT 0,
 hash text NOT NULL DEFAULT '', error text,
 state text NOT NULL CHECK(state IN ('building','active','retired')),
 PRIMARY KEY(workspace_id,id));
CREATE UNIQUE INDEX one_active_generation ON projection_generations(workspace_id)
 WHERE state='active';
CREATE TABLE mission_views(
 workspace_id uuid NOT NULL, generation_id uuid NOT NULL, mission_id text NOT NULL,
 project_id uuid NOT NULL, body jsonb NOT NULL, source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,generation_id,mission_id),
 FOREIGN KEY(workspace_id,generation_id) REFERENCES projection_generations(workspace_id,id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES projects(workspace_id,id));
CREATE INDEX mission_views_project ON mission_views(workspace_id,generation_id,project_id,mission_id);
CREATE FUNCTION require_access(project uuid, writing boolean) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,agentos AS $$
DECLARE ws uuid := nullif(current_setting('agentos.workspace_id',true),'')::uuid;
        actor uuid := nullif(current_setting('agentos.principal_id',true),'')::uuid;
        member_role text;
BEGIN
 PERFORM 1 FROM agentos.principals WHERE workspace_id=ws AND id=actor
   AND NOT revoked FOR SHARE;
 IF NOT FOUND THEN
   RAISE EXCEPTION USING ERRCODE='42501', MESSAGE='storage.principal_unavailable';
 END IF;
 IF project IS NULL THEN RETURN; END IF;
 SELECT role INTO member_role FROM agentos.memberships
   WHERE workspace_id=ws AND project_id=project AND principal_id=actor FOR SHARE;
 IF NOT FOUND OR (writing AND member_role NOT IN ('writer','owner')) THEN
   RAISE EXCEPTION USING ERRCODE='42501', MESSAGE='storage.project_forbidden';
 END IF;
END $$;
REVOKE ALL ON FUNCTION require_access(uuid,boolean) FROM PUBLIC;
"""

# Identity and projector writes belong to migration/administration workers,
# not the role used for requests. The service binds context after authentication;
# custom GUCs are not a defense against a compromised service with arbitrary SQL.
RUNTIME_WRITES = {
    "journal_heads": "SELECT, UPDATE", "journal": "SELECT, INSERT",
    "missions": "SELECT, INSERT, UPDATE", "commands": "SELECT, INSERT, UPDATE",
    "effects": "SELECT, INSERT, UPDATE",
    "graph_heads": "SELECT, UPDATE", "graph_nodes": "SELECT, INSERT",
    "graph_edges": "SELECT, INSERT",
    "jobs": "SELECT, INSERT, UPDATE", "job_attempts": "SELECT, INSERT, UPDATE",
}
PROJECT_TABLES = {"journal", "missions", "commands", "effects", "mission_views", "checkouts",
                  "graph_nodes", "graph_edges", "jobs", "job_attempts"}
WORKSPACE_TABLES = {"people", "principals", "projects", "hosts", "checkouts",
                    "memberships", "journal_heads", "journal", "missions", "commands",
                    "effects", "projection_generations", "mission_views",
                    "graph_heads", "graph_nodes", "graph_edges", "jobs", "job_attempts"}

V2_DDL = """
CREATE FUNCTION agentos.resolve_verified_identity(uuid,text,text) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,agentos AS $$
 SELECT id FROM agentos.principals
 WHERE workspace_id=$1 AND provider=$2 AND subject=$3 AND NOT revoked
$$;
REVOKE ALL ON FUNCTION agentos.resolve_verified_identity(uuid,text,text) FROM PUBLIC;
CREATE INDEX graph_nodes_project_order ON agentos.graph_nodes(workspace_id,project_id,source_order);
CREATE INDEX graph_edges_project_order ON agentos.graph_edges(workspace_id,project_id,id);
"""
# Version 2 also gives the schema owner an explicit administration RLS policy.
# FORCE RLS then needs no cluster-wide BYPASSRLS grant for catalog administration.
V2_DIGEST = hashlib.sha256((V2_DDL + "owner-administration-policy.v1:" + ",".join(sorted(WORKSPACE_TABLES))).encode()).hexdigest()

V3_DDL = """
ALTER TABLE agentos.missions ADD CONSTRAINT missions_project_identity UNIQUE(workspace_id,project_id,id);
CREATE TABLE agentos.queue_entries(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, mission_id text NOT NULL,
 entered_at timestamptz, interval bigint NOT NULL CHECK(interval>=0),
 version bigint NOT NULL CHECK(version>=0), source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,mission_id),
 FOREIGN KEY(workspace_id,project_id,mission_id) REFERENCES agentos.missions(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE INDEX queue_entries_waiting ON agentos.queue_entries(workspace_id,project_id,entered_at,mission_id)
 WHERE entered_at IS NOT NULL;
ALTER TABLE agentos.queue_entries ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.queue_entries FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.queue_entries USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM agentos.memberships m JOIN agentos.principals p
  ON p.workspace_id=m.workspace_id AND p.id=m.principal_id
  WHERE m.workspace_id=queue_entries.workspace_id AND m.project_id=queue_entries.project_id
  AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid AND NOT p.revoked)
) WITH CHECK (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM agentos.memberships m JOIN agentos.principals p
  ON p.workspace_id=m.workspace_id AND p.id=m.principal_id
  WHERE m.workspace_id=queue_entries.workspace_id AND m.project_id=queue_entries.project_id
  AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid
  AND NOT p.revoked AND m.role IN ('writer','owner'))
);
"""
V3_DIGEST = hashlib.sha256((V3_DDL + "queue-owner-policy-and-runtime-select-insert-update.v1").encode()).hexdigest()

V4_DDL = """
ALTER TABLE agentos.journal ALTER COLUMN project_id DROP NOT NULL;
ALTER TABLE agentos.journal ALTER COLUMN principal_id DROP NOT NULL;
ALTER TABLE agentos.journal ADD CONSTRAINT catalog_journal_scope CHECK (
 (project_id IS NOT NULL AND principal_id IS NOT NULL AND kind NOT LIKE 'catalog.%')
 OR (project_id IS NULL AND principal_id IS NULL AND kind='catalog.changed')
);
"""
# Existing project RLS denies null-project catalog rows to the runtime role.
V4_DIGEST = hashlib.sha256(V4_DDL.encode()).hexdigest()

V5_DDL = """
ALTER TABLE agentos.jobs ADD COLUMN accepted_at timestamptz;
UPDATE agentos.jobs j SET accepted_at=(
 SELECT recorded_at FROM agentos.journal e WHERE e.workspace_id=j.workspace_id
 AND e.stream='job:'||j.id AND e.kind='job.accepted' ORDER BY version LIMIT 1);
ALTER TABLE agentos.jobs ALTER COLUMN accepted_at SET NOT NULL;
ALTER TABLE agentos.jobs ALTER COLUMN accepted_at SET DEFAULT clock_timestamp();
ALTER TABLE agentos.jobs ADD COLUMN association_type text;
ALTER TABLE agentos.jobs ADD COLUMN association_id text;
ALTER TABLE agentos.jobs ADD COLUMN dismissed_at timestamptz;
ALTER TABLE agentos.jobs ADD COLUMN refresh_from_commit text;
ALTER TABLE agentos.jobs ADD COLUMN refresh_to_commit text;
ALTER TABLE agentos.jobs ADD CONSTRAINT job_association_pair CHECK ((association_type IS NULL)=(association_id IS NULL));
ALTER TABLE agentos.job_attempts ADD COLUMN retry_kind text;
ALTER TABLE agentos.job_attempts ADD COLUMN reasoning_effort text;
ALTER TABLE agentos.job_attempts ADD COLUMN error_ref jsonb;
ALTER TABLE agentos.job_attempts ADD COLUMN result_ref jsonb;
ALTER TABLE agentos.job_attempts ADD COLUMN stream_ref jsonb;
UPDATE agentos.job_attempts a SET result_ref=j.result_ref FROM agentos.jobs j
 WHERE a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt;
CREATE INDEX jobs_association ON agentos.jobs(workspace_id,project_id,association_type,association_id);
DO $$ BEGIN
 IF EXISTS(SELECT 1 FROM agentos.jobs j LEFT JOIN agentos.job_attempts a
   ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt
   WHERE a.status IS NULL OR a.status<>j.status) THEN
  RAISE EXCEPTION 'storage.selected_job_attempt_mismatch';
 END IF;
END $$;
ALTER TABLE agentos.jobs DROP COLUMN status;
ALTER TABLE agentos.jobs ADD CONSTRAINT job_version_valid CHECK(version>=0 AND current_attempt>0);
ALTER TABLE agentos.jobs ADD CONSTRAINT jobs_project_identity UNIQUE(workspace_id,project_id,id);
ALTER TABLE agentos.job_attempts ADD CONSTRAINT attempt_status_valid CHECK(status IN ('queued','running','done','error') AND attempt>0);
ALTER TABLE agentos.job_attempts ADD CONSTRAINT attempt_project_matches_job
 FOREIGN KEY(workspace_id,project_id,job_id) REFERENCES agentos.jobs(workspace_id,project_id,id);
ALTER TABLE agentos.jobs ADD CONSTRAINT selected_attempt_exists
 FOREIGN KEY(workspace_id,id,current_attempt) REFERENCES agentos.job_attempts(workspace_id,job_id,attempt)
 DEFERRABLE INITIALLY DEFERRED;
CREATE INDEX attempts_project_status ON agentos.job_attempts(workspace_id,project_id,status,job_id,attempt);
CREATE VIEW agentos.job_current WITH (security_invoker=true) AS
 SELECT j.*,a.status FROM agentos.jobs j JOIN agentos.job_attempts a
 ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt;
"""
V5_DIGEST = hashlib.sha256((V5_DDL + "job-current-runtime-select.v1").encode()).hexdigest()

V6_DDL = """
ALTER TABLE agentos.graph_nodes ADD CONSTRAINT graph_nodes_project_identity UNIQUE(workspace_id,project_id,id);
CREATE TABLE agentos.conversation_bindings(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, conversation_root text NOT NULL,
 revision_id text, mission_id text, updated_at timestamptz NOT NULL,
 version bigint NOT NULL CHECK(version>=0), source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,conversation_root),
 FOREIGN KEY(workspace_id,project_id,conversation_root) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,project_id,revision_id) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,project_id,mission_id) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE INDEX conversation_bindings_project ON agentos.conversation_bindings(workspace_id,project_id,updated_at,conversation_root);
ALTER TABLE agentos.conversation_bindings ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.conversation_bindings FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.conversation_bindings USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM agentos.memberships m JOIN agentos.principals p
 ON p.workspace_id=m.workspace_id AND p.id=m.principal_id
 WHERE m.workspace_id=conversation_bindings.workspace_id AND m.project_id=conversation_bindings.project_id
 AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid AND NOT p.revoked)
) WITH CHECK (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM agentos.memberships m JOIN agentos.principals p
 ON p.workspace_id=m.workspace_id AND p.id=m.principal_id
 WHERE m.workspace_id=conversation_bindings.workspace_id AND m.project_id=conversation_bindings.project_id
 AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid
 AND NOT p.revoked AND m.role IN ('writer','owner'))
);
"""
V6_DIGEST = hashlib.sha256((V6_DDL + "conversation-owner-and-runtime-grants.v1").encode()).hexdigest()


def expected_versions():
    from .replay_schema import DIGEST
    from .job_recovery_schema import DIGEST as RECOVERY_DIGEST
    from .deferral_schema import DIGEST as DEFERRAL_DIGEST
    from .github_schema import DIGEST as GITHUB_DIGEST
    from .process_schema import DIGEST as PROCESS_DIGEST
    from .admission_schema import DIGEST as ADMISSION_DIGEST
    from .process_registry_schema import DIGEST as PROCESS_REGISTRY_DIGEST
    from .launch_schema import DIGEST as LAUNCH_DIGEST
    from .assessment_schema import DIGEST as ASSESSMENT_DIGEST
    from .visibility_schema import DIGEST as VISIBILITY_DIGEST
    from .capacity_schema import DIGEST as CAPACITY_DIGEST
    from .policy_staging_schema import DIGEST as POLICY_STAGING_DIGEST
    from .bookkeeping_schema import DIGEST as BOOKKEEPING_DIGEST
    from .delivery_attempt_schema import DIGEST as DELIVERY_ATTEMPT_DIGEST
    from .credential_schema import DIGEST as CREDENTIAL_DIGEST
    from .security_schema import DIGEST as SECURITY_DIGEST
    from .launch_abort_schema import DIGEST as LAUNCH_ABORT_DIGEST
    from .bearer_schema import DIGEST as BEARER_DIGEST
    from .connector_schema import DIGEST as CONNECTOR_DIGEST
    from .action_schema import DIGEST as ACTION_DIGEST
    from .push_schema import DIGEST as PUSH_DIGEST
    from .github_runtime_schema import DIGEST as GITHUB_RUNTIME_DIGEST
    from .query_schema import DIGEST as QUERY_DIGEST
    return [(1, hashlib.sha256(DDL.encode()).hexdigest()), (2, V2_DIGEST), (3, V3_DIGEST),
            (4, V4_DIGEST), (5, V5_DIGEST), (6, V6_DIGEST), (7, DIGEST), (8, RECOVERY_DIGEST), (9, DEFERRAL_DIGEST), (10, GITHUB_DIGEST), (11, PROCESS_DIGEST), (12, ADMISSION_DIGEST), (13, PROCESS_REGISTRY_DIGEST), (14, LAUNCH_DIGEST), (15, ASSESSMENT_DIGEST), (16, VISIBILITY_DIGEST), (17, CAPACITY_DIGEST), (18, POLICY_STAGING_DIGEST), (19, BOOKKEEPING_DIGEST), (20, DELIVERY_ATTEMPT_DIGEST), (21, CREDENTIAL_DIGEST), (22, SECURITY_DIGEST), (23, LAUNCH_ABORT_DIGEST), (24, BEARER_DIGEST), (25, CONNECTOR_DIGEST), (26, ACTION_DIGEST), (27, PUSH_DIGEST), (28, GITHUB_RUNTIME_DIGEST), (29, QUERY_DIGEST), (30, V30_DIGEST), (31, V31_DIGEST), (32, V32_DIGEST), (33, V33_DIGEST), (34, V34_DIGEST), (35, V35_DIGEST), (36, V36_DIGEST), (37, V37_DIGEST), (38, V38_DIGEST), (39, V39_DIGEST), (40, V40_DIGEST), (41, V41_DIGEST), (42, V42_DIGEST)]


def _upgrade_current(conn, runtime_role, start=2):
    if start <= 2:
        _upgrade_v2(conn, runtime_role)
    if start <= 3:
        _upgrade_v3(conn, runtime_role)
    if start <= 4:
        _upgrade_v4(conn, runtime_role)
    if start <= 5:
        _upgrade_v5(conn, runtime_role)
    if start <= 6:
        _upgrade_v6(conn, runtime_role)
    if start <= 7:
        from .replay_schema import install as install_replay
        install_replay(conn, runtime_role)
    if start <= 8:
        from .job_recovery_schema import install as install_recoveries
        install_recoveries(conn, runtime_role)
    if start <= 9:
        from .deferral_schema import install as install_deferrals
        install_deferrals(conn, runtime_role)
    if start <= 10:
        from .github_schema import install as install_github
        install_github(conn, runtime_role)
    if start <= 11:
        from .process_schema import install as install_processes
        install_processes(conn, runtime_role)
    if start <= 12:
        from .admission_schema import install as install_admission
        install_admission(conn, runtime_role)
    if start <= 13:
        from .process_registry_schema import install as install_registry
        install_registry(conn, runtime_role)
    if start <= 14:
        from .launch_schema import install as install_launch
        install_launch(conn, runtime_role)
    if start <= 15:
        from .assessment_schema import install as install_assessments
        install_assessments(conn, runtime_role)
    if start <= 16:
        from .visibility_schema import install as install_visibility
        install_visibility(conn, runtime_role)
    if start <= 17:
        from .capacity_schema import install as install_capacity
        install_capacity(conn, runtime_role)
    if start <= 18:
        from .policy_staging_schema import install as install_policy_staging
        install_policy_staging(conn, runtime_role)
    if start <= 19:
        from .bookkeeping_schema import install as install_bookkeeping
        install_bookkeeping(conn, runtime_role)
    if start <= 20:
        from .delivery_attempt_schema import install as install_delivery_attempts
        install_delivery_attempts(conn, runtime_role)
    if start <= 21:
        from .credential_schema import install as install_credentials
        install_credentials(conn, runtime_role)
    if start <= 22:
        from .security_schema import install as install_security
        install_security(conn, runtime_role)
    if start <= 23:
        from .launch_abort_schema import install as install_launch_abort
        install_launch_abort(conn, runtime_role)
    if start <= 24:
        from .bearer_schema import install as install_bearer
        install_bearer(conn, runtime_role)
    if start <= 25:
        from .connector_schema import install as install_connectors
        install_connectors(conn, runtime_role)
    if start <= 26:
        from .action_schema import install as install_actions
        install_actions(conn, runtime_role)
    if start <= 27:
        from .push_schema import install as install_push
        install_push(conn, runtime_role)
    if start <= 28:
        from .github_runtime_schema import install as install_github_runtime
        install_github_runtime(conn, runtime_role)
    if start <= 29:
        from .query_schema import install as install_queries
        install_queries(conn, runtime_role)
    # The Brain read models need the query columns from version 29. Each runs
    # only once its predecessor is recorded, so an upgrade that stops early
    # (a deferred or failed earlier step) never runs them out of order.
    if start <= 30 and _recorded(conn, 29):
        _upgrade_v30(conn, runtime_role)
    if start <= 31 and _recorded(conn, 30):
        _upgrade_v31(conn)
    if start <= 32 and _recorded(conn, 31):
        _upgrade_v32(conn, runtime_role)
    if start <= 33 and _recorded(conn, 32):
        _upgrade_v33(conn)
    if start <= 34 and _recorded(conn, 33):
        _upgrade_v34(conn)
    if start <= 35 and _recorded(conn, 34):
        _upgrade_v35(conn)
    if start <= 36 and _recorded(conn, 35):
        _upgrade_v36(conn)
    if start <= 37 and _recorded(conn, 36):
        _upgrade_v37(conn)
    if start <= 38 and _recorded(conn, 37):
        _upgrade_v38(conn)
    if start <= 39 and _recorded(conn, 38):
        _upgrade_v39(conn, runtime_role)
    if start <= 40 and _recorded(conn, 39):
        _upgrade_v40(conn)
    if start <= 41 and _recorded(conn, 40):
        _upgrade_v41(conn)
    if start <= 42 and _recorded(conn, 41):
        _upgrade_v42(conn)


def _recorded(conn, version):
    return conn.execute('SELECT 1 FROM agentos.schema_versions WHERE version=%s', (version,)).fetchone() is not None


# Versions from 32 on tolerate the objects and records an earlier run left, so
# a record missing there reruns from that version even when later ones exist.
RERUN_SAFE_FROM = 32


def _upgrade_start(rows, versions):
    """The first unrecorded version, or None when the records do not continue ``versions``."""
    recorded = set(rows)
    if not rows or not recorded <= set(versions):
        return None
    start = next(version for version, digest in versions if (version, digest) not in recorded)
    if start < RERUN_SAFE_FROM and rows != versions[:len(rows)]:
        return None
    return start


def _upgrade_v6(conn, runtime_role):
    from psycopg import sql
    conn.execute(V6_DDL)
    owner = conn.execute("SELECT r.rolname FROM pg_namespace n JOIN pg_roles r ON r.oid=n.nspowner WHERE n.nspname='agentos'").fetchone()[0]
    conn.execute(sql.SQL("CREATE POLICY administration ON agentos.conversation_bindings TO {} USING(true) WITH CHECK(true)").format(sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON agentos.conversation_bindings TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(6,%s)", (V6_DIGEST,))


def _upgrade_v5(conn, runtime_role):
    from psycopg import sql
    conn.execute(V5_DDL)
    conn.execute(sql.SQL("GRANT SELECT ON agentos.job_current TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(5,%s)", (V5_DIGEST,))


def _upgrade_v4(conn, runtime_role):
    conn.execute(V4_DDL)
    conn.execute("INSERT INTO agentos.schema_versions VALUES(4,%s)", (V4_DIGEST,))


def _upgrade_v3(conn, runtime_role):
    from psycopg import sql

    conn.execute(V3_DDL)
    owner = conn.execute("SELECT r.rolname FROM pg_namespace n JOIN pg_roles r ON r.oid=n.nspowner "
                         "WHERE n.nspname='agentos'").fetchone()[0]
    conn.execute(sql.SQL("CREATE POLICY administration ON agentos.queue_entries TO {} USING(true) WITH CHECK(true)").format(sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON agentos.queue_entries TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(3,%s)", (V3_DIGEST,))


def _upgrade_v2(conn, runtime_role):
    from psycopg import sql

    owner = conn.execute("SELECT r.rolname FROM pg_namespace n JOIN pg_roles r ON r.oid=n.nspowner "
                         "WHERE n.nspname='agentos'").fetchone()[0]
    for table in sorted(WORKSPACE_TABLES):
        conn.execute(sql.SQL("CREATE POLICY administration ON {} TO {} USING (true) WITH CHECK (true)").format(
            sql.Identifier("agentos", table), sql.Identifier(owner)))
    conn.execute(V2_DDL)
    role = sql.Identifier(runtime_role)
    conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION agentos.resolve_verified_identity(uuid,text,text) TO {}").format(role))
    conn.execute(sql.SQL("GRANT SELECT ON agentos.schema_versions TO {}").format(role))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(2,%s)", (V2_DIGEST,))


def install(conn, *, runtime_role: str) -> None:
    """Install once; unknown versions/digests or privileged runtime roles refuse."""
    from psycopg import sql

    versions = expected_versions()
    with conn.transaction():
        if conn.info.server_version < 180000:
            raise ValueError("storage.postgresql_18_required")
        role = conn.execute(
            "SELECT rolsuper,rolbypassrls,pg_has_role(%s,current_user,'MEMBER') "
            "FROM pg_roles WHERE rolname=%s", (runtime_role, runtime_role)).fetchone()
        if role is None or any(role):
            raise ValueError("storage.privileged_runtime_role")
        exists = conn.execute("SELECT to_regnamespace('agentos')").fetchone()[0]
        if exists is not None:
            privileged = conn.execute("SELECT pg_has_role(%s,nspowner,'MEMBER') FROM pg_namespace "
                                      "WHERE nspname='agentos'", (runtime_role,)).fetchone()[0]
            if privileged:
                raise ValueError("storage.privileged_runtime_role")
            rows = conn.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall()
            if rows == versions:
                from .projections import check_brain_startup
                check_brain_startup(conn)
                return
            start = _upgrade_start([tuple(row) for row in rows], versions)
            if start is None:
                raise ValueError("storage.schema_version_mismatch")
            _upgrade_current(conn, runtime_role, start)
            return
        conn.execute(DDL)
        conn.execute("INSERT INTO schema_versions VALUES(%s,%s)", versions[0])
        role_name = sql.Identifier(runtime_role)
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA agentos TO {}").format(role_name))
        conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION agentos.require_access(uuid,boolean) TO {}").format(role_name))
        workspace = "workspace_id = nullif(current_setting('agentos.workspace_id',true),'')::uuid"
        principal = "principal_id = nullif(current_setting('agentos.principal_id',true),'')::uuid"
        access = ("EXISTS (SELECT 1 FROM agentos.memberships m WHERE "
                  "m.workspace_id={table}.workspace_id AND m.project_id={table}.project_id "
                  "AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid")
        for table in sorted(WORKSPACE_TABLES):
            name = sql.Identifier("agentos", table)
            conn.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(name))
            conn.execute(sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(name))
            condition = workspace
            if table != "principals":
                condition += (" AND EXISTS (SELECT 1 FROM agentos.principals p WHERE "
                              "p.workspace_id=" + table + ".workspace_id AND NOT p.revoked AND "
                              "p.id=nullif(current_setting('agentos.principal_id',true),'')::uuid)")
            if table == "memberships":
                condition += " AND " + principal
            elif table == "principals":
                condition += " AND NOT revoked AND id = nullif(current_setting('agentos.principal_id',true),'')::uuid"
            elif table == "projects":
                condition += (" AND EXISTS (SELECT 1 FROM agentos.memberships m WHERE "
                              "m.workspace_id=projects.workspace_id AND m.project_id=projects.id AND "
                              "m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid)")
            elif table in PROJECT_TABLES:
                condition += " AND " + access.format(table=table) + ")"
            if table == "commands":
                condition += " AND " + principal
            if table == "graph_edges":
                condition += (" AND EXISTS (SELECT 1 FROM agentos.graph_nodes n WHERE "
                              "n.workspace_id=graph_edges.workspace_id AND n.id=graph_edges.src) "
                              "AND EXISTS (SELECT 1 FROM agentos.graph_nodes n WHERE "
                              "n.workspace_id=graph_edges.workspace_id AND n.id=graph_edges.dst)")
            check = condition
            if table in PROJECT_TABLES and table in RUNTIME_WRITES:
                check += " AND " + access.format(table=table) + " AND m.role IN ('writer','owner'))"
            conn.execute(sql.SQL("CREATE POLICY scope ON {} USING ({}) WITH CHECK ({})").format(
                name, sql.SQL(condition), sql.SQL(check)))
            permissions = RUNTIME_WRITES.get(table, "SELECT")
            conn.execute(sql.SQL("GRANT {} ON {} TO {}").format(
                sql.SQL(permissions), name, role_name))
        _upgrade_current(conn, runtime_role)

# Version 30 adds derived Brain rows. Zero UUID names live maintenance;
# other IDs belong to the existing offline projection generations.
V30_DDL = """
CREATE TABLE agentos.idea_heads(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, generation_id uuid NOT NULL,
 family_root text NOT NULL, head_id text, status text, owner_root_creator text,
 repository_root text, source_position bigint NOT NULL, body jsonb NOT NULL,
 PRIMARY KEY(workspace_id,generation_id,project_id,family_root));
CREATE TABLE agentos.goal_targets(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, generation_id uuid NOT NULL,
 goal_id text NOT NULL, target_id text NOT NULL, source_position bigint NOT NULL, body jsonb NOT NULL,
 PRIMARY KEY(workspace_id,generation_id,project_id,goal_id,target_id));
CREATE FUNCTION agentos.brain_source_nodes(ws uuid, project uuid, boundary bigint)
 RETURNS SETOF agentos.graph_nodes LANGUAGE sql STABLE SET search_path=pg_catalog,agentos AS $$
 SELECT n.* FROM agentos.graph_nodes n
 WHERE n.workspace_id=ws AND n.project_id=project AND (boundary IS NULL OR EXISTS (
  SELECT 1 FROM agentos.journal j WHERE j.workspace_id=ws AND j.stream='node:'||n.id
  AND j.kind='graph.node_created' AND j.position<=boundary) OR (
  NOT EXISTS(SELECT 1 FROM agentos.journal j WHERE j.workspace_id=ws AND j.stream='node:'||n.id)
  AND EXISTS(SELECT 1 FROM agentos.journal j WHERE j.workspace_id=ws AND j.kind='graph.imported' AND j.position<=boundary)))
$$;
CREATE FUNCTION agentos.brain_source_edges(ws uuid, project uuid, boundary bigint)
 RETURNS SETOF agentos.graph_edges LANGUAGE sql STABLE SET search_path=pg_catalog,agentos AS $$
 SELECT e.* FROM agentos.graph_edges e
 WHERE e.workspace_id=ws AND e.project_id=project AND e.type='supersedes' AND e.kind='asserted'
 AND EXISTS(SELECT 1 FROM agentos.graph_nodes n WHERE n.workspace_id=ws AND n.project_id=project AND n.id=e.src)
 AND EXISTS(SELECT 1 FROM agentos.graph_nodes n WHERE n.workspace_id=ws AND n.project_id=project AND n.id=e.dst)
 AND (boundary IS NULL OR EXISTS (
  SELECT 1 FROM agentos.journal j WHERE j.workspace_id=ws AND j.stream='edge:'||e.id::text
  AND j.kind='graph.edge_created' AND j.position<=boundary) OR (
  NOT EXISTS(SELECT 1 FROM agentos.journal j WHERE j.workspace_id=ws AND j.stream='edge:'||e.id::text)
  AND EXISTS(SELECT 1 FROM agentos.journal j WHERE j.workspace_id=ws AND j.kind='graph.imported' AND j.position<=boundary)))
$$;
CREATE FUNCTION agentos.brain_expected_ideas(ws uuid, project uuid, boundary bigint, seed text)
 RETURNS TABLE(family_root text,head_id text,status text,owner_root_creator text,
 repository_root text,source_position bigint,body jsonb)
 LANGUAGE sql STABLE SET search_path=pg_catalog,agentos AS $$
 WITH RECURSIVE nodes AS MATERIALIZED (
  SELECT n.*,jsonb_build_object('id',id,'type',type,'schema_version',schema_version,
   'payload',query_payload,'provenance',query_provenance,'digest',digest,
   'created_at',created_at) AS document
  FROM agentos.brain_source_nodes(ws,project,boundary) n WHERE type='Idea'
 ), edges AS MATERIALIZED (SELECT * FROM agentos.brain_source_edges(ws,project,boundary)),
 links AS (SELECT e.src,e.dst FROM edges e JOIN nodes s ON s.id=e.src JOIN nodes d ON d.id=e.dst),
 reach(origin,id) AS (
  SELECT id,id FROM nodes WHERE seed IS NULL OR id=seed
  UNION
  SELECT r.origin,CASE WHEN l.src=r.id THEN l.dst ELSE l.src END
  FROM reach r JOIN links l ON l.src=r.id OR l.dst=r.id
 ), membership AS (
  SELECT id,min(origin COLLATE "C") AS root FROM reach GROUP BY id
 ), families AS (
  SELECT root,min(id COLLATE "C") AS family_root,
   jsonb_agg(n.document ORDER BY n.id COLLATE "C") AS members,
   array_agg(n.id ORDER BY n.id COLLATE "C") AS ids,
   max(n.id COLLATE "C") FILTER(WHERE NOT EXISTS(SELECT 1 FROM edges e WHERE e.dst=n.id)) AS head_id
  FROM membership m JOIN nodes n USING(id) GROUP BY root
 )
 SELECT f.family_root,f.head_id,h.query_payload->>'status',r.query_provenance->>'creator',
  coalesce(r.query_payload->>'repository_root',r.query_payload#>>'{repository,root}'),
  coalesce(h.source_order,r.source_order),jsonb_build_object('members',f.members,
   'links',coalesce((SELECT jsonb_agg(jsonb_build_array(l.src,l.dst) ORDER BY l.src COLLATE "C",l.dst COLLATE "C")
    FROM (SELECT DISTINCT src,dst FROM links WHERE src=ANY(f.ids)) l),'[]'::jsonb),
   'heads',coalesce((SELECT jsonb_agg(n.id ORDER BY n.id COLLATE "C") FROM nodes n WHERE n.id=ANY(f.ids)
     AND NOT EXISTS(SELECT 1 FROM edges e WHERE e.dst=n.id)),'[]'::jsonb))
 FROM families f JOIN nodes r ON r.id=f.family_root LEFT JOIN nodes h ON h.id=f.head_id
$$;
CREATE FUNCTION agentos.brain_expected_targets(ws uuid, project uuid, boundary bigint, goal text, target text)
 RETURNS TABLE(goal_id text,target_id text,source_position bigint,body jsonb)
 LANGUAGE sql STABLE SET search_path=pg_catalog,agentos AS $$
 SELECT query_payload->>'goal_id',query_payload->>'target_id',max(source_order),
  jsonb_agg(jsonb_build_object('id',id,'type',type,'schema_version',schema_version,
   'payload',query_payload,'provenance',query_provenance,'digest',digest,'created_at',created_at)
   ORDER BY id COLLATE "C")
 FROM agentos.brain_source_nodes(ws,project,boundary)
 WHERE type='Event' AND query_kind=md5('operator_brain.goal_target_added')
 AND query_payload->>'kind'='operator_brain.goal_target_added'
 AND query_payload->>'goal_id' IS NOT NULL AND query_payload->>'target_id' IS NOT NULL
 AND (goal IS NULL OR query_payload->>'goal_id'=goal)
 AND (target IS NULL OR query_payload->>'target_id'=target)
 GROUP BY query_payload->>'goal_id',query_payload->>'target_id'
$$;
"""
V30_DIGEST = hashlib.sha256((V30_DDL + 'scoped-brain-rows.v1').encode()).hexdigest()


def _member_access(table):
    """Bound workspace and an unrevoked member of the row's project; callers close the EXISTS."""
    return ("workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid "
            "AND EXISTS(SELECT 1 FROM agentos.memberships m JOIN agentos.principals p "
            "ON p.workspace_id=m.workspace_id AND p.id=m.principal_id "
            f"WHERE m.workspace_id={table}.workspace_id AND m.project_id={table}.project_id "
            "AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid AND NOT p.revoked")


def _upgrade_v30(conn, runtime_role):
    from psycopg import sql
    from .projections import LIVE, rebuild_brain, compare_brain
    conn.execute(V30_DDL)
    owner = conn.execute("SELECT r.rolname FROM pg_namespace n JOIN pg_roles r ON r.oid=n.nspowner "
                         "WHERE n.nspname='agentos'").fetchone()[0]
    for table in ('idea_heads', 'goal_targets'):
        name = sql.Identifier('agentos', table)
        conn.execute(sql.SQL('ALTER TABLE {} ENABLE ROW LEVEL SECURITY').format(name))
        conn.execute(sql.SQL('ALTER TABLE {} FORCE ROW LEVEL SECURITY').format(name))
        conn.execute(sql.SQL('CREATE POLICY administration ON {} TO {} USING(true) WITH CHECK(true)').format(name, sql.Identifier(owner)))
        access = _member_access(table)
        conn.execute(sql.SQL('CREATE POLICY scope_read ON {} FOR SELECT USING (' + access + '))').format(name))
        writing = access + " AND m.role IN ('writer','owner'))"
        conn.execute(sql.SQL('CREATE POLICY scope_write ON {} FOR ALL USING (' + writing +
                            ') WITH CHECK (' + writing + ')').format(name))
        conn.execute(sql.SQL('GRANT SELECT,INSERT,UPDATE,DELETE ON {} TO {}').format(name, sql.Identifier(runtime_role)))
    for signature in ('brain_source_nodes(uuid,uuid,bigint)', 'brain_source_edges(uuid,uuid,bigint)',
                      'brain_expected_ideas(uuid,uuid,bigint,text)', 'brain_expected_targets(uuid,uuid,bigint,text,text)'):
        conn.execute('REVOKE ALL ON FUNCTION agentos.' + signature + ' FROM PUBLIC')
        conn.execute(sql.SQL('GRANT EXECUTE ON FUNCTION agentos.' + signature + ' TO {}').format(sql.Identifier(runtime_role)))
    for (workspace,) in conn.execute('SELECT id FROM agentos.workspaces').fetchall():
        rebuild_brain(conn, workspace, LIVE)
        for (project,) in conn.execute('SELECT id FROM agentos.projects WHERE workspace_id=%s', (workspace,)).fetchall():
            for table in ('idea_heads', 'goal_targets'):
                if not compare_brain(conn, workspace, project, table=table):
                    raise ValueError('storage.projection_comparison_failed')
    conn.execute('INSERT INTO agentos.schema_versions VALUES(30,%s)', (V30_DIGEST,))


# Version 31 lets PostgreSQL inline the functions and walks one Idea family
# by index. Each OFFSET 0 subquery is a fence: it runs once per frontier or
# member row with an index lookup, so a seeded call costs the family size,
# not the project size, even when in-transaction statistics are stale.
_V30_FAMILY_GROUPS = V30_DDL[V30_DDL.index('  SELECT id,id FROM nodes'):
                             V30_DDL.index('AS ids,\n') + len('AS ids,\n')]
V31_IDEAS = """CREATE FUNCTION agentos.brain_expected_ideas(ws uuid, project uuid, boundary bigint, seed text)
 RETURNS TABLE(family_root text,head_id text,status text,owner_root_creator text,
 repository_root text,source_position bigint,body jsonb)
 LANGUAGE sql STABLE AS $$
 WITH RECURSIVE component(id) AS (
  SELECT n.id FROM agentos.brain_source_nodes(ws,project,boundary) n
  WHERE n.type='Idea' AND (seed IS NULL OR n.id=seed)
  UNION
  SELECT n.id FROM component c
  CROSS JOIN LATERAL (SELECT CASE WHEN e.src=c.id THEN e.dst ELSE e.src END AS id
   FROM agentos.brain_source_edges(ws,project,boundary) e WHERE e.src=c.id OR e.dst=c.id OFFSET 0) step
  CROSS JOIN LATERAL (SELECT n.id FROM agentos.brain_source_nodes(ws,project,boundary) n
   WHERE n.id=step.id AND n.type='Idea' OFFSET 0) n
  WHERE seed IS NOT NULL
 ), nodes AS MATERIALIZED (
  SELECT n.*,jsonb_build_object('id',n.id,'type',n.type,'schema_version',n.schema_version,
   'payload',n.query_payload,'provenance',n.query_provenance,'digest',n.digest,
   'created_at',n.created_at) AS document,
   ARRAY(SELECT e.src FROM agentos.brain_source_edges(ws,project,boundary) e WHERE e.dst=n.id OFFSET 0) AS sources
  FROM component c CROSS JOIN LATERAL (SELECT n.* FROM agentos.brain_source_nodes(ws,project,boundary) n
   WHERE n.id=c.id AND n.type='Idea' OFFSET 0) n
 ), links AS MATERIALIZED (
  SELECT s.src,d.id AS dst FROM nodes d CROSS JOIN LATERAL unnest(d.sources) s(src)
  WHERE s.src IN (SELECT id FROM nodes)
 ), reach(origin,id) AS (
""" + _V30_FAMILY_GROUPS + """   max(n.id COLLATE "C") FILTER(WHERE n.sources='{}') AS head_id,
   coalesce(jsonb_agg(n.id ORDER BY n.id COLLATE "C") FILTER(WHERE n.sources='{}'),'[]'::jsonb) AS heads
  FROM membership m JOIN nodes n USING(id) GROUP BY root
 )
 SELECT f.family_root,f.head_id,h.query_payload->>'status',r.query_provenance->>'creator',
  coalesce(r.query_payload->>'repository_root',r.query_payload#>>'{repository,root}'),
  coalesce(h.source_order,r.source_order),jsonb_build_object('members',f.members,
   'links',coalesce((SELECT jsonb_agg(jsonb_build_array(l.src,l.dst) ORDER BY l.src COLLATE "C",l.dst COLLATE "C")
    FROM (SELECT DISTINCT src,dst FROM links WHERE src=ANY(f.ids)) l),'[]'::jsonb),'heads',f.heads)
 FROM families f JOIN nodes r ON r.id=f.family_root LEFT JOIN nodes h ON h.id=f.head_id
$$;
"""
_V30_FUNCTIONS = V30_DDL[V30_DDL.index('CREATE FUNCTION'):]
V31_DDL = (_V30_FUNCTIONS[:_V30_FUNCTIONS.index('CREATE FUNCTION agentos.brain_expected_ideas')] + V31_IDEAS +
           _V30_FUNCTIONS[_V30_FUNCTIONS.index('CREATE FUNCTION agentos.brain_expected_targets'):]).replace(
    'CREATE FUNCTION', 'CREATE OR REPLACE FUNCTION').replace(
    'LANGUAGE sql STABLE SET search_path=pg_catalog,agentos AS', 'LANGUAGE sql STABLE AS')
V31_DIGEST = hashlib.sha256(V31_DDL.encode()).hexdigest()


def _upgrade_v31(conn):
    from .projections import LIVE, compare_brain
    conn.execute(V31_DDL)
    # CREATE OR REPLACE keeps privileges; clear the old function configuration.
    for signature in ('brain_source_nodes(uuid,uuid,bigint)', 'brain_source_edges(uuid,uuid,bigint)',
                      'brain_expected_ideas(uuid,uuid,bigint,text)', 'brain_expected_targets(uuid,uuid,bigint,text,text)'):
        conn.execute('ALTER FUNCTION agentos.' + signature + ' RESET ALL')
    for workspace, project in conn.execute('SELECT workspace_id,id FROM agentos.projects').fetchall():
        for table in ('idea_heads', 'goal_targets'):
            if not compare_brain(conn, workspace, project, LIVE, table=table):
                raise ValueError('storage.projection_comparison_failed')
    conn.execute('INSERT INTO agentos.schema_versions VALUES(31,%s)', (V31_DIGEST,))


# Version 32 records, per channel, the queued notification members that no
# digest attempt, digest outcome or legacy backoff covers, so pending() reads
# only those Receipts instead of the channel's history. The trigger fires for
# Receipt rows only and takes scope from the row, so bulk loads of other node
# types need no session settings. A payload without a query document is
# skipped; pending() then reads the full history instead of this record.
# Keys are digests so arbitrary long channel or member text stays indexable.
NOTIFICATION_TABLES = ('notification_attempted', 'notification_unattempted')
_QUEUED_MEMBER = ("coalesce(nullif(p->>'member_id',''),coalesce(p->>'mission','') || ':' || "
                  "coalesce(p->>'state','None') || ':' || coalesce(p->>'transition','None'))")
_MEMBER_ENTRIES = ("jsonb_array_elements(CASE WHEN jsonb_typeof(p->'members')='array' "
                   "THEN p->'members' ELSE '[]'::jsonb END) entry")
_ENTRY_MEMBER = "coalesce(entry->>'member_id',CASE WHEN jsonb_typeof(entry)='string' THEN entry #>> '{}' END)"
_COVER_TO_NEW = """  WITH covered AS (
   DELETE FROM agentos.notification_unattempted u WHERE u.workspace_id=NEW.workspace_id
   AND u.project_id=NEW.project_id AND u.channel_key=md5(receipt_channel) AND u.channel=receipt_channel
   AND (u.member_key,u.member_id) IN (SELECT c.member_key,c.member_id FROM agentos.notification_unattempted c
    WHERE c.workspace_id=NEW.workspace_id AND c.project_id=NEW.project_id AND c.channel_key=md5(receipt_channel)
    AND c.channel=receipt_channel AND c.receipt_id<=NEW.id)
   RETURNING u.member_id)
  INSERT INTO agentos.notification_attempted(workspace_id,project_id,channel,member_id)
  SELECT DISTINCT NEW.workspace_id,NEW.project_id,receipt_channel,member_id FROM covered ON CONFLICT DO NOTHING;
"""
V32_DDL = """
CREATE TABLE IF NOT EXISTS agentos.notification_attempted(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, channel text NOT NULL, member_id text NOT NULL,
 channel_key text GENERATED ALWAYS AS (md5(channel)) STORED,
 member_key text GENERATED ALWAYS AS (md5(member_id)) STORED,
 PRIMARY KEY(workspace_id,project_id,channel_key,member_key));
CREATE TABLE IF NOT EXISTS agentos.notification_unattempted(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, channel text NOT NULL,
 receipt_id text NOT NULL, member_id text NOT NULL,
 channel_key text GENERATED ALWAYS AS (md5(channel)) STORED,
 member_key text GENERATED ALWAYS AS (md5(member_id)) STORED,
 PRIMARY KEY(workspace_id,project_id,channel_key,receipt_id));
CREATE INDEX IF NOT EXISTS notification_unattempted_member
 ON agentos.notification_unattempted(workspace_id,project_id,channel_key,member_key);
""" + ''.join(f"""ALTER TABLE agentos.{table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.{table} FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS scope_read ON agentos.{table};
CREATE POLICY scope_read ON agentos.{table} FOR SELECT USING ({_member_access(table)}));
""" for table in NOTIFICATION_TABLES) + """CREATE OR REPLACE FUNCTION agentos.maintain_notification_members() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,agentos AS $$
DECLARE
 p jsonb := NEW.query_payload;
 receipt_channel text := NEW.query_payload->>'channel';
 queued_member text;
BEGIN
 IF receipt_channel IS NULL THEN
  RETURN NULL;
 END IF;
 IF p->>'effect'='state_notification' THEN
  queued_member := """ + _QUEUED_MEMBER + """;
  IF NOT EXISTS(SELECT 1 FROM agentos.notification_attempted a WHERE a.workspace_id=NEW.workspace_id
    AND a.project_id=NEW.project_id AND a.channel_key=md5(receipt_channel) AND a.channel=receipt_channel
    AND a.member_key=md5(queued_member) AND a.member_id=queued_member) THEN
   INSERT INTO agentos.notification_unattempted(workspace_id,project_id,channel,receipt_id,member_id)
    VALUES(NEW.workspace_id,NEW.project_id,receipt_channel,NEW.id,queued_member) ON CONFLICT DO NOTHING;
  END IF;
 ELSIF p->>'effect' IN ('notification_digest_attempt','notification_digest') THEN
  WITH members AS (
   SELECT DISTINCT """ + _ENTRY_MEMBER + """ AS member_id FROM """ + _MEMBER_ENTRIES + """
  ), recorded AS (
   INSERT INTO agentos.notification_attempted(workspace_id,project_id,channel,member_id)
   SELECT NEW.workspace_id,NEW.project_id,receipt_channel,member_id FROM members WHERE member_id IS NOT NULL
   ON CONFLICT DO NOTHING)
  DELETE FROM agentos.notification_unattempted u USING members m
   WHERE u.workspace_id=NEW.workspace_id AND u.project_id=NEW.project_id AND u.channel_key=md5(receipt_channel)
   AND u.channel=receipt_channel AND u.member_key=md5(m.member_id) AND u.member_id=m.member_id;
 END IF;
 -- A legacy backoff covers every queued member up to its id, including one
 -- whose receipt is inserted after the backoff with an earlier id.
 IF p->>'effect'='notification_digest_backoff' OR (p->>'effect'='state_notification' AND EXISTS(
   SELECT 1 FROM agentos.graph_nodes b WHERE b.workspace_id=NEW.workspace_id AND b.project_id=NEW.project_id
   AND b.type='Receipt' AND b.query_effect=md5('notification_digest_backoff')
   AND b.query_payload->>'effect'='notification_digest_backoff' AND b.query_payload->>'channel'=receipt_channel
   AND b.id>=NEW.id)) THEN
""" + _COVER_TO_NEW + """ END IF;
 RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION agentos.maintain_notification_members() FROM PUBLIC;
CREATE OR REPLACE TRIGGER graph_notification_members AFTER INSERT ON agentos.graph_nodes
 FOR EACH ROW WHEN (NEW.type='Receipt') EXECUTE FUNCTION agentos.maintain_notification_members();
"""
# The backfill rebuilds both tables from the same predicates as the trigger,
# so rerunning the upgrade over existing rows yields the same record.
_V32_RECEIPTS = """WITH receipts AS MATERIALIZED (
 SELECT workspace_id,project_id,id,query_payload AS p FROM agentos.graph_nodes
 WHERE type='Receipt' AND query_payload->>'channel' IS NOT NULL AND query_payload->>'effect' IN
  ('state_notification','notification_digest_attempt','notification_digest','notification_digest_backoff')
), queued AS (
 SELECT workspace_id,project_id,id,p->>'channel' AS channel,""" + _QUEUED_MEMBER + """ AS member_id
 FROM receipts WHERE p->>'effect'='state_notification'
)
"""
V32_BACKFILL = """DELETE FROM agentos.notification_unattempted;
DELETE FROM agentos.notification_attempted;
""" + _V32_RECEIPTS + """INSERT INTO agentos.notification_attempted(workspace_id,project_id,channel,member_id)
SELECT DISTINCT workspace_id,project_id,channel,member_id FROM (
 SELECT workspace_id,project_id,p->>'channel' AS channel,""" + _ENTRY_MEMBER + """ AS member_id
 FROM receipts CROSS JOIN LATERAL """ + _MEMBER_ENTRIES + """
 WHERE p->>'effect' IN ('notification_digest_attempt','notification_digest')
 UNION ALL
 SELECT q.workspace_id,q.project_id,q.channel,q.member_id FROM queued q JOIN (
  SELECT workspace_id,project_id,p->>'channel' AS channel,max(id) AS id FROM receipts
  WHERE p->>'effect'='notification_digest_backoff' GROUP BY 1,2,3) b USING(workspace_id,project_id,channel)
 WHERE q.id<=b.id
) attempted WHERE member_id IS NOT NULL ON CONFLICT DO NOTHING;
""" + _V32_RECEIPTS + """INSERT INTO agentos.notification_unattempted(workspace_id,project_id,channel,receipt_id,member_id)
SELECT q.workspace_id,q.project_id,q.channel,q.id,q.member_id FROM queued q WHERE NOT EXISTS (
 SELECT 1 FROM agentos.notification_attempted a WHERE a.workspace_id=q.workspace_id
 AND a.project_id=q.project_id AND a.channel_key=md5(q.channel) AND a.channel=q.channel
 AND a.member_key=md5(q.member_id) AND a.member_id=q.member_id)
ON CONFLICT DO NOTHING;
"""
V32_DIGEST = hashlib.sha256((V32_DDL + V32_BACKFILL + 'notification-members-owner-runtime-select.v1').encode()).hexdigest()


def v32_access(owner, runtime_role):
    """Owner administration and runtime SELECT; the trigger alone writes."""
    from psycopg import sql
    statements = []
    for table in NOTIFICATION_TABLES:
        name = sql.Identifier('agentos', table)
        statements += [sql.SQL('DROP POLICY IF EXISTS administration ON {}').format(name),
                       sql.SQL('CREATE POLICY administration ON {} TO {} USING(true) WITH CHECK(true)').format(
                           name, sql.Identifier(owner)),
                       sql.SQL('REVOKE ALL ON {} FROM {}').format(name, sql.Identifier(runtime_role)),
                       sql.SQL('GRANT SELECT ON {} TO {}').format(name, sql.Identifier(runtime_role))]
    return statements


def _upgrade_v32(conn, runtime_role):
    # Every statement tolerates objects left by an earlier run of this version.
    conn.execute(V32_DDL)
    owner = conn.execute("SELECT r.rolname FROM pg_namespace n JOIN pg_roles r ON r.oid=n.nspowner "
                         "WHERE n.nspname='agentos'").fetchone()[0]
    for statement in v32_access(owner, runtime_role):
        conn.execute(statement)
    conn.execute(V32_BACKFILL)
    conn.execute('INSERT INTO agentos.schema_versions VALUES(32,%s)', (V32_DIGEST,))


V33_DDL = """
CREATE INDEX IF NOT EXISTS attempts_unknown_outcome
 ON agentos.job_attempts(workspace_id,project_id,job_id,attempt)
 WHERE status='error' AND error_code='worker_outcome_unknown';
"""
V33_DIGEST = hashlib.sha256(V33_DDL.encode()).hexdigest()


def _upgrade_v33(conn):
    conn.execute(V33_DDL)
    conn.execute('INSERT INTO agentos.schema_versions VALUES(33,%s) ON CONFLICT (version) DO NOTHING',
                 (V33_DIGEST,))


def _replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError('storage.schema_source_changed')
    return text.replace(old, new)


# Version 34 flags each asserted edge with a missing endpoint, or whose
# endpoints and own project are not all the same, so a cross-project guard reads only the
# flagged edges instead of every edge in the workspace. The version 29
# populate_work_edge computes the flag on write; a node moved to another
# project refreshes its edges through the same refresh_work_edges.
_V29_WORK_EDGE = QUERY_DDL[QUERY_DDL.index('CREATE FUNCTION agentos.populate_work_edge()'):
                           QUERY_DDL.index('REVOKE ALL ON FUNCTION agentos.populate_work_edge()')]
V34_WORK_EDGE = _replace_once(_replace_once(_replace_once(_V29_WORK_EDGE,
    'CREATE FUNCTION', 'CREATE OR REPLACE FUNCTION'),
    '\n INTO NEW.query_source_order,NEW.query_target_order,NEW.query_work\n',
    ',\n  s.project_id<>NEW.project_id OR d.project_id<>NEW.project_id\n'
    ' INTO NEW.query_source_order,NEW.query_target_order,NEW.query_work,NEW.query_foreign\n'),
    ' NEW.query_work := coalesce(NEW.query_work,false);\n',
    ' NEW.query_work := coalesce(NEW.query_work,false);\n'
    " NEW.query_foreign := NEW.kind='asserted' AND coalesce(NEW.query_foreign,true);\n")
V34_DDL = """
ALTER TABLE agentos.graph_edges ADD COLUMN IF NOT EXISTS query_foreign boolean NOT NULL DEFAULT false;
""" + V34_WORK_EDGE + """REVOKE ALL ON FUNCTION agentos.populate_work_edge() FROM PUBLIC;
CREATE INDEX IF NOT EXISTS graph_foreign_edges ON agentos.graph_edges(workspace_id,type,id) WHERE query_foreign;
CREATE OR REPLACE TRIGGER graph_refresh_foreign_edges AFTER UPDATE OF project_id ON agentos.graph_nodes
 FOR EACH ROW WHEN (OLD.project_id IS DISTINCT FROM NEW.project_id)
 EXECUTE FUNCTION agentos.refresh_work_edges();
"""
# populate_work_edge recomputes the flag on every update, so the backfill only
# touches edges whose stored flag differs from it. A rerun restores a flag that
# was cleared by hand and leaves correct rows alone.
V34_BACKFILL = """UPDATE agentos.graph_edges e SET query_foreign=NOT e.query_foreign
WHERE e.query_foreign IS DISTINCT FROM (e.kind='asserted' AND NOT EXISTS(
 SELECT 1 FROM agentos.graph_nodes s JOIN agentos.graph_nodes d ON d.workspace_id=s.workspace_id
 WHERE s.workspace_id=e.workspace_id AND s.id=e.src AND d.id=e.dst
 AND s.project_id=e.project_id AND d.project_id=e.project_id));
"""
V34_DIGEST = hashlib.sha256((V34_DDL + V34_BACKFILL).encode()).hexdigest()


def _upgrade_v34(conn):
    conn.execute(V34_DDL)
    conn.execute(V34_BACKFILL)
    conn.execute('ANALYZE agentos.graph_edges')
    conn.execute('INSERT INTO agentos.schema_versions VALUES(34,%s) ON CONFLICT (version) DO NOTHING',
                 (V34_DIGEST,))


# Version 35 digests each node's payload target_key into an indexed column, so
# a Brain progress lookup by target_key reads the matching Events instead of
# every Event of its kind. Under row security only a leakproof comparison of
# a stored column can be an index condition; the payload path check cannot.
# A plain column filled by the version 29 trigger avoids rewriting graph_nodes.
_V29_QUERY_DOCUMENTS = QUERY_DDL[QUERY_DDL.index('CREATE FUNCTION agentos.populate_query_documents()'):
                                 QUERY_DDL.index('REVOKE ALL ON FUNCTION agentos.populate_query_documents()')]
V35_QUERY_DOCUMENTS = _replace_once(_replace_once(_V29_QUERY_DOCUMENTS,
    'CREATE FUNCTION', 'CREATE OR REPLACE FUNCTION'),
    ' NEW.query_provenance := agentos.query_document(NEW.provenance);\n',
    ' NEW.query_provenance := agentos.query_document(NEW.provenance);\n'
    " NEW.query_target_key := md5(NEW.query_payload->>'target_key');\n")
V35_DDL = """
ALTER TABLE agentos.graph_nodes ADD COLUMN IF NOT EXISTS query_target_key text;
""" + V35_QUERY_DOCUMENTS + """REVOKE ALL ON FUNCTION agentos.populate_query_documents() FROM PUBLIC;
CREATE INDEX IF NOT EXISTS graph_event_target_key ON agentos.graph_nodes
 (workspace_id,project_id,type,query_kind,query_target_key,id) WHERE query_target_key IS NOT NULL;
"""
# Setting only this column leaves the payload, type and project_id triggers
# idle. Rows whose stored digest already matches are skipped, so a rerun only
# repairs a value that was cleared or changed by hand.
V35_BACKFILL = """UPDATE agentos.graph_nodes SET query_target_key=md5(query_payload->>'target_key')
WHERE query_payload ? 'target_key' AND query_target_key IS DISTINCT FROM md5(query_payload->>'target_key');
"""
V35_DIGEST = hashlib.sha256((V35_DDL + V35_BACKFILL).encode()).hexdigest()


def _upgrade_v35(conn):
    conn.execute(V35_DDL)
    conn.execute(V35_BACKFILL)
    conn.execute('ANALYZE agentos.graph_nodes')
    conn.execute('INSERT INTO agentos.schema_versions VALUES(35,%s) ON CONFLICT (version) DO NOTHING',
                 (V35_DIGEST,))


# Version 36 orders each project's journal by kind and stream, newest version
# first, so the delivery tick's newest-cooldown-per-stream read walks only that
# kind's rows in the order DISTINCT ON keeps. The read compares kind with a
# parameter, which a partial index on one kind cannot serve in a generic plan.
V36_DDL = """
CREATE INDEX IF NOT EXISTS journal_project_kind_stream ON agentos.journal
 (workspace_id,project_id,kind,stream,version DESC);
"""
V36_DIGEST = hashlib.sha256(V36_DDL.encode()).hexdigest()


def _upgrade_v36(conn):
    conn.execute(V36_DDL)
    conn.execute('INSERT INTO agentos.schema_versions VALUES(36,%s) ON CONFLICT (version) DO NOTHING',
                 (V36_DIGEST,))


# ---- Version 37: reading-digest and Decision-title columns (indexes and columns only) ----
# The product-reading lookup scanned all 42,492 earlier readings for a digest
# it almost never finds: 495 ms on the live core, 2% of database time
# (2026-11-25). The recent-acknowledgement read compared every Decision's
# title (329 ms). Each gets a plain digest column, filled by the version 35
# trigger, as version 35 did for target_key. The columns are filled only for
# the nodes their readers name: a product-reading Event and a Decision. So the
# backfill reads those 50k rows through indexes, not every document in the
# table, while the step holds graph_nodes. The indexes are built after it.
READING_KIND = 'system_health.product_reading'
V37_QUERY_DOCUMENTS = _replace_once(V35_QUERY_DOCUMENTS,
    " NEW.query_target_key := md5(NEW.query_payload->>'target_key');\n",
    " NEW.query_target_key := md5(NEW.query_payload->>'target_key');\n"
    f" NEW.query_reading_digest := CASE WHEN NEW.type='Event' AND NEW.query_payload->>'kind'='{READING_KIND}'\n"
    "  THEN md5(NEW.query_payload->>'reading_digest') END;\n"
    " NEW.query_title := CASE WHEN NEW.type='Decision' THEN md5(NEW.query_payload->>'title') END;\n")
V37_DDL = """
ALTER TABLE agentos.graph_nodes ADD COLUMN IF NOT EXISTS query_reading_digest text;
ALTER TABLE agentos.graph_nodes ADD COLUMN IF NOT EXISTS query_title text;
""" + V37_QUERY_DOCUMENTS + """REVOKE ALL ON FUNCTION agentos.populate_query_documents() FROM PUBLIC;
"""
# The trigger computes both columns on update, so each statement only selects
# the rows to touch. A row whose stored digest already matches is skipped.
V37_BACKFILL = f"""UPDATE agentos.graph_nodes SET query_reading_digest=md5(query_payload->>'reading_digest')
WHERE type='Event' AND query_kind=md5('{READING_KIND}') AND query_payload->>'kind'='{READING_KIND}'
 AND query_reading_digest IS DISTINCT FROM md5(query_payload->>'reading_digest');
UPDATE agentos.graph_nodes SET query_title=md5(query_payload->>'title')
WHERE type='Decision' AND query_title IS DISTINCT FROM md5(query_payload->>'title');
"""
V37_INDEXES = """
CREATE INDEX IF NOT EXISTS graph_reading_digest ON agentos.graph_nodes
 (workspace_id,project_id,query_reading_digest,id) WHERE query_reading_digest IS NOT NULL;
CREATE INDEX IF NOT EXISTS graph_decision_title ON agentos.graph_nodes
 (workspace_id,project_id,query_title,id) WHERE query_title IS NOT NULL;
"""
V37_DIGEST = hashlib.sha256((V37_DDL + V37_BACKFILL + V37_INDEXES).encode()).hexdigest()


def _upgrade_v37(conn):
    conn.execute(V37_DDL)
    conn.execute(V37_BACKFILL)
    conn.execute(V37_INDEXES)
    conn.execute('INSERT INTO agentos.schema_versions VALUES(37,%s) ON CONFLICT (version) DO NOTHING',
                 (V37_DIGEST,))
# ---- End of version 37 ----


# ---- Version 38: Idea families replayed in linear time ----
# The full replay walked the supersedes graph once from every Idea revision,
# over an OR join no hash could serve: the cost grows with the square of a
# family's size, and one slowdown Idea has 1,206 revisions. On the live core
# (9,630 revisions, 1,879 families, 2026-11-26) it ran past 5 minutes as the
# runtime role and past several as the admin role. The Brain's projection
# check has a 30 s budget, so it failed every minute and readers fell back to
# history. The walk now starts from each family's oldest revision, the one
# that supersedes nothing, over links stored both ways, so a hash join serves
# each step: 10.7 s for the full replay and 14.9 s for the full comparison,
# with no row different from the live table. Every supersedes edge points
# from a newer revision to an older one, so each family has such a revision.
# The source of any edge that points to a newer revision also starts a walk,
# so a cycle can never drop a family. A seeded replay (one Idea's family, run
# on every Idea write) starts from its seed exactly as before.
_V31_REACH = """  SELECT id,id FROM nodes WHERE seed IS NULL OR id=seed
  UNION
  SELECT r.origin,CASE WHEN l.src=r.id THEN l.dst ELSE l.src END
  FROM reach r JOIN links l ON l.src=r.id OR l.dst=r.id
"""
_V38_REACH = """  SELECT id,id FROM nodes n WHERE id=seed OR seed IS NULL AND (
   NOT EXISTS (SELECT 1 FROM links l WHERE l.src=n.id)
   OR EXISTS (SELECT 1 FROM links l WHERE l.src=n.id AND l.dst COLLATE "C">n.id COLLATE "C"))
  UNION
  SELECT r.origin,w.b FROM reach r JOIN both_ways w ON w.a=r.id
"""
V38_DDL = _replace_once(_replace_once(V31_IDEAS, _V31_REACH, _V38_REACH),
    " ), reach(origin,id) AS (\n",
    " ), both_ways AS MATERIALIZED (\n  SELECT src AS a,dst AS b FROM links UNION ALL SELECT dst,src FROM links\n"
    " ), reach(origin,id) AS (\n").replace('CREATE FUNCTION', 'CREATE OR REPLACE FUNCTION')
V38_DIGEST = hashlib.sha256(V38_DDL.encode()).hexdigest()


def _upgrade_v38(conn):
    """Replace the replay, then prove it equals every project's live table before recording.

    The live rows were written by the version 31 replay, so equality proves the
    new walk reproduces it. An offline or active generation is table state the
    replay does not decide; its own activation and process checks compare it.
    """
    from .projections import LIVE, compare_brain
    conn.execute(V38_DDL)
    for workspace, project in conn.execute('SELECT workspace_id,id FROM agentos.projects').fetchall():
        if not compare_brain(conn, workspace, project, LIVE, table='idea_heads'):
            raise ValueError('storage.projection_comparison_failed')
    conn.execute('INSERT INTO agentos.schema_versions VALUES(38,%s) ON CONFLICT (version) DO NOTHING',
                 (V38_DIGEST,))
# ---- End of version 38 ----


# ---- Version 39: queue-groom latest state outside the journal ----
# The queue groomer records an observation every few minutes. On the live
# core (2026-11-26) queue.groom_observed held 161,963 journal rows, about
# 2,495 per idle day, and nearly every one repeated the previous outcome.
# Each row took the workspace commit-order lock. Now an unchanged observation
# only updates this table, without that lock. A changed outcome still appends
# its journal row and Receipt, and moves this row in the same transaction.
# The primary key keeps the table at one row per project.
QUEUE_GROOM_HEARTBEAT = 'queue_groom_heartbeat'
_V39_WRITING = _member_access(QUEUE_GROOM_HEARTBEAT) + " AND m.role IN ('writer','owner'))"
V39_DDL = f"""
CREATE TABLE IF NOT EXISTS agentos.{QUEUE_GROOM_HEARTBEAT}(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, observed_at text NOT NULL,
 fingerprint text NOT NULL, receipt_id text NOT NULL, version bigint NOT NULL CHECK(version>=0),
 source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,project_id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES agentos.projects(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
ALTER TABLE agentos.{QUEUE_GROOM_HEARTBEAT} ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.{QUEUE_GROOM_HEARTBEAT} FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS scope_read ON agentos.{QUEUE_GROOM_HEARTBEAT};
CREATE POLICY scope_read ON agentos.{QUEUE_GROOM_HEARTBEAT} FOR SELECT USING ({_member_access(QUEUE_GROOM_HEARTBEAT)}));
DROP POLICY IF EXISTS scope_write ON agentos.{QUEUE_GROOM_HEARTBEAT};
CREATE POLICY scope_write ON agentos.{QUEUE_GROOM_HEARTBEAT} FOR ALL USING ({_V39_WRITING}) WITH CHECK ({_V39_WRITING});
"""
V39_DIGEST = hashlib.sha256((V39_DDL + 'owner-administration-runtime-select-insert-update.v1').encode()).hexdigest()


def _upgrade_v39(conn, runtime_role):
    """Create the table and its access; every statement tolerates an earlier run."""
    from psycopg import sql
    conn.execute(V39_DDL)
    owner = conn.execute("SELECT r.rolname FROM pg_namespace n JOIN pg_roles r ON r.oid=n.nspowner "
                         "WHERE n.nspname='agentos'").fetchone()[0]
    name = sql.Identifier('agentos', QUEUE_GROOM_HEARTBEAT)
    conn.execute(sql.SQL('DROP POLICY IF EXISTS administration ON {}').format(name))
    conn.execute(sql.SQL('CREATE POLICY administration ON {} TO {} USING(true) WITH CHECK(true)').format(
        name, sql.Identifier(owner)))
    # No DELETE: a row lives as long as its project.
    conn.execute(sql.SQL('REVOKE ALL ON {} FROM PUBLIC, {}').format(name, sql.Identifier(runtime_role)))
    conn.execute(sql.SQL('GRANT SELECT,INSERT,UPDATE ON {} TO {}').format(name, sql.Identifier(runtime_role)))
    conn.execute('INSERT INTO agentos.schema_versions VALUES(39,%s) ON CONFLICT (version) DO NOTHING',
                 (V39_DIGEST,))
# ---- End of version 39 ----


# ---- Version 40: no undeliverable notification members ----
# The record of unattempted notification members grew with rows no digest
# would ever attempt. Failed-effect review prompts are written with
# "queued": false on the in_app channel, which nothing delivers (372 rows on
# 2026-11-27, about five a day; the owner hears of the failure through the
# ordinary warning). ntfy was retired in 7e6cfa30 ("APNs is the only
# notification channel"), stranding its 1,556 members. The trigger now skips
# a member its receipt marks unqueued, and this version drops both kinds of
# row once. pending() reads members by channel, so no delivered channel
# changes, and rebuilding from scratch (version 32, then this one) still
# yields the record the trigger keeps.
_V40_QUEUED = "IF p->>'effect'='state_notification' THEN"
_V40_DELIVERABLE = "IF p->>'effect'='state_notification' AND p->>'queued' IS DISTINCT FROM 'false' THEN"
_V40_TRIGGER = V32_DDL[V32_DDL.index('CREATE OR REPLACE FUNCTION agentos.maintain_notification_members()'):]
assert _V40_TRIGGER.count(_V40_QUEUED) == 1
V40_DDL = _V40_TRIGGER.replace(_V40_QUEUED, _V40_DELIVERABLE) + """DELETE FROM agentos.notification_unattempted u
 USING agentos.graph_nodes n WHERE n.workspace_id=u.workspace_id AND n.project_id=u.project_id
 AND n.id=u.receipt_id AND n.type='Receipt' AND n.query_payload->>'queued'='false';
DELETE FROM agentos.notification_unattempted WHERE channel_key=md5('ntfy') AND channel='ntfy';
"""
V40_DIGEST = hashlib.sha256(V40_DDL.encode()).hexdigest()


def _upgrade_v40(conn):
    conn.execute(V40_DDL)
    conn.execute('INSERT INTO agentos.schema_versions VALUES(40,%s) ON CONFLICT (version) DO NOTHING',
                 (V40_DIGEST,))
# ---- End of version 40 ----


# ---- Version 41: access policies check membership once per statement ----
# Each policy tested the principal and the row's project membership with
# subqueries correlated to the row. Policy quals run before any filter that
# is not leakproof (->>, convert_from), so they ran on every row an index
# returned, and each graph_edges row ran them again inside both end-node
# lookups. A row must carry the bound workspace, so the same tests need
# nothing from the row: the principal check and the principal's project list
# are now uncorrelated subqueries, which run once per statement (InitPlans).
# Who sees and writes what is unchanged: the bound workspace, an unrevoked
# principal, the row's project among that principal's memberships, writer or
# owner for writes, and both visible end nodes for an edge. Only DROP and
# CREATE POLICY run here, never a table rewrite.
_BOUND_WORKSPACE = "nullif(current_setting('agentos.workspace_id',true),'')::uuid"
_BOUND_PRINCIPAL = "nullif(current_setting('agentos.principal_id',true),'')::uuid"
_V41_PRINCIPAL = ("EXISTS (SELECT 1 FROM agentos.principals p WHERE p.workspace_id=" + _BOUND_WORKSPACE +
                  " AND NOT p.revoked AND p.id=" + _BOUND_PRINCIPAL + ")")


def _v41_projects(writing=False, joined=False):
    """The bound principal's projects in the bound workspace, as one array.

    ``joined`` keeps the unrevoked-principal join that the version 3, 6, 30
    and 32 policies carry inside their membership test.
    """
    source = ("agentos.memberships m JOIN agentos.principals p ON p.workspace_id=m.workspace_id "
              "AND p.id=m.principal_id" if joined else "agentos.memberships m")
    return ("ARRAY(SELECT m.project_id FROM " + source + " WHERE m.workspace_id=" + _BOUND_WORKSPACE +
            " AND m.principal_id=" + _BOUND_PRINCIPAL + (" AND NOT p.revoked" if joined else "") +
            (" AND m.role IN ('writer','owner')" if writing else "") + ")")


def _v41_member_of(column, projects):
    """``column`` is one of ``projects``. IS TRUE keeps the test out of index
    conditions: an index range over every member project replaced the
    narrower indexes the readers were tuned to (the flagged-edge guard read
    every edge of the project). A NULL hides or refuses a row either way."""
    return "(" + column + "=ANY(" + projects + ")) IS TRUE"


def _v41_scope(table):
    """The version 1 ``scope`` policy of a workspace table, without row correlation."""
    condition = "workspace_id=" + _BOUND_WORKSPACE + " AND " + _V41_PRINCIPAL
    if table == "memberships":
        condition += " AND principal_id=" + _BOUND_PRINCIPAL
    elif table == "projects":
        condition += " AND " + _v41_member_of("id", _v41_projects())
    elif table in PROJECT_TABLES:
        condition += " AND " + _v41_member_of("project_id", _v41_projects())
    if table == "commands":
        condition += " AND principal_id=" + _BOUND_PRINCIPAL
    if table == "graph_edges":
        # Each end node stays a lookup by key. Once the node policy became
        # cheap, generic plans hashed every visible node of the workspace
        # for each end instead (480k rows twice: 188 ms against 97 ms for a
        # 10k-edge read in the benchmark); OFFSET 0 keeps the per-row lookup.
        condition += (" AND EXISTS (SELECT 1 FROM agentos.graph_nodes n WHERE "
                      "n.workspace_id=graph_edges.workspace_id AND n.id=graph_edges.src OFFSET 0) "
                      "AND EXISTS (SELECT 1 FROM agentos.graph_nodes n WHERE "
                      "n.workspace_id=graph_edges.workspace_id AND n.id=graph_edges.dst OFFSET 0)")
    check = condition
    if table in PROJECT_TABLES and table in RUNTIME_WRITES:
        check += " AND " + _v41_member_of("project_id", _v41_projects(writing=True))
    return condition, check


def _v41_member(writing=False):
    """The version 3, 6, 30 and 32 member test, without row correlation."""
    return "workspace_id=" + _BOUND_WORKSPACE + " AND " + _v41_member_of("project_id", _v41_projects(writing, joined=True))


def _v41_policy(table, name, command, using, check=None):
    return (f"DROP POLICY IF EXISTS {name} ON agentos.{table};\n"
            f"CREATE POLICY {name} ON agentos.{table}{command} USING ({using})"
            + (f" WITH CHECK ({check})" if check else "") + ";\n")


# principals compares only its own row and keeps its version 1 policy.
V41_DDL = ''.join(_v41_policy(table, "scope", "", *_v41_scope(table))
                  for table in sorted(WORKSPACE_TABLES - {"principals"})) + ''.join(
    _v41_policy(table, "scope", "", _v41_member(), _v41_member(writing=True))
    for table in ("conversation_bindings", "queue_entries")) + ''.join(
    _v41_policy(table, "scope_read", " FOR SELECT", _v41_member())
    for table in NOTIFICATION_TABLES + ("goal_targets", "idea_heads", QUEUE_GROOM_HEARTBEAT)) + ''.join(
    _v41_policy(table, "scope_write", " FOR ALL", _v41_member(writing=True), _v41_member(writing=True))
    for table in ("goal_targets", "idea_heads", QUEUE_GROOM_HEARTBEAT))
V41_DIGEST = hashlib.sha256(V41_DDL.encode()).hexdigest()


def _upgrade_v41(conn):
    conn.execute(V41_DDL)
    conn.execute('INSERT INTO agentos.schema_versions VALUES(41,%s) ON CONFLICT (version) DO NOTHING',
                 (V41_DIGEST,))
# ---- End of version 41 ----


# ---- Version 42: a query document for a record that holds U+0000 ----
# PostgreSQL jsonb cannot hold U+0000, so query_document returned NULL for a
# record that holds one. A single such record sent every read of its node
# type in the project to the full-payload fallback, and the fallback raised
# on that same record. On 2026-11-29 a Build's test printed a NUL byte, the
# output was stored, and the project could not be opened after a restart.
# The derived document now holds U+FFFD where the record holds U+0000. The
# stored bytes and their digest do not change. An escape after an even
# number of backslashes is a real U+0000; after an odd number it is the text
# backslash-u-0-0-0-0 and stays as written.
V42_DDL = r"""
CREATE OR REPLACE FUNCTION agentos.query_document(body bytea) RETURNS jsonb
LANGUAGE plpgsql STABLE SET search_path=pg_catalog AS $$
BEGIN
 RETURN convert_from(body,'UTF8')::jsonb;
EXCEPTION WHEN data_exception THEN
 BEGIN
  RETURN regexp_replace(convert_from(body,'UTF8'),
   '(?<!\\)((?:\\\\)*)\\u0000', '\1\\ufffd', 'g')::jsonb;
 EXCEPTION WHEN data_exception THEN
  -- Still not JSON that PostgreSQL can represent. Retain the bytes; scoped
  -- readers fall back to their original predicates.
  RETURN NULL;
 END;
END $$;
"""
V42_BACKFILL = """UPDATE agentos.graph_nodes SET query_payload=agentos.query_document(payload),
 query_provenance=agentos.query_document(provenance)
WHERE query_payload IS NULL OR query_provenance IS NULL;
"""
V42_DIGEST = hashlib.sha256((V42_DDL + V42_BACKFILL).encode()).hexdigest()


def _upgrade_v42(conn):
    conn.execute(V42_DDL)
    conn.execute(V42_BACKFILL)
    conn.execute('INSERT INTO agentos.schema_versions VALUES(42,%s) ON CONFLICT (version) DO NOTHING',
                 (V42_DIGEST,))
# ---- End of version 42 ----
