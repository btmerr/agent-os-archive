"""Disposable ordinary owner merge paths with all provider actions mocked."""

from contextlib import ExitStack
import json
import threading
from unittest.mock import patch

from agentos.errors import ServiceError
from agentos.runner.deliver import PullRequestObservation, PullRequestOutcome
from agentos.storage import delivery_attempts as attempts, delivery_execution, delivery_merge
from agentos.storage.database import StorageError
from agentos.storage.delivery_recovery_cards import offer
from tools.postgres_core_proof import rejected


def merge_cases(service, draft, root):
    graph = service.graph
    repository = {"root": str(root), "slug": "fixture/repo", "base_commit": "a" * 40}
    identity = {"provider": "github", "provider_repository_id": "123", "repository": "fixture/repo"}
    commands = [["python3", "-m", "unittest", "fixture"]]
    def phase(label):
        with graph.transaction() as tx:
            return attempts.latest(tx, label)["payload"]["phase"]
    def verified(label):
        # The workspace-wide admin verify() runs at head_upgrade; here the
        # same verify() reads only this mission's recorded history.
        with graph.transaction() as tx:
            rows = tx.conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s AND stream=%s "
                "ORDER BY version", (tx.scope.workspace, tx.project, f"delivery-attempt:{label}")).fetchall()
        facts = [json.loads(bytes(row["body"])) for row in rows]
        with patch.object(attempts, "envelopes", return_value=iter(facts)), \
                patch.object(attempts.heads, "compare", return_value={}):
            return attempts.verify(None, graph.scope.workspace)
    def fixture(label, mode):
        run, pr, record, _ = draft(label, repository=repository, extra_payload={"verification_commands": commands})
        if mode != 'auto-fast':
            review = graph.put_node("Review", {"approve": True, "head_commit": record.head_commit}, {"creator": "fixture"})
            graph.put_edge(run.id, review.id, "reviewed_by")
        from agentos.mission import mission_digest
        digest = mission_digest(dict(graph.require(label).payload))
        approval = graph.put_node("Decision", {"options": ["approve"], 'mission_digest': digest}, {"creator": "fixture"})
        graph.put_edge(approval.id, label, "decides")
        approved = graph.put_node("Answer", {"choice": "approve", "workflow_mode": "fast" if mode in {"fast-red", 'auto-fast'} else "guarded",
                                  'digest': digest, 'base_commit': repository['base_commit']},
                                  {"creator": "fixture"})
        graph.put_edge(approved.id, approval.id, "answers")
        if mode == 'auto-fast':
            from tools.postgres_fast_delivery_checks import publish
            publish(graph, graph.require(label), run, record, {**repository, 'root': str(root.resolve())}, approved)
        card, _ = offer(graph, label, run.id, record, mode="merge", live={"state": "OPEN"})
        return run, pr, record, card

    class Remote:
        def __init__(self, label, mode):
            self.label, self.mode, self.calls, self.gates, self.input_reads = label, mode, [], 0, 0
        def observe_repository_identity(self, record):
            self.calls.append("identity")
            return {**identity, "provider_repository_id": "999"} if self.mode == "ready-repository-moved" and "ready" in self.calls else identity
        def observe_pull_request_completion(self, record):
            self.calls.append("pr")
            closed = self.mode in {"closed-between", "reopened-between"} and self.gates == 1
            if closed and self.calls.count("pr") > 2:
                assert not any(thread.name == f"delivery-lease-{self.label}:run" for thread in threading.enumerate())
                if self.mode == "reopened-between":
                    closed = False
            return PullRequestObservation(repository=record.repository, number=record.number,
                reviewed_head=record.head_commit, head_commit=record.head_commit,
                outcome=PullRequestOutcome.CLOSED_UNMERGED if closed else PullRequestOutcome.OPEN,
                state="CLOSED" if closed else "OPEN", base_branch="main",
                closed_at="2026-09-09T00:00:00Z" if closed else None, merged_at=None, merge_commit=None,
                mergeable="MERGEABLE", merge_state_status="CLEAN")
        def resolve_merge_inputs(self, record):
            self.calls.append("inputs")
            self.input_reads += 1
            return {"base": ("c" if self.mode == "base-moved" and self.input_reads > 1 else "a") * 40,
                    "candidate": record.head_commit}
        def prospective_merge_gate(self, record, **options):
            self.calls.append("gate")
            self.gates += 1
            assert options["verification_commands"] == (None if self.mode in {"fast-red", 'auto-fast'} else commands)
            retry = self.mode in {"red", "fast-red", "closed-between", "reopened-between"} or self.mode == "retry-green" and self.gates == 1
            return {"disposition": "verification_failed" if retry else "green",
                "base": options["base"], "candidate": record.head_commit, "prospective": "c" * 40,
                "verification_command": commands[0], "verification_exit_code": 1 if retry else 0,
                "command": "prospective merge conflict and stale-input check", "output": "fixture"}
        def _gh(self, args):
            assert args == ["pr", "ready", str(record.number), "--repo", record.repository]
            self.calls.append("ready")
            assert phase(self.label) == "issued"
            if self.mode in {"ready-lost", "ready-abort-lost"}:
                raise TimeoutError("fixture ready response lost")
        def merge_exact_head_once(self, record, *, expected_base):
            self.calls.append("merge")
            assert phase(self.label) == "issued" and expected_base == "a" * 40
            if self.mode == "merge-lost":
                raise TimeoutError("fixture merge response lost")
            if self.mode == "merge-quota":
                raise ServiceError("github.graphql_quota_exhausted", {"reset_epoch": 1, "quota": {"remaining": 0}})
            return {"merged": self.mode != "refused", "sha": "not-a-commit" if self.mode == "bad-sha" else "d" * 40}

    with ExitStack() as stack:
        stack.enter_context(patch.object(service, "_canonical_repository_identity", return_value="fixture:" + str(root)))
        stack.enter_context(patch.object(service.merge_grants, "automatic", return_value=None))
        # Host load is a fixture input, not the concurrent release worker's
        # ambient load. Keep the real wait algorithm and its recorded evidence.
        stack.enter_context(patch.object(delivery_merge, "_host_load", return_value=(0.0, 10.0)))
        wait = delivery_merge.wait_for_host_load
        sleeps = []
        stack.enter_context(patch.object(delivery_merge, "wait_for_host_load",
                                        side_effect=lambda: wait(sleep=sleeps.append)))
        factory = stack.enter_context(patch.object(service, "remote_factory"))
        for mode in ("green", "retry-green", 'auto-fast', 'auto-revoked', "red", "fast-red", "closed-between", "reopened-between", "base-moved", "ready-lost",
                     "merge-lost", "merge-quota", "refused", "bad-sha", "receipt-lost", "issue-lost",
                     "ready-claim-lost", "ready-repository-moved", "ready-abort-lost"):
            label = "ordinary-" + mode
            run, pr, record, card = fixture(label, mode)
            remote = Remote(label, mode)
            factory.return_value = remote
            with ExitStack() as failure:
                if mode == "retry-green":
                    # The red first attempt happened on a saturated host: the
                    # retry waits one poll for the load to drop and records it.
                    failure.enter_context(patch.object(delivery_merge, "_host_load",
                                                       side_effect=[(30.0, 10.0), (3.0, 10.0)]))
                if mode == "ready-claim-lost":
                    held = delivery_merge.held
                    def lost_claim(*args, **kwargs):
                        if "ready" in remote.calls:
                            raise StorageError("storage.delivery_claim_lost")
                        return held(*args, **kwargs)
                    failure.enter_context(patch.object(delivery_merge, "held", new=lost_claim))
                if mode == "ready-abort-lost":
                    # The holder cannot settle a claim it no longer holds.
                    failure.enter_context(patch.object(attempts, "abort_merge_not_called",
                        side_effect=StorageError("storage.delivery_claim_lost")))
                if mode == "receipt-lost":
                    failure.enter_context(patch.object(delivery_execution, "record_completion",
                        side_effect=RuntimeError("fixture completion write lost")))
                if mode == "issue-lost":
                    issue = attempts.issue
                    def lost(*args, **kwargs):
                        issue(*args, **kwargs)
                        raise RuntimeError("fixture issuance response lost")
                    failure.enter_context(patch.object(attempts, "issue", new=lost))
                if mode in {'green', 'retry-green'}:
                    assert service.merge_delivered(label, delegated_by='fixture-owner')['merged']
                elif mode in {'auto-fast', 'auto-revoked'}:
                    grant = {'granted_by': 'fixture-owner', 'scope': 'fixture'}
                    def current(unused):
                        return None if mode == 'auto-revoked' and 'ready' in remote.calls else grant
                    with patch.object(service.merge_grants, 'automatic', side_effect=current):
                        result = service.merge_delivered(label, delegated_by='unused', automatic=True)
                    assert result['merged'] is (mode == 'auto-fast'), result
                    if mode == 'auto-revoked':
                        assert 'ready' in remote.calls and 'merge' not in remote.calls
                else:
                    service.answer_decision(decision_id=card.id, choice="resume", approver="fixture-owner")
            assert len(graph.neighbors(card.id, edge_type="answers", direction="in")) == 1
            assert remote.calls.count("merge") <= 1 and remote.calls.count("ready") <= 1
            if mode in {"green", "retry-green", 'auto-fast'}:
                assert phase(label) == "merged" and service.reducer.current(label)[0] == "MERGED"
                assert remote.gates == (2 if mode == "retry-green" else 1)
                if mode == "retry-green":
                    assert sleeps == [delivery_merge.REVERIFY_LOAD_POLL_SECONDS], sleeps
                    gates = [node for _, node in graph.neighbors(pr.id, edge_type="receipt_of", direction="in")
                             if node.payload.get("effect") == "prospective_merge_gate"]
                    waits = {node.payload.get("attempt"): node.payload.get("reverify_wait") for node in gates}
                    assert waits.get(1) is None and waits[2] == {"observed": True, "ceiling": 15.0, "load_1m": 3.0,
                        "waited_seconds": 15, "bound_seconds": delivery_merge.REVERIFY_LOAD_WAIT_SECONDS}, waits
                proof = service._receipt_for(run.id, "merge")
                assert proof.payload["sha"] == "d" * 40
                assert proof.payload["delegated_by"] == ('fixture-owner (fixture)' if mode == 'auto-fast' else 'fixture-owner')
                assert proof.payload["head_commit"] == record.head_commit
            elif mode in {"red", "fast-red", "base-moved", "reopened-between"}:
                assert phase(label) == "aborted" and "ready" not in remote.calls
                assert service.reducer.current(label)[0] == ("RECOMPOSE_BLOCKED" if mode == "red" else "DRAFT_READY")
                assert remote.gates == (2 if mode == "red" else 1)
            elif mode == "closed-between":
                assert phase(label) == "closed" and service.reducer.current(label)[0] == "CANCELLED"
                assert remote.gates == 1 and "ready" not in remote.calls
            elif mode in {"ready-lost", "ready-claim-lost", "ready-repository-moved", "auto-revoked"}:
                # A failure before the merge call settles the attempt: the
                # Build gets the ordinary blocker and the project slot frees.
                with graph.transaction() as tx:
                    body = attempts.latest(tx, label)["payload"]
                assert body["phase"] == "aborted" and body["abandoned"] == attempts.MERGE_NOT_CALLED, body
                assert body["observation_id"] is None and body["receipt_id"] is None
                assert verified(label)["unsettled"] == 0
                assert "ready" in remote.calls and "merge" not in remote.calls
                assert service.reducer.current(label)[0] == "DRAFT_READY"
                assert "not confirmed" not in str(service._mission_row(label)["blocked_reason"] or "")
                before = list(remote.calls)
                rejected(ServiceError, lambda: service.answer_decision(
                    decision_id=card.id, choice="resume", approver="fixture-owner"))
                assert remote.calls == before
                following = label + "-next"
                _, _, _, next_card = fixture(following, "green")
                claim = attempts.reserve(graph, next_card, following, approver="fixture-owner",
                                         expected_epoch=service.registry.epoch)
                attempts.abort_unissued(graph, claim)
            else:
                assert phase(label) == "issued" and service.reducer.current(label)[0] == "DRAFT_READY"
                assert "not confirmed" in service._mission_row(label)["blocked_reason"]
                if mode == "issue-lost":
                    assert "ready" not in remote.calls
                if mode == "ready-abort-lost":
                    assert "ready" in remote.calls and "merge" not in remote.calls
                before = list(remote.calls)
                rejected(ServiceError, lambda: service.answer_decision(
                    decision_id=card.id, choice="resume", approver="fixture-owner"))
                assert remote.calls == before
                proof = service._record_observed_merge(run, pr, record, "d" * 40)
                service._finalize_merged(label, receipt=proof)
                assert phase(label) == "merged" and remote.calls == before
