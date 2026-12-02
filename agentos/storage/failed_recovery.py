"""Bounded automatic failed-Run recovery from exact transition evidence."""

import json
import math

from agentos.errors import ServiceError
from agentos.ids import content_digest
from agentos.mission import MissionError
from agentos.usage import parse_timestamp
from agentos.workflow import WorkflowError, STALE_CODES
from .database import StorageError
from .startup_reconcile import require_epoch


def context(tx, service, row, *, action="retry_run"):
    if action not in {"retry_run", "retry_pipeline"}:
        raise ValueError("storage.failed_recovery_action_invalid")
    started = getattr(service, "worker_started_at", None)
    if type(started) not in (int, float) or not math.isfinite(started):
        raise StorageError("storage.failed_recovery_restart_window_required")
    recorded = tx.conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s AND stream=%s "
        "AND kind='mission.transitioned' AND version=%s",
        (tx.scope.workspace, tx.project, "mission:" + row["mission_id"], row["workflow_version"])).fetchone()
    event = json.loads(bytes(recorded["body"]))["payload"] if recorded else {}
    parsed = parse_timestamp(str(event.get("at") or ""))
    if (event.get("state") != row["state"] or event.get("run_id") != row["run_id"]
            or row["state"] not in {"FAILED", "RECOVERY_REQUIRED"} or parsed is None
            or not service._restart_correlates(mission_id=row["mission_id"], failure_at=parsed.timestamp())):
        raise StorageError("storage.failed_recovery_not_correlated")
    failure_at = parsed.timestamp()
    return {"worker_start_time": started, "worker_started_at": started,
        "failure_time": failure_at, "failure_at": failure_at,
        "correlation_result": "restart_correlated", "correlated": True,
        "attribution": "agentos", "actor": "agentos",
        "recovery_key": content_digest({"mission": row["mission_id"], "run": row["run_id"],
                                        "action": action, "failure_at": failure_at})}


def recover(service):
    if not service.startup_canaries_ready:
        raise ServiceError("startup_canaries_not_ready")
    with service.graph.transaction() as tx:
        require_epoch(tx.conn, service)
    if service._restart_window() is None:
        return []
    from .sweep_pages import mission_page
    page, rows = mission_page(service, 'failed-recovery', ('FAILED', 'RECOVERY_REQUIRED'))
    from .run_retry import retry
    findings = []
    for row in rows:
        try:
            with service.graph.transaction() as tx:
                require_epoch(tx.conn, service)
                context(tx, service, row)
            findings.append(retry(service, row["mission_id"], restart_row=row))
        except (StorageError, ServiceError, MissionError) as exc:
            code = getattr(exc, "code", str(exc))
            if code == "storage.failed_recovery_not_correlated":
                continue
            findings.append({"mission": row["mission_id"], "run": row["run_id"],
                "action": "reconciliation_required", "reason": code})
        except WorkflowError as exc:
            if exc.code not in STALE_CODES:
                raise
    page.finish()
    return findings
