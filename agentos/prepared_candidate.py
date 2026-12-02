"""Durable adoption of exact candidates produced by remote executors."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
import traceback

from .graph import Node
from .ids import ulid
from .runner.process import ProcessHandle, RunPaths
from .runner.verify import VERIFICATION_RECEIPT_SCHEMA
from .runner.worktrees import WorktreeAllocation, WorktreeManager
from .workflow import WorkflowCursor


class PreparedCandidateError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class PreparedCandidateMixin:
    """Move a remote execution result into the local pipeline exactly once."""

    def _adopt_remote_candidate(
        self, mission_id: str, remote_run: Node, handoff: dict,
        cursor: WorkflowCursor,
    ) -> Node:
        repository = dict(self.graph.require(mission_id).payload["repository"])
        base = str(handoff.get("base_commit") or "")
        branch = str(handoff.get("branch") or "")
        head = str(handoff.get("head_commit") or "")
        remote_allocation = WorktreeAllocation.from_dict(
            dict(remote_run.payload["allocation"]))
        if (base != str(repository["base_commit"])
                or base != remote_allocation.base_commit
                or branch != remote_allocation.branch_name
                or not re.fullmatch(r"[0-9a-f]{40,64}", head)):
            raise PreparedCandidateError("remote.candidate_identity_invalid")
        manager = self._worktree_manager(str(repository["root"]))
        candidates = [
            node for _, node in self.graph.neighbors(
                remote_run.id, edge_type="derived_from", direction="in")
            if node.type == "Run"
            and (node.payload.get("prepared_candidate") or {}).get(
                "remote_run_id") == remote_run.id
        ]
        if len(candidates) > 1:
            raise PreparedCandidateError(
                "remote.candidate_adoption_ambiguous")
        if candidates:
            local_run = candidates[0]
            prepared = dict(local_run.payload.get("prepared_candidate") or {})
            if prepared != {
                "remote_run_id": remote_run.id,
                "remote_host": remote_run.payload["execution_host"],
                "remote_repository": remote_allocation.repository_root,
                "base_commit": base,
                "branch": branch,
                "head_commit": head,
            }:
                raise PreparedCandidateError(
                    "remote.candidate_adoption_mismatch")
            allocation = WorktreeAllocation.from_dict(
                dict(local_run.payload["allocation"]))
            manager.verify_allocation(allocation)
        else:
            allocation_id = f"prepared-{remote_allocation.run_id}"
            allocation = manager.ensure_allocation(
                run_id=allocation_id, base_commit=base,
                branch_name=f"agentos/{allocation_id}")
            local_run_id = ulid().lower()
            with self.graph.transaction() as transaction:
                local_run = transaction.put_node("Run", {
                    "engine": remote_run.payload["engine"],
                    "execution_host": "local",
                    "run_kind": "prepared_candidate",
                    "verification_receipt_schema": VERIFICATION_RECEIPT_SCHEMA,
                    "allocation": allocation.to_dict(),
                    "run_dir": (Path(str(remote_run.payload["run_dir"])) /
                                "engine").as_posix(),
                    "started_at": remote_run.payload["started_at"],
                    "prompt": remote_run.payload.get("prompt", ""),
                    "prompt_ref": remote_run.payload.get("prompt_ref"),
                    "prepared_candidate": {
                        "remote_run_id": remote_run.id,
                        "remote_host": remote_run.payload["execution_host"],
                        "remote_repository": remote_allocation.repository_root,
                        "base_commit": base,
                        "branch": branch,
                        "head_commit": head,
                    },
                }, {"creator": "agentos", "mission": mission_id},
                    node_id=local_run_id)
                transaction.put_edge(mission_id, local_run.id, "executed_as")
                transaction.put_edge(
                    local_run.id, remote_run.id, "derived_from")
        try:
            self._observe(
                mission_id, "RUNNING", trigger="reconcile", cursor=cursor,
                run_id=local_run.id,
                detail={"source": "remote_prepared_candidate"},
            )
        except Exception:
            try:
                manager.cleanup(allocation, force=True, evidence=self.graph)
                self._event(local_run.id, "worktree.cleaned", {
                    "path": allocation.worktree_path,
                    "reason": "remote_adoption_transition_failed",
                })
            except Exception:
                pass
            raise
        return local_run

    def _run_outcome(self, run: Node) -> dict | None:
        """The run's supervisor outcome: from its own registry handle, or,
        for an adopted remote candidate (which never had a local
        supervisor), from the outcome synced off its remote Run."""
        handle = self.registry.get(run.id)
        if handle is not None:
            return handle.outcome()
        prepared = run.payload.get("prepared_candidate")
        if not isinstance(prepared, dict):
            return None
        remote = self.graph.get(str(prepared.get("remote_run_id") or ""))
        if remote is None or remote.type != "Run":
            return None
        paths = RunPaths(Path(str(remote.payload.get("run_dir") or "")))
        return ProcessHandle(remote.id, 0, paths).outcome()

    @staticmethod
    def _ref_head(repository_root: str, reference: str) -> str | None:
        """The commit a local ref names, or None when the ref is absent."""
        result = subprocess.run(
            ["/usr/bin/git", "-C", repository_root, "rev-parse", "--verify",
             "--quiet", reference + "^{commit}"],
            capture_output=True, text=True, check=False,
        )
        return result.stdout.strip() if result.returncode == 0 else None

    @staticmethod
    def _origin_branch_head(repository_root: str, branch: str) -> str | None:
        result = subprocess.run(
            ["/usr/bin/git", "-C", repository_root, "ls-remote", "--heads",
             "origin", f"refs/heads/{branch}"],
            capture_output=True, text=True, check=False,
        )
        if result.returncode:
            raise PreparedCandidateError("remote.branch_observation_failed")
        line = result.stdout.strip()
        return line.split()[0] if line else None

    def _resume_prepared_candidate(
        self, mission_id: str, run: Node, allocation: WorktreeAllocation,
        manager: WorktreeManager, cursor: WorkflowCursor,
    ) -> None:
        from . import remote_recovery
        if not remote_recovery.due(self, run):
            return
        prepared = dict(run.payload.get("prepared_candidate") or {})
        try:
            branch = str(prepared["branch"])
            head = str(prepared["head_commit"])
            from .upstream_integration import returned_head, pending_launch, KIND
            pending = self.graph.produced_events(run.id, kind=KIND)
            if pending:
                if pending_launch(self, mission_id):
                    return
                raise PreparedCandidateError("integration.attempt_requires_reconciliation")
            head = returned_head(self, mission_id, run, head)
            base = str(prepared["base_commit"])
            repository = dict(
                self.graph.require(mission_id).payload["repository"])
            if (allocation.base_commit != base
                    or base != str(repository["base_commit"])):
                raise PreparedCandidateError(
                    "remote.candidate_identity_invalid")
            if manager.is_exact_candidate(allocation, head_commit=head):
                remote_recovery.recovered(self, run)
                self._finalize_succeeded_run(
                    mission_id, run, allocation, manager, cursor=cursor)
                return
            observed = self._origin_branch_head(
                allocation.repository_root, branch)
            if observed is None:
                remote_run = self.graph.require(str(prepared["remote_run_id"]))
                reference = f"refs/agentos/incoming/{remote_run.id}"
                # The poll that observed the run's success already brought
                # the candidate here (`remote_poll.collect_candidate`); the
                # worker's copy is only needed when that copy is missing.
                if self._ref_head(allocation.repository_root, reference) != head:
                    host = self._remote_host_for_run(remote_run)
                    from .runner.remote import fetch_candidate
                    fetch_candidate(self.remote_transport, host, str(prepared["remote_repository"]),
                          branch, base, head, allocation.repository_root, reference)
            elif observed != head:
                raise PreparedCandidateError("remote.candidate_head_altered")
            if observed is not None:
                subprocess.run(
                    ["/usr/bin/git", "-C", allocation.repository_root, "fetch",
                     "origin", f"refs/heads/{branch}:refs/remotes/origin/{branch}"],
                    check=True, capture_output=True, text=True,
                )
            fetched = subprocess.run(
                ["/usr/bin/git", "-C", allocation.repository_root,
                 "rev-parse", f"refs/remotes/origin/{branch}" if observed is not None
                 else f"refs/agentos/incoming/{remote_run.id}"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            if fetched != head:
                raise PreparedCandidateError("remote.candidate_head_altered")
            manager.materialize_exact_candidate(allocation, head_commit=head)
            remote_recovery.recovered(self, run)
        except Exception as exc:
            if remote_recovery.defer(self, run, exc, stage="candidate_return"):
                return
            self._observe(
                mission_id, "RECOVERY_REQUIRED", trigger="supervisor_lost",
                cursor=cursor,
                blocked=("remote candidate return failed: "
                         f"{getattr(exc, 'code', type(exc).__name__)}")[:400],
            )
            return
        self._finalize_succeeded_run(
            mission_id, run, allocation, manager, cursor=cursor)

    def _reclaim_remote_run(
        self, run: Node, *, reason: str = "cancellation_finalized",
    ) -> None:
        """Best-effort remote worktree/run-dir reclamation after settlement."""
        reclaim = getattr(self.remote_transport, "reclaim", None)
        if reclaim is None:
            return
        host_name = str(run.payload.get("execution_host") or "")
        allocation_payload = run.payload.get("allocation")
        remote_run_dir = str(run.payload.get("remote_run_dir") or "")
        if (not host_name or not isinstance(allocation_payload, dict)
                or not remote_run_dir):
            return
        worktree = str(allocation_payload.get("worktree_path") or "")
        if not worktree:
            return
        host = self._remote_host_for_run(run)
        reclaim(host, worktree, remote_run_dir)
        self._event(run.id, "worktree.cleaned", {
            "path": worktree, "run_dir": remote_run_dir,
            "reason": reason, "host": host.name})

    def _reclaim_prepared_remote_ancestor(
        self, run: Node, *, reason: str = "cancellation_finalized",
    ) -> None:
        prepared = run.payload.get("prepared_candidate")
        if not isinstance(prepared, dict):
            return
        remote_run_id = prepared.get("remote_run_id")
        if not isinstance(remote_run_id, str):
            return
        remote_run = self.graph.get(remote_run_id)
        if remote_run is None or remote_run.type != "Run":
            return
        self._reclaim_remote_run(remote_run, reason=reason)

    def _reclaim_prepared_remote_ancestor_safely(
        self, run: Node | None, *, reason: str = "cancellation_finalized",
    ) -> None:
        if run is None:
            return
        try:
            self._reclaim_prepared_remote_ancestor(run, reason=reason)
        except Exception:
            traceback.print_exc()

    def _cleanup_cancelled_worktree(self, mission_id: str) -> None:
        """Best-effort reclamation after a cancellation has committed."""
        run = None
        try:
            row = self._mission_row(mission_id)
            if row["state"] != "CANCELLED" or not row["run_id"]:
                return
            run = self.graph.require(row["run_id"])
            if run.payload.get("execution_host", "local") != "local":
                self._reclaim_remote_run(run)
                return
            allocation_payload = run.payload.get("allocation")
            if isinstance(allocation_payload, dict):
                allocation = WorktreeAllocation.from_dict(
                    dict(allocation_payload))
                worktree = Path(allocation.worktree_path)
                if worktree.is_dir():
                    manager = self._worktree_manager(
                        allocation.repository_root)
                    if worktree.resolve().parent == getattr(
                            manager, "allocation_root", None):
                        manager.cleanup(
                            allocation, force=True, evidence=self.graph)
                        self._event(row["run_id"], "worktree.cleaned", {
                            "path": str(worktree),
                            "reason": "cancellation_finalized"})
        except Exception:
            traceback.print_exc()
        if run is not None and run.payload.get(
                "execution_host", "local") == "local":
            self._reclaim_prepared_remote_ancestor_safely(run)
