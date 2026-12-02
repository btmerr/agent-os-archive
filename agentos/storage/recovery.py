"""Explicit recovery checks and fencing. Never restart workers or replay effects."""

from uuid import uuid4
import json

from .database import require_project
from .journal import append, verify as verify_journal
from .graph import verify as verify_graph
from .queue import comparison as compare_queue
from .queue_import import verify_artifacts as verify_queue_artifacts
from .artifact_recorder import verify_artifacts as verify_capture_artifacts
from .artifact_import import verify as verify_legacy_artifacts
from .catalog import comparison as compare_catalog
from .job_history import comparison as compare_jobs, record as record_job, verify_artifacts
from .conversations import comparison as compare_conversations
from .replay_import import verify as verify_replay
from .workflow_history import comparison as compare_workflows, verify_archives as verify_workflow_archives
from .conversation_import import verify_artifacts as verify_conversation_artifacts
from .deferrals import verify as verify_deferrals
from .github_ledgers import verify as verify_github
from .process_observations import verify as verify_processes
from .admission_holds import verify as verify_admission
from .process_registry_history import comparison as compare_process_registry
from .process_registry import fence as fence_process_registry
from .launch_reservations import comparison as compare_launches, fence as fence_launches
from .admission_assessments import comparison as compare_assessments
from .capacity_history import comparison as compare_capacity, fence as fence_capacity
from .policy_staging import verify as verify_policy_staging
from .queue_groom import verify as verify_queue_groom
from .bookkeeping import verify as verify_bookkeeping
from .delivery_polling import verify as verify_delivery_polling
from .delivery_attempts import verify as verify_delivery_attempts
from .credential_history import verify as verify_credentials
from .security_history import verify as verify_security
from .bearer_history import verify as verify_bearers
from .connector_history import comparison as compare_connectors
from .action_history import comparison as compare_actions
from .push_history import comparison as compare_push
from .effect_history import comparison as compare_effects
from .remote_health import verify as verify_remote_health
from .github_cache import verify as verify_github_cache
from .cutover_authority import verify as verify_cutover_authority


def verify(conn, workspace, blobs):
    """Check history and every referenced job body in one administration snapshot."""
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        from .governance_schema import require_recovery_coverage
        governance = require_recovery_coverage(conn)
        journal = verify_journal(conn, workspace)
        graph = verify_graph(conn, workspace)
        queue = compare_queue(conn, workspace)
        catalog = compare_catalog(conn, workspace)
        jobs = compare_jobs(conn, workspace)
        conversations = compare_conversations(conn, workspace)
        workflows = compare_workflows(conn, workspace)
        effects = compare_effects(conn, workspace)
        remote_health = verify_remote_health(conn, workspace, blobs)
        github_cache = verify_github_cache(conn, workspace, blobs)
        cutover_authority = verify_cutover_authority(conn, workspace)
        deferrals = verify_deferrals(conn, workspace, blobs)
        github = verify_github(conn, workspace, blobs)
        processes = verify_processes(conn, workspace, blobs)
        admission = verify_admission(conn, workspace, blobs)
        process_registry = compare_process_registry(conn, workspace)
        launches = compare_launches(conn, workspace)
        assessments = compare_assessments(conn, workspace)
        capacity = compare_capacity(conn, workspace)
        policy_staging = verify_policy_staging(conn, workspace, blobs)
        queue_groom = verify_queue_groom(conn, workspace)
        bookkeeping = verify_bookkeeping(conn, workspace, blobs)
        delivery_polling = verify_delivery_polling(conn, workspace)
        delivery_attempts = verify_delivery_attempts(conn, workspace)
        credentials = verify_credentials(conn, workspace, blobs)
        security = verify_security(conn, workspace, blobs)
        bearers = verify_bearers(conn, workspace)
        connectors = compare_connectors(conn, workspace)
        actions = compare_actions(conn, workspace)
        push = compare_push(conn, workspace)
        replay = verify_replay(conn, workspace)
        artifact_coverage = verify_artifacts(conn, workspace, blobs)
        artifacts = artifact_coverage["verified"] + verify_queue_artifacts(conn, workspace, blobs)
        artifacts += verify_workflow_archives(conn, workspace, blobs)
        artifacts += verify_conversation_artifacts(conn, workspace, blobs)
        artifacts += deferrals["archives_verified"]
        artifacts += github["artifact_references_verified"]
        artifacts += processes["archives_verified"]
        artifacts += admission["archives_verified"]
        artifacts += verify_capture_artifacts(conn, workspace, blobs)
        artifacts += verify_legacy_artifacts(conn, workspace, blobs)["references_verified"]
        artifacts += policy_staging["references_verified"]
        artifacts += bookkeeping["references_verified"]
        artifacts += credentials["references_verified"]
        artifacts += security["references_verified"]
        artifacts += remote_health['references_verified']
        artifacts += github_cache['references_verified']
        with conn.cursor(name="verify_artifact_references") as cursor:
            cursor.execute("SELECT request_ref,result_ref FROM agentos.jobs WHERE workspace_id=%s", (workspace,))
            for request, result in cursor:
                for reference in (request, result):
                    if reference is not None:
                        blobs.read(reference)
                        artifacts += 1
        with conn.cursor(name="verify_import_manifests") as cursor:
            cursor.execute("SELECT body FROM agentos.journal WHERE workspace_id=%s AND kind='graph.imported'", (workspace,))
            for (raw,) in cursor:
                blobs.read(json.loads(bytes(raw))["payload"]["manifest_ref"])
                artifacts += 1
        with conn.cursor(name="verify_job_evidence") as cursor:
            cursor.execute("SELECT error_ref,result_ref,stream_ref FROM agentos.job_attempts WHERE workspace_id=%s", (workspace,))
            for references in cursor:
                for reference in references:
                    if reference is not None:
                        blobs.read(reference)
                        artifacts += 1
        return {"healthy": all((journal["healthy"], graph["healthy"], queue["equal"], queue_groom["equal"], delivery_polling["equal"], delivery_attempts["equal"], catalog["equal"], jobs["equal"], conversations["equal"], replay["healthy"], workflows["equal"], effects["equal"], deferrals["equal"], github["equal"], processes["equal"], admission["equal"], process_registry["equal"], launches["equal"], assessments["equal"], capacity["equal"], policy_staging["equal"], connectors["equal"], actions["equal"], push["equal"])),
                "journal": journal, "graph": graph, "queue": queue, "queue_groom": queue_groom, "catalog": catalog, "jobs": jobs,
                "conversations": conversations, "request_replay": replay, "workflows": workflows, "github_deferrals": deferrals, "github_ledgers": github,
                "effects": effects,
                "remote_pool_health": remote_health,
                "github_observation_caches": github_cache,
                "cutover_authority": cutover_authority,
                "process_observations": processes,
                "process_registry": process_registry,
                "launch_reservations": launches,
                "admission_assessments": assessments,
                "capacity_claims": capacity,
                "admission_holds": admission,
                "policy_staging": policy_staging,
                "bookkeeping_history": bookkeeping,
                "delivery_polling": delivery_polling,
                "delivery_attempts": delivery_attempts,
                "credential_history": credentials,
                "security_history": security,
                "bearer_authority": bearers, "connector_devices": connectors, "notification_actions": actions,
                "push_devices": push,
                "artifact_references_verified": artifacts,
                "known_unavailable_legacy_streams": artifact_coverage["known_unavailable_streams"],
                "all_recorded_legacy_streams_available": artifact_coverage["known_unavailable_streams"] == 0,
                **({'identity_governance': governance} if governance is not None else {})}


def fence_project(database, scope, project, *, reason):
    """Invalidate restored claims after old workers stop, before admissions resume.

    This fences database acknowledgments, not already-issued external actions.
    Every uncertain operation still needs independent reconciliation.
    """
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("storage.recovery_reason_required")
    with database.transaction(scope) as conn:
        require_project(conn, scope, project, write=True)
        processes = fence_process_registry(conn, scope, project, reason=reason)
        launches = fence_launches(conn, scope, project, reason=reason)
        capacity = fence_capacity(conn, scope, project)
        # An effect pending in the backup may have executed on the original
        # database after the snapshot. Neither pending nor claimed is safe to replay.
        effects = conn.execute("WITH prior AS MATERIALIZED (SELECT id,state FROM effects "
                               "WHERE workspace_id=%s AND project_id=%s AND state IN ('pending','claimed') FOR UPDATE) "
                               "UPDATE effects e SET state='ambiguous',version=e.version+1,claim_token=NULL "
                               "FROM prior WHERE e.workspace_id=%s AND e.id=prior.id RETURNING e.id,e.version,prior.state AS prior_state",
                               (scope.workspace, project, scope.workspace)).fetchall()
        for effect in effects:
            append(conn, scope, project, stream=f"effect:{effect['id']}", version=effect["version"],
                   kind="effect.ambiguous", payload={"effect_id": str(effect["id"]), "reason": reason,
                                                     "prior_state": effect['prior_state']})
        # A job queued in an older backup may have run after that snapshot.
        # Preserve its request, but require reconciliation before resubmission.
        jobs = conn.execute("UPDATE jobs SET version=version+1,claim_token=NULL "
                            "WHERE workspace_id=%s AND project_id=%s AND EXISTS (SELECT 1 FROM job_current c "
                            "WHERE c.workspace_id=jobs.workspace_id AND c.id=jobs.id AND c.status IN ('queued','running')) RETURNING *",
                            (scope.workspace, project)).fetchall()
        for job in jobs:
            conn.execute("UPDATE job_attempts SET status='error',error_code='worker_outcome_unknown',"
                         "finished_at=clock_timestamp() WHERE workspace_id=%s AND job_id=%s AND attempt=%s",
                         (scope.workspace, job["id"], job["current_attempt"]))
            record_job(conn, scope, project, job["id"], "job.expired", {"reason": reason})
        position = append(conn, scope, project, stream=f"recovery:{uuid4()}", version=0,
                          kind="recovery.fenced", payload={"reason": reason, "effects": len(effects), "jobs": len(jobs)})
        return {"effects": len(effects), "jobs": len(jobs), "process_registry": processes, "launch_reservations": launches, "capacity_claims": capacity, "source_position": position,
                "external_outcomes_reconciled": False}
