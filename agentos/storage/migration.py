"""Atomic adoption of the currently supported domains from one frozen source."""

import hashlib

from agentos.postgres_import import _private_snapshot
from . import recovery
from .admission_import import import_admission
from .artifact_import import import_artifacts
from .conversation_import import import_conversations
from .database import StorageError
from .deferral_import import import_deferrals
from .github_import import import_github
from .job_import import import_jobs
from .process_import import import_processes
from .legacy import import_graph
from .queue_import import import_queue
from .workflow_import import import_workflows
from .policy_staging_import import import_staging
from .bookkeeping_import import import_bookkeeping
from .credential_import import import_credentials
from .security_import import import_security
from .security_source import FIELDS as SECURITY_TABLES
from .remote_health_import import import_remote_health
from .github_cache_import import import_caches
from .github_cache import TABLES as GITHUB_CACHE_TABLES


TABLES = frozenset({"nodes", "edges", "meta", "missions", "mission_workflow",
                   "workflow_effect_outbox", "conversations", "mission_queue",
                   "planning_jobs", "planning_job_attempts", "planning_job_retries", "github_deferrals",
                   "github_repository_links", "github_webhook_deliveries", "processes", "wedged_idle_samples",
                   "mission_launch_reservations", "mission_launch_claims", "admission_evidence_state", "admission_claim_evidence"})


def coverage(source, *, policy_staging=False, bookkeeping=False, credentials=False, security=False, remote_health=False, github_observations=False):
    """Names only: never read credentials or claim unknown tables were adopted."""
    tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = TABLES - tables
    if missing:
        raise StorageError("storage.migration_source_tables_missing: " + ",".join(sorted(missing)))
    imported = TABLES | ({"policy_change_staging"} & tables if policy_staging else set())
    if bookkeeping:
        imported |= {"service_counters", "queue_groom_state"} & tables
    if credentials:
        imported |= {"agent_principals"} & tables
    if security:
        imported |= set(SECURITY_TABLES) & tables
    if remote_health:
        imported |= {'remote_pool_health'} & tables
    if github_observations:
        imported |= GITHUB_CACHE_TABLES & tables
    return {"imported_tables": sorted(imported),
            "unimported_tables": sorted(tables - imported - {"sqlite_sequence"}),
            "sqlite_internal_tables": sorted(tables & {"sqlite_sequence"}),
            "complete_migration": False}


def import_snapshot(conn, snapshot, scope, *, node_projects, edge_projects,
                    anchor_project, mission_projects, conversation_projects,
                    queue_projects, job_projects, deferral_projects, delivery_projects,
                    repository_projects, process_projects, admission_projects, streams, blobs, artifacts=None, policy_staging=None,
                    bookkeeping=False, credential_mapping=None, security=False, remote_health=False, github_observations=None):
    """Commit all supported domains together, or leave the native target unchanged.

    Requires an idle administration connection and complete explicit mappings.
    The existing importers validate their own schemas, history, and permissions.
    Unknown tables remain unimported and are reported. This does not fence old
    writers, reconcile external effects, or make a service ready for cutover.
    Staged blobs survive rollback; no reference to them commits on failure.
    """
    from psycopg.pq import TransactionStatus

    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise StorageError("storage.migration_idle_connection_required")
    if type(bookkeeping) is not bool:
        raise ValueError("storage.bookkeeping_selection_invalid")
    if type(security) is not bool:
        raise ValueError("storage.security_selection_invalid")
    if type(remote_health) is not bool:
        raise ValueError('storage.remote_health_selection_invalid')
    mappings = [dict(mapping) for mapping in (node_projects, edge_projects, mission_projects,
                                              conversation_projects, queue_projects, job_projects, deferral_projects,
                                              delivery_projects, repository_projects, process_projects, admission_projects)]
    nodes, edges, missions, conversations, queue, jobs, deferrals, deliveries, repositories, processes, admission = mappings
    streams = dict(streams)
    credential_mapping = dict(credential_mapping) if credential_mapping is not None else None
    if artifacts is not None:
        artifacts = ({'sources': {name: {'root': item['root'], 'projects': dict(item['projects'])}
                                 for name, item in artifacts['sources'].items()}} if 'sources' in artifacts
                     else {"root": artifacts["root"], "projects": dict(artifacts["projects"])})
    if policy_staging is not None:
        policy_staging = {**policy_staging, "projects": dict(policy_staging["projects"])}
    if github_observations is not None:
        if set(github_observations) != {'pull_projects'}:
            raise ValueError('storage.github_cache_selection_invalid')
        github_observations = {'pull_projects': dict(github_observations['pull_projects'])}
    with conn.transaction():
        # Recovery can inspect the entire import before commit in this snapshot.
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        if not conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]:
            raise StorageError("storage.migration_admin_required")
        with _private_snapshot(snapshot) as frozen:
            inventory = coverage(frozen.operational(), policy_staging=policy_staging is not None, bookkeeping=bookkeeping,
                                 credentials=credential_mapping is not None, security=security, remote_health=remote_health,
                                 github_observations=github_observations is not None)
            with frozen.db_path.open("rb") as body:
                digest = hashlib.file_digest(body, "sha256").hexdigest()
            source = frozen.db_path
            reports = {}
            reports["graph"] = import_graph(conn, source, scope, node_projects=nodes,
                edge_projects=edges, anchor_project=anchor_project, blobs=blobs)
            reports["workflow"] = import_workflows(conn, source, scope, mission_projects=missions, blobs=blobs)
            reports["conversations"] = import_conversations(conn, source, scope, conversation_projects=conversations, blobs=blobs)
            reports["queue"] = import_queue(conn, source, scope, mission_projects=queue, blobs=blobs)
            reports["jobs"] = import_jobs(conn, source, scope, job_projects=jobs, streams=streams, blobs=blobs)
            reports["github_deferrals"] = import_deferrals(conn, source, scope, deferral_projects=deferrals,
                                                          anchor_project=anchor_project, blobs=blobs)
            reports["github_ledgers"] = import_github(conn, source, scope, delivery_projects=deliveries,
                repository_projects=repositories, anchor_project=anchor_project, blobs=blobs)
            reports["process_observations"] = import_processes(conn, source, scope, process_projects=processes,
                anchor_project=anchor_project, blobs=blobs)
            reports["admission_holds"] = import_admission(conn, source, scope, admission_projects=admission,
                anchor_project=anchor_project, blobs=blobs)
            if artifacts is not None:
                if 'sources' in artifacts:
                    from .artifact_sets import import_sets
                    reports['artifacts'] = import_sets(conn, artifacts['sources'], scope, anchor_project=anchor_project, blobs=blobs)
                else:
                    reports["artifacts"] = import_artifacts(conn, artifacts["root"], scope,
                        artifact_projects=artifacts["projects"], anchor_project=anchor_project, blobs=blobs)
            if policy_staging is not None:
                reports["policy_staging"] = import_staging(conn, source, scope, **policy_staging,
                    anchor_project=anchor_project, blobs=blobs)
            if bookkeeping:
                reports["bookkeeping_history"] = import_bookkeeping(conn, source, scope, anchor_project=anchor_project, blobs=blobs)
            if credential_mapping is not None:
                reports["credential_history"] = import_credentials(conn, source, scope, principal_mapping=credential_mapping,
                    anchor_project=anchor_project, blobs=blobs)
            if security:
                reports["security_history"] = import_security(conn, source, scope, anchor_project=anchor_project, blobs=blobs)
            if remote_health:
                reports['remote_pool_health'] = import_remote_health(conn, source, scope, anchor_project=anchor_project, blobs=blobs)
            if github_observations is not None:
                reports['github_observations'] = import_caches(conn, source, scope, **github_observations,
                    anchor_project=anchor_project, blobs=blobs)
            verified = recovery.verify(conn, scope.workspace, blobs)
            if not verified["healthy"]:
                raise StorageError("storage.migration_comparison_failed")
            report = {"schema": "agentos.migration-import.v1", "snapshot_sha256": digest,
                      **inventory, "domains": reports, "verification": verified,
                      "service_ready": False, "work_launched": False,
                      "old_writers_fenced": False, "external_outcomes_reconciled": False}
    return report
