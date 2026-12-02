"""A restart-interrupted automatic merge is re-driven once by the settlement sweep."""

from contextlib import ExitStack
import time
from unittest.mock import patch

from agentos.runner.deliver import PullRequestObservation, PullRequestOutcome
from agentos.storage import delivery_attempts as attempts, delivery_call, delivery_request
from agentos.storage.database import StorageError
from agentos.storage.delivery_recovery_cards import offer
from agentos.storage.delivery_request import REDRIVE
from agentos.storage.recovery import fence_project
from tools.postgres_core_proof import rejected


def redrive_cases(service, draft, root):
    graph = service.graph
    repository = {"root": str(root), "slug": "fixture/repo", "base_commit": "a" * 40,
                  "canonical_verification": {"source": "fixture", "argv": ["python3", "tools/test_gate.py"]}}
    identity = {"provider": "github", "provider_repository_id": "123", "repository": "fixture/repo"}
    grant = {"active": True, "granted_by": "fixture", "scope": "fixture", "repos": ["fixture/repo"]}

    class Remote:
        def __init__(self, red=False):
            self.red, self.calls = red, []
        def observe_pull_request(self, record):
            return {"state": "OPEN", "head_commit": record.head_commit, "mergeable": "MERGEABLE",
                    "merge_state_status": "CLEAN", "merge_commit": None, "merged_at": None}
        def observe_repository_identity(self, record):
            return identity
        def resolve_merge_inputs(self, record):
            return {"base": "a" * 40, "candidate": record.head_commit}
        def observe_pull_request_completion(self, record):
            return PullRequestObservation(repository=record.repository, number=record.number,
                reviewed_head=record.head_commit, outcome=PullRequestOutcome.OPEN, state="OPEN",
                head_commit=record.head_commit, closed_at=None, merged_at=None, mergeable="MERGEABLE",
                merge_state_status="CLEAN", merge_commit=None, base_branch="main")
        def prospective_deploy_gate(self, record, **options):
            self.calls.append("gate")
            return {"disposition": "verification_failed" if self.red else "green",
                    "base": "a" * 40, "candidate": record.head_commit, "prospective": "c" * 40,
                    "command": "python3 tools/test_gate.py", "output": "fixture gate",
                    "failed_modules": ["tools/fixture_proof.py"] if self.red else []}
        def push_gated_main(self, record, prospective, *, expected_base):
            self.calls.append("push")
            assert phase(record.head_branch.removeprefix("fixture/")) == "issued"
            return {"merged": True, "sha": "c" * 40}

    def phase(label):
        with graph.transaction() as tx:
            current = attempts.latest(tx, label)
        return current["payload"]["phase"] if current else None
    def restart():
        # Stopping the old workers moves the fence; the new process holds
        # the new epoch, exactly as the existing reoffer rule requires.
        fence_project(graph.database, graph.scope, graph.project, reason="disposable fixture restart")
        with graph.transaction() as tx:
            service.registry.epoch = attempts.epoch(tx)["epoch"]
    def automatic(label):
        """The card _deliver's automatic merge records before its attempt."""
        run, pr, record, _ = draft(label, repository=repository)
        review = graph.put_node("Review", {"approve": True, "head_commit": record.head_commit}, {"creator": "fixture"})
        graph.put_edge(run.id, review.id, "reviewed_by")
        card, created = offer(graph, label, run.id, record, mode="merge", live={}, automatic=True)
        assert created
        return run, pr, record, card
    def reserve(card, label, seconds):
        return attempts.reserve(graph, card, label, approver="fixture",
                                expected_epoch=service.registry.epoch, lease_seconds=seconds)
    def sweep(label, remote):
        factory.return_value = remote
        return service.observe_draft_ready(label, settlement_only=True)
    def finish(label, run, pr, record):
        receipt = service._record_observed_merge(run, pr, record, "c" * 40)
        service._finalize_merged(label, receipt=receipt)
        assert phase(label) == "merged"
    def redrives(run):
        return len(graph.produced_events(run.id, kind=REDRIVE))
    def merged(label, run, remote, result):
        assert result["reason"] == "delivery_automatic_redrive", result
        assert delivery_request.settle_redrives(timeout=30) is True
        assert phase(label) == "merged" and service._mission_row(label)["state"] == "MERGED"
        assert remote.calls == ["gate", "push"] and redrives(run) == 1

    with ExitStack() as stack:
        stack.enter_context(patch.object(service, "_canonical_repository_identity", return_value="fixture:" + str(root)))
        stack.enter_context(patch.object(service.merge_grants, "automatic", return_value=grant))
        stack.enter_context(patch.object(service, "_delivery_poll_state", return_value=(None, None)))
        factory = stack.enter_context(patch.object(service, "remote_factory"))

        # (b) The automatic card is recorded, then the process stops before
        # it reserves an attempt. The next sweep re-drives it once.
        label = "redrive-no-attempt"
        run, pr, record, card = automatic(label)
        remote = Remote()
        merged(label, run, remote, sweep(label, remote))

        # (a) An attempt is reserved, then its process stops before the gate.
        # No restart fence moves: the expired lease alone proves the holder
        # can never act (owner decision, 2026-09-25).
        label = "redrive-dead-holder"
        run, pr, record, card = automatic(label)
        claim = reserve(card, label, 2)
        remote = Remote()
        result = sweep(label, remote)
        assert result["reason"] == "delivery_recovery_already_recorded" and not result["automatic_action"], result
        assert phase(label) == "reserved" and not remote.calls and redrives(run) == 0
        time.sleep(2.1)
        # The old holder waking after expiry can never renew, issue or abort.
        gate = graph.put_node("Receipt", {"effect": "prospective_merge_gate", "run": run.id,
            "disposition": "green", "base": "a" * 40, "candidate": record.head_commit}, {"creator": "fixture"})
        graph.put_edge(gate.id, pr.id, "receipt_of")
        before = graph.mutation_token()
        rejected(StorageError, lambda: delivery_call.renew(graph, claim, lease_seconds=300))
        rejected(StorageError, lambda: attempts.record_inputs(graph, claim,
            {"base": "a" * 40, "candidate": record.head_commit}, repository=identity))
        rejected(StorageError, lambda: attempts.issue(graph, claim, gate, gate))
        rejected(StorageError, lambda: attempts.abort_unissued(graph, claim))
        assert graph.mutation_token() == before and phase(label) == "reserved"
        merged(label, run, remote, sweep(label, remote))
        with graph.transaction() as tx:
            assert attempts.latest(tx, label)["version"] > claim["version"]
        rejected(StorageError, lambda: delivery_call.renew(graph, claim, lease_seconds=300))
        rejected(StorageError, lambda: attempts.abort_unissued(graph, claim))
        assert remote.calls == ["gate", "push"] and redrives(run) == 1

        # The live holder aborted before issue and stopped before recording a
        # blocker (01M3D2J29D0P8C915SRAJJA200). The door re-opens and is re-driven.
        label = "redrive-abort-before-blocker"
        run, pr, record, card = automatic(label)
        attempts.abort_unissued(graph, reserve(card, label, 300))
        remote = Remote()
        merged(label, run, remote, sweep(label, remote))

        # (c) A live attempt with an unexpired lease is never re-driven,
        # with or without a restart fence.
        label = "redrive-live-attempt"
        run, pr, record, card = automatic(label)
        reserve(card, label, 300)
        remote = Remote()
        for moved in (False, True):
            if moved:
                restart()
            result = sweep(label, remote)
            assert result["reason"] == "delivery_recovery_already_recorded" and not result["automatic_action"], result
            assert phase(label) == "reserved" and not remote.calls and redrives(run) == 0
        # Leave the project idle for later fixtures: an independent merged
        # observation settles the attempt without any provider call.
        finish(label, run, pr, record)

        # (d) An issued attempt is never re-driven, before or after a restart.
        label = "redrive-issued"
        run, pr, record, card = automatic(label)
        issued = reserve(card, label, 2)
        gate = graph.put_node("Receipt", {"effect": "prospective_merge_gate", "run": run.id,
            "disposition": "green", "base": "a" * 40, "candidate": record.head_commit}, {"creator": "fixture"})
        graph.put_edge(gate.id, pr.id, "receipt_of")
        inputs = attempts.record_inputs(graph, issued, {"base": "a" * 40, "candidate": record.head_commit},
                                        repository=identity)
        attempts.issue(graph, issued, gate, inputs)
        time.sleep(2.1)
        remote = Remote()
        for moved in (False, True):
            if moved:
                restart()
            result = sweep(label, remote)
            assert result["reason"] == "delivery_recovery_already_recorded" and not result["automatic_action"], result
            assert phase(label) == "issued" and not remote.calls and redrives(run) == 0
        finish(label, run, pr, record)

        # (e) A red re-drive records the #1117 blocker and stops for good,
        # and a re-drive that is itself interrupted is never repeated.
        for label, interrupted in (("redrive-red", False), ("redrive-red-interrupted", True)):
            run, pr, record, card = automatic(label)
            remote = Remote(red=True)
            with ExitStack() as failure:
                if interrupted:
                    failure.enter_context(patch.object(service, "_record_merge_blockage",
                                                       side_effect=RuntimeError("fixture stopped before blocker")))
                # The background re-drive prints the interruption; it never reaches the sweep.
                result = sweep(label, remote)
                assert result["reason"] == "delivery_automatic_redrive", result
                assert delivery_request.settle_redrives(timeout=30) is True
            assert phase(label) == "aborted" and remote.calls == ["gate"] and redrives(run) == 1
            if not interrupted:
                assert service._mission_row(label)["blocked_reason"] == "Pre-landing gate failed: tools/fixture_proof.py"
            for _ in range(2):
                result = sweep(label, remote)
                assert not result["automatic_action"], result
            assert remote.calls == ["gate"] and redrives(run) == 1
            assert service._mission_row(label)["state"] == "DRAFT_READY"
