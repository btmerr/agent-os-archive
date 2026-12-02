"""One approval-bound local integration before fresh verification and review.

The original candidate stays recorded. A conflict permits one supervised local
continuation only when the approved delivery.integrate_upstream flag is true.
Uncertain launches consume the attempt; they are never replayed automatically.
"""

import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

from .ids import ulid
from .mission_contract import mission_contract
from .prepared_candidate import PreparedCandidateError
from .runner.worktrees import WorktreeManager

KIND = "upstream.integration_claimed"


def git(path, *args, check=True):
    fetching = bool(args and args[0] == "fetch")
    protocols = tuple(item for name in ("https", "ssh", "file", "git")
                      for item in ("-c", f"protocol.{name}.allow=always")) if fetching else ()
    result = WorktreeManager._run_git(Path(path), *protocols,
        "-c", "user.name=Agent OS", "-c", "user.email=agentos@local",
        "-c", "commit.gpgsign=false", *args, github_credentials=fetching)
    if check:
        result.check_returncode()
    return result


def claims(service, mission_id):
    return [event for _, run in service.graph.neighbors(mission_id, edge_type="executed_as", direction="out")
            if run.type == "Run" for event in service.graph.produced_events(run.id, kind=KIND)]


def allowed(paths, writable):
    from .overseer import path_allowed
    return all(path_allowed(path, list(writable)) for path in paths)


def pending_launch(service, mission_id):
    recorded = claims(service, mission_id)
    stamp = recorded[-1].payload.get("claimed_at") if recorded else None
    return type(stamp) in (int, float) and 0 <= time.time() - stamp < 300


def start_local(service, mission_id, source, allocation, payload, target, cursor):
    """Hold native capacity serialization from the final check through registration."""
    from .storage.capacity import occupants
    from .storage.database import require_project
    from .storage.service_launch import bound_service, close_bound_service

    if mission_contract(payload).delivery.values.get("integrate_upstream") is not True:
        raise PreparedCandidateError("integration.approval_required")
    if not service.local_platform.supports(payload.get("platform_requirement")):
        raise PreparedCandidateError("integration.local_platform_ineligible")
    controller = service._admission_controller()
    engine = str(payload.get("engine") or "codex")
    # Commit the single-attempt identity before any process can be spawned.
    # A crash after this point leaves an explicit uncertain attempt, not a
    # permission to start another provider.
    with service.graph.transaction() as tx:
        require_project(tx.conn, tx.scope, tx.project, write=True)
        current = service._mission_row(mission_id)
        if current["state"] != "RUNNING" or current["run_id"] != source.id or current["workflow_version"] != cursor.version:
            raise PreparedCandidateError("integration.workflow_changed")
        if claims(service, mission_id):
            raise PreparedCandidateError("integration.attempt_already_claimed")
        approval = service._delivery_approval(mission_id, payload)
        if approval is None:
            raise PreparedCandidateError("integration.approval_required")
        active = occupants(tx.conn, tx.scope, replacing_mission=mission_id)
        count = sum(row["engine_id"] == engine and row["host_id"] == service.registry.host for row in active)
        if count >= controller._engine_slot_cap(engine, record_degradation=False):
            return False
        run_id = ulid().lower()
        service._event(source.id, KIND, {"new_base": target, "run_id": run_id,
            "approval": approval.id, "claimed_at": time.time()})
    handles = []
    def spawn(**kwargs):
        handle = service.executor.launch(**kwargs)
        handles.append(handle)
        return handle
    persistence = service._native_reconcile.__self__
    bound = bound_service(service, persistence, service.graph,
                          executor=SimpleNamespace(launch=spawn))
    try:
        with service.graph.transaction() as tx:
            require_project(tx.conn, tx.scope, tx.project, write=True)
            current = service._mission_row(mission_id)
            if current["state"] != "RUNNING" or current["run_id"] != source.id or current["workflow_version"] != cursor.version:
                raise PreparedCandidateError("integration.workflow_changed")
            if service._delivery_approval(mission_id, payload) is None:
                raise PreparedCandidateError("integration.approval_required")
            active = occupants(tx.conn, tx.scope, replacing_mission=mission_id)
            count = sum(row["engine_id"] == engine and row["host_id"] == service.registry.host for row in active)
            if count >= controller._engine_slot_cap(engine, record_degradation=False):
                raise PreparedCandidateError("integration.capacity_changed")
            if service._engine_health_reason(engine):
                raise PreparedCandidateError("integration.engine_unavailable")
            merge = git(allocation.worktree_path, "merge", "--no-commit", "--no-ff", target, check=False)
            if merge.returncode not in (0, 1):
                raise PreparedCandidateError("integration.merge_failed")
            prompt = service._executor_prompt(payload, allocation.branch_name) + (
                "\nUPSTREAM INTEGRATION: The owner authorized this one local continuation. "
                f"Upstream is pinned to {target}. Resolve any merge conflicts while preserving "
                "upstream behavior and the requested repair. Stay within the approved writable paths. "
                "Do not change the approved goal or weaken tests. Do not commit, push, abort the merge, "
                "or fetch a different base; the harness commits and then runs fresh verification and review.\n")
            run = bound._launch_engine(mission_id=mission_id, payload=payload,
                allocation=allocation, prompt=prompt, cursor=cursor, trigger="reconcile",
                run_id=run_id, run_extra={"integration_of": source.id, "integration_base": target},
                codex_force_fresh_reason="upstream_integration")
            tx.put_edge(run.id, source.id, "derived_from")
        return True
    except Exception:
        for handle in handles:
            service.executor.cancel(handle)
        raise
    finally:
        close_bound_service(bound)


def advance(service, mission_id, run, allocation, manager, cursor):
    """True means this phase is waiting, launched a continuation, or stopped."""
    mission = service.graph.require(mission_id)
    contract = mission_contract(dict(mission.payload))
    if contract.delivery.values.get("integrate_upstream") is not True:
        return False
    try:
        current = service._mission_row(mission_id)
        if current["state"] != "RUNNING" or current["run_id"] != run.id:
            return True
        if service._delivery_approval(mission_id, dict(mission.payload)) is None:
            raise PreparedCandidateError("integration.approval_required")
        if not run.payload.get("integration_of") and claims(service, mission_id):
            if pending_launch(service, mission_id):
                return True
            raise PreparedCandidateError("integration.attempt_already_claimed")
        path = allocation.worktree_path
        branch = contract.repository.base_branch
        if git(path, "merge-base", "--is-ancestor", allocation.base_commit, "HEAD", check=False).returncode:
            raise PreparedCandidateError("integration.candidate_history_changed")
        git(path, "fetch", "--no-tags", "origin", branch)
        target = git(path, "rev-parse", f"refs/remotes/origin/{branch}").stdout.strip()
        if git(path, "merge-base", "--is-ancestor", allocation.base_commit, target, check=False).returncode:
            raise PreparedCandidateError("integration.upstream_history_rewritten")
        if run.payload.get("integration_of"):
            if target != run.payload["integration_base"]:
                raise PreparedCandidateError("integration.base_changed_again")
            unresolved = git(path, "diff", "--name-only", "--diff-filter=U").stdout.splitlines()
            # The model edits files; the harness alone stages and commits them.
            if unresolved:
                for name in unresolved:
                    conflict = Path(path) / name
                    if not conflict.resolve().is_relative_to(Path(path).resolve()):
                        raise PreparedCandidateError("integration.conflict_path_invalid")
                    text = conflict.read_text()
                    if any(line.startswith(("<<<<<<< ", "=======", ">>>>>>> ")) for line in text.splitlines()):
                        raise PreparedCandidateError("integration.conflicts_unresolved")
            changed = git(path, "diff", "--name-only", target).stdout.splitlines()
            if not allowed(changed, contract.writable_paths):
                raise PreparedCandidateError("integration.scope_changed")
            stats = manager.observe_candidate_stats(allocation)
            if not allowed(stats["files"], contract.writable_paths):
                raise PreparedCandidateError("integration.scope_changed")
            if manager.is_dirty(allocation) or git(path, "rev-parse", "--verify", "MERGE_HEAD", check=False).returncode == 0:
                manager.commit_all(allocation, message=contract.delivery.title or "Integrate current upstream")
            if git(path, "merge-base", "--is-ancestor", target, "HEAD", check=False).returncode:
                raise PreparedCandidateError("integration.upstream_not_preserved")
            return False
        previous = service.graph.produced_events(run.id, kind="upstream.integrated")
        if previous and previous[-1].payload["new_base"] != target:
            raise PreparedCandidateError("integration.base_changed_again")
        if git(path, "merge-base", "--is-ancestor", target, "HEAD", check=False).returncode == 0:
            return False
        changed = git(path, "diff", "--name-only", allocation.base_commit, target).stdout.splitlines()
        if not allowed(changed, contract.writable_paths):
            raise PreparedCandidateError("integration.upstream_scope_changed")
        stats = manager.observe_candidate_stats(allocation)
        if not allowed(stats["files"], contract.writable_paths):
            raise PreparedCandidateError("integration.scope_changed")
        if manager.is_dirty(allocation):
            manager.commit_all(allocation, message=contract.delivery.title or "Retain completed candidate")
        if claims(service, mission_id):
            raise PreparedCandidateError("integration.attempt_already_claimed")
        # The existing merge machinery determines clean equivalence; all
        # content-changing conflict resolution gets its own supervised Run.
        result = git(path, "merge-tree", "--write-tree", "HEAD", target, check=False)
        if result.returncode not in (0, 1):
            raise PreparedCandidateError("integration.merge_inspection_failed")
        if result.returncode == 0:
            head = manager.observe_head(allocation)
            merged = git(path, "-c", "user.name=Agent OS", "-c", "user.email=agentos@local",
                "commit-tree", result.stdout.splitlines()[0], "-p", head, "-p", target,
                "-m", "Integrate current upstream").stdout.strip()
            service._event(run.id, "upstream.integrated", {"old_head": head, "new_head": merged, "new_base": target})
            git(path, "merge", "--ff-only", merged)
            return False
        start_local(service, mission_id, run, allocation, dict(mission.payload), target, cursor)
        return True
    except Exception as exc:
        if getattr(exc, "code", None) == "integration.attempt_already_claimed" and pending_launch(service, mission_id):
            return True
        service._observe(mission_id, "RECOVERY_REQUIRED", trigger="supervisor_lost", cursor=cursor,
                         blocked=f"upstream integration stopped: {getattr(exc, 'code', type(exc).__name__)}")
        return True


def returned_head(service, mission_id, run, original):
    """Only a recorded, approval-bound clean integration can replace import identity."""
    records = service.graph.produced_events(run.id, kind="upstream.integrated")
    if not records:
        return original
    payload = dict(service.graph.require(mission_id).payload)
    if (mission_contract(payload).delivery.values.get("integrate_upstream") is not True
            or service._delivery_approval(mission_id, payload) is None):
        raise PreparedCandidateError("integration.approval_required")
    record = records[-1].payload
    if record["old_head"] != original:
        raise PreparedCandidateError("integration.candidate_identity_changed")
    path = run.payload["allocation"]["worktree_path"]
    current = git(path, "rev-parse", "HEAD").stdout.strip()
    if current == original:
        if git(path, "status", "--porcelain").stdout.strip():
            raise PreparedCandidateError("integration.candidate_dirty")
        git(path, "merge", "--ff-only", record["new_head"])
    return record["new_head"]
