"""Disposable CONFLICTING pull-request paths on the native backend.

Observation-time baselines conflict resolution (one bounded attempt, pushed
to the delivery branch) and the redelivery fingerprint's quota window. Both
previously held the legacy SQLite ``graph.lock`` or read ``github_deferrals``
directly; landing-time conflicts belong to storage/delivery_execution.py.
"""

from contextlib import ExitStack
import time
from unittest.mock import Mock, patch

from agentos.errors import ServiceError
from agentos.storage import delivery_polling


def conflict_cases(service, draft, root):
    graph = service.graph
    assert hasattr(graph.lock, "acquire"), "native graph keeps the in-process read-then-write lock"
    repository = {"root": str(root), "slug": "fixture/repo", "base_commit": "a" * 40}
    commands = [["python3", "-m", "unittest", "fixture"]]
    grant = {"granted_by": "fixture-owner", "scope": "fixture", "active": True}
    regenerated = [{"subject": "repo", "measure": "near_clone_lines",
                    "recorded_candidate": 10, "recorded_base": 12, "regenerated": 12}]

    def reviewed(label):
        run, pr, record, _ = draft(label, repository=repository, extra_payload={"verification_commands": commands})
        review = graph.put_node("Review", {"approve": True, "head_commit": record.head_commit}, {"creator": "fixture"})
        graph.put_edge(run.id, review.id, "reviewed_by")
        return run, pr, record

    def receipts(pr, effect):
        return [node for _, node in graph.neighbors(pr.id, edge_type="receipt_of", direction="in")
                if node.payload.get("effect") == effect]

    class Remote:
        def __init__(self, gate):
            self.gate, self.pushed, self.gate_calls = gate, [], 0
            # A brokered delivery-head push places its grant by repository_root
            # and confirms the push by reading the branch head back.
            self.repository_root, self.head = str(root), None
        def observe_pull_request(self, record):
            self.head = self.head or record.head_commit
            return {"state": "OPEN", "head_commit": record.head_commit,
                    "mergeable": "CONFLICTING", "merge_state_status": "DIRTY"}
        def resolve_merge_inputs(self, record):
            return {"base": "b" * 40, "candidate": record.head_commit}
        def prospective_merge_gate(self, record, **options):
            self.gate_calls += 1
            assert options["verification_commands"] == commands
            return {"command": "prospective merge conflict and stale-input check", "base": options["base"],
                    "candidate": record.head_commit, **self.gate}
        def push_delivery_head(self, record, expected_head):
            self.pushed.append(expected_head)
            self.head = expected_head
        def _remote_ref(self, ref, required=False):
            return self.head

    with ExitStack() as stack:
        # This native fixture uses synthetic Git roots and SHAs. Model no
        # eligible test conflicts; real Git composition has its own coverage.
        manager = Mock()
        manager.test_redelivery_gate.return_value = None
        stack.enter_context(patch.object(service, "_worktree_manager", return_value=manager))
        stack.enter_context(patch.object(service, "_canonical_repository_identity", return_value="fixture:" + str(root)))
        stack.enter_context(patch.object(service.merge_grants, "automatic", return_value=grant))
        stack.enter_context(patch.object(service.merge_grants, "current", return_value=grant))
        stack.enter_context(patch.object(service.merge_grants, "covers", return_value=True))
        stack.enter_context(patch.object(delivery_polling, "database_epoch", return_value=int(time.time())))
        factory = stack.enter_context(patch.object(service, "remote_factory"))

        # Observation path: a baselines-only conflict resolves once and pushes the delivery branch.
        run, pr, record = reviewed("conflict-baselines")
        remote = Remote({"disposition": "green", "exit_code": 0, "prospective": "c" * 40,
                         "baseline_regeneration": regenerated, "verification_observations": [], "output": ""})
        factory.return_value = remote
        first = service.observe_draft_ready("conflict-baselines")
        assert first["reason"] == "baselines_conflict_resolved" and first["pushed_head"] == "c" * 40, first
        assert remote.pushed == ["c" * 40] and remote.gate_calls == 1
        reconciled = receipts(pr, "merge_reconciliation")
        assert len(reconciled) == 1 and reconciled[0].payload["reconciled_head"] == "c" * 40, reconciled
        events = graph.produced_events(run.id, kind="delivery.baselines_conflict_resolution")
        assert [event.payload["outcome"] for event in events] == ["pushed"], events
        assert events[0].payload["attempted_head"] == record.head_commit
        # Fail-closed one attempt: the same (delivery, head) goes to the operator, never a second push.
        with patch("agentos.service.time.time", return_value=time.time() + 400):
            second = service.observe_draft_ready("conflict-baselines")
        assert second["reason"] == "delivery_recovery_requested" and not second["automatic_action"], second
        assert remote.pushed == ["c" * 40] and remote.gate_calls == 1
        assert len(graph.produced_events(run.id, kind="delivery.baselines_conflict_resolution")) == 1

        # The redelivery fingerprint reads the native quota window for one run+stage
        # (the native executor in storage/delivery_execution.py owns landing-time conflicts).
        stage = "mechanical_redelivery"
        trigger = {"mergeable": "CONFLICTING", "merge_state_status": "DIRTY"}
        assert service._redelivery_fingerprint(run.id, stage, "b" * 40, trigger)["quota_window"] is None
        reset = int(time.time()) + 3600
        error = ServiceError("github.graphql_quota_exhausted", {"reset_epoch": reset, "quota": {"remaining": 0}})
        assert service.delivery._defer_github("conflict-baselines", run, error, stage=stage)["not_before"] == reset
        assert service._redelivery_fingerprint(run.id, stage, "b" * 40, trigger)["quota_window"] == reset
