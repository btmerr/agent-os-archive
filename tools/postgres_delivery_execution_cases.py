"""Owner-facing native delivery with mocked gates/providers and disposable state."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Event
import threading
import time
from unittest.mock import patch

from agentos.errors import ServiceError
from agentos.runner.deliver import PullRequestObservation, PullRequestOutcome, DeliveryError, DeliveryPreflightRefused
from agentos.storage import delivery_attempts as attempts, delivery_execution, delivery_call
from agentos.storage.database import StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.delivery_recovery_cards import offer
from tools.postgres_core_proof import rejected


def execution_cases(service, reader, draft, root):
    import psycopg

    graph = service.graph
    repository = {"root": str(root), "slug": "fixture/repo", "base_commit": "a" * 40,
                  "canonical_verification": {"source": "fixture", "argv": ["python3", "tools/test_gate.py"]}}
    identity = {"provider": "github", "provider_repository_id": "123", "repository": "fixture/repo"}
    grant = {"active": True, "granted_by": "fixture", "scope": "fixture", "repos": ["fixture/repo"]}
    lease_failed = Event()
    quota_error = ServiceError("github.graphql_quota_exhausted", {"reset_epoch": int(time.time()) + 3600,
                                                                 "quota": {"remaining": 0, "limit": 5000}})

    def fixture(label):
        run, pr, record, _ = draft(label, repository=repository)
        review = graph.put_node("Review", {"approve": True, "head_commit": record.head_commit}, {"creator": "fixture"})
        graph.put_edge(run.id, review.id, "reviewed_by")
        card, _ = offer(graph, label, run.id, record, mode="merge", live={"state": "OPEN"})
        return run, pr, record, card
    def phase(label):
        with graph.transaction() as tx:
            current = attempts.latest(tx, label)
        return current["payload"]["phase"] if current else None
    def answer(card):
        return service.answer_decision(decision_id=card.id, choice="resume", approver="fixture")
    def finish(label, run, pr, record):
        receipt = service._record_observed_merge(run, pr, record, "c" * 40)
        service._finalize_merged(label, receipt=receipt)

    class Remote:
        def __init__(self, label, mode="green"):
            self.label, self.mode, self.calls, self.reads, self.identities = label, mode, [], 0, 0
        def _remote_ref(self, ref, *, required=False):
            if ref == "refs/heads/main" and self.mode in {"green", "slow-gate"} and "push" in self.calls:
                return "c" * 40
            return None
        def observe_repository_identity(self, record):
            self.calls.append("identity")
            if self.mode == "quota-before":
                raise quota_error
            self.identities += 1
            return {**identity, "provider_repository_id": "999"} if (
                self.mode == "wrong-repository" or self.mode == "repository-moved" and self.identities > 1) else identity
        def resolve_merge_inputs(self, record):
            self.calls.append("inputs")
            self.reads += 1
            return {"base": ("e" if self.mode == "base-moved" and self.reads > 1 else "a") * 40,
                    "candidate": record.head_commit}
        def observe_pull_request_completion(self, record):
            self.calls.append("pr")
            closed = self.mode == "closed-before" or self.mode == "closed-during" and "gate" in self.calls
            merged = self.mode == "merged-before"
            return PullRequestObservation(repository=record.repository, number=record.number, reviewed_head=record.head_commit,
                outcome=PullRequestOutcome.CLOSED_UNMERGED if closed else PullRequestOutcome.MERGED if merged else PullRequestOutcome.OPEN,
                state="CLOSED" if closed else "MERGED" if merged else "OPEN", head_commit=record.head_commit,
                closed_at="2026-09-09T00:00:00Z" if closed else None, merged_at="2026-09-09T00:00:00Z" if merged else None,
                mergeable="MERGEABLE", merge_state_status="CLEAN", merge_commit="c" * 40 if merged else None,
                base_branch="other" if self.mode == "retargeted" else "main")
        def prospective_deploy_gate(self, record, **options):
            self.calls.append("gate")
            if self.mode == "quota-gate":
                raise quota_error
            if self.mode == "slow-gate":
                time.sleep(2.5)
            if self.mode == "lease-response-lost":
                assert lease_failed.wait(3)
            assert callable(options["gate_candidate"])
            return {"disposition": "verification_failed" if self.mode == "red" else "green",
                    "base": "a" * 40, "candidate": record.head_commit, "prospective": "c" * 40,
                    "command": "python3 tools/test_gate.py", "output": "fixture gate",
                    "failed_modules": ["tools/fixture_proof.py"] if self.mode == "red" else []}
        def push_gated_main(self, record, prospective, *, expected_base):
            self.calls.append("push")
            assert phase(self.label) == "issued", "provider call preceded its durable intent"
            assert prospective == "c" * 40 and expected_base == "a" * 40 and record.head_commit == "b" * 40
            if self.mode == "lost-response":
                raise TimeoutError("fixture provider response lost")
            if self.mode in {"preflight-refused", "refusal-interrupted", "wrong-refusal"}:
                raise DeliveryPreflightRefused(DeliveryError("merge.inputs_changed"), record=record,
                    prospective="d" * 40 if self.mode == "wrong-refusal" else prospective, expected_base=expected_base)
            return {"merged": True, "sha": ("e" if self.mode == "wrong-result" else "c") * 40}

    with ExitStack() as stack:
        stack.enter_context(patch.object(service, "_canonical_repository_identity", return_value="fixture:" + str(root)))
        authority = stack.enter_context(patch.object(service.merge_grants, "automatic", return_value=grant))
        factory = stack.enter_context(patch.object(service, "remote_factory"))
        for mode in ("green", "red", "quota-gate", "base-moved", "repository-moved", "lost-response", "wrong-result",
                     "receipt-interrupted", "issue-response-lost", "preflight-refused", "refusal-interrupted", "wrong-refusal",
                     "slow-gate", "lease-response-lost"):
            label = "execution-" + mode
            run, pr, record, card = fixture(label)
            remote = Remote(label, mode)
            factory.return_value = remote
            with ExitStack() as failure:
                if mode in {"slow-gate", "lease-response-lost"}:
                    failure.enter_context(patch.object(delivery_execution, "LEASE_SECONDS", 2))
                if mode == "lease-response-lost":
                    renewal, renewals = delivery_call.renew, []
                    def interrupted_renewal(*args, **kwargs):
                        value = renewal(*args, **kwargs)
                        renewals.append(value)
                        if len(renewals) == 2:
                            lease_failed.set()
                            raise StorageError("fixture lease commit response lost")
                        return value
                    failure.enter_context(patch.object(delivery_call, "renew", new=interrupted_renewal))
                if mode == "refusal-interrupted":
                    edge = GraphStore.put_edge
                    def interrupted_refusal(tx, src, dst, kind, **options):
                        value = edge(tx, src, dst, kind, **options)
                        if kind == "receipt_of" and tx.require(src).payload.get("effect") == "delivery_preflight_refused":
                            raise RuntimeError("fixture refusal receipt interrupted")
                        return value
                    failure.enter_context(patch.object(GraphStore, "put_edge", new=interrupted_refusal))
                if mode == "receipt-interrupted":
                    failure.enter_context(patch.object(delivery_execution, "record_completion",
                        side_effect=RuntimeError("fixture receipt commit interrupted")))
                if mode == "issue-response-lost":
                    issue = attempts.issue
                    def interrupted_issue(*args, **kwargs):
                        issue(*args, **kwargs)
                        raise RuntimeError("fixture issue commit response lost")
                    failure.enter_context(patch.object(attempts, "issue", new=interrupted_issue))
                answer(card)
            assert len(graph.neighbors(card.id, edge_type="answers", direction="in")) == 1
            assert not any(thread.name == f"delivery-lease-{run.id}" for thread in threading.enumerate())
            if mode in {"green", "slow-gate"}:
                assert phase(label) == "merged" and service._mission_row(label)["state"] == "MERGED"
                receipt = service._receipt_for(run.id, "merge")
                assert receipt.payload["head_commit"] == record.head_commit and receipt.payload["composition_gate_receipt"]
                assert remote.calls == ["identity", "pr", "inputs", "gate", "pr", "identity", "inputs", "push"]
            elif mode in {"red", "quota-gate", "base-moved", "repository-moved", "preflight-refused"}:
                assert phase(label) == "aborted"
                assert remote.calls.count("push") == (1 if mode == "preflight-refused" else 0)
                # A red gate is an owner-visible blocker; a quota deferral
                # or an operational failure keeps its own wording.
                blocked = service._mission_row(label)["blocked_reason"] or ""
                assert (blocked == "Pre-landing gate failed: tools/fixture_proof.py") is (mode == "red"), blocked
                if mode == "red":
                    hint = service.recovery_hint(label)
                    assert "will not retry the merge automatically" in hint["reason"], hint
                    cards = [node for _, node in graph.neighbors(label, edge_type="decides", direction="in")
                             if node.payload.get("kind") == "auto_merge_blocked"]
                    assert len(cards) == 1 and cards[0].payload["blocker"] == "composition_gate"
                    assert not service._ceremony_condition_holds(cards[0])
                if mode == "quota-gate":
                    assert "will not repeat the GitHub action" in blocked, blocked
                if mode == "preflight-refused":
                    refused = [node for _, node in graph.neighbors(pr.id, edge_type="receipt_of", direction="in")
                               if node.payload.get("effect") == "delivery_preflight_refused"]
                    assert len(refused) == 1 and refused[0].payload["provider_mutation_invoked"] is False
            elif mode == "lease-response-lost":
                assert phase(label) == "reserved" and "push" not in remote.calls
                assert "outcome is not confirmed" in service._mission_row(label)["blocked_reason"]
            else:
                assert phase(label) == "issued"
                assert "outcome is not confirmed" in service._mission_row(label)["blocked_reason"]
                assert remote.calls.count("push") == (0 if mode == "issue-response-lost" else 1)
                cards = [node for _, node in graph.neighbors(label, edge_type="decides", direction="in")
                         if node.payload.get("kind") == "auto_merge_blocked"]
                assert len(cards) == 1 and "delivery_outcome_unsettled" in cards[0].payload["why_now"]
                assert cards[0].payload["options"] == ["acknowledge"]
                if mode == "refusal-interrupted":
                    assert not [node for _, node in graph.neighbors(pr.id, edge_type="receipt_of", direction="in")
                                if node.payload.get("effect") == "delivery_preflight_refused"]
            calls = list(remote.calls)
            rejected((StorageError, ServiceError), lambda: answer(card))
            assert remote.calls == calls
            if mode not in {"green", "slow-gate"}:
                # A later independent merged observation, including a manual
                # merge when no call happened, settles without another push.
                finish(label, run, pr, record)
                assert service._mission_row(label)["state"] == "MERGED"

        label = "execution-quota-before"
        run, pr, record, card = fixture(label)
        remote = Remote(label, "quota-before")
        factory.return_value = remote
        answer(card)
        assert phase(label) is None and not graph.neighbors(card.id, edge_type="answers", direction="in")
        from agentos.storage import delivery_polling
        with graph.transaction() as tx:
            cooldown = delivery_polling.latest(tx.conn, tx.scope, tx.project, delivery_polling.COOLDOWN,
                                               {"run_id": run.id, "stage": "operator_merge"})
        assert cooldown["payload"]["reset_epoch"] == quota_error.detail["reset_epoch"]
        assert "will not repeat the GitHub action" in service._mission_row(label)["blocked_reason"]

        for mode in ("no-grant", "grant-revoked", "grant-revoked-final", "wrong-repository", "retargeted"):
            label = "execution-" + mode
            run, pr, record, card = fixture(label)
            remote = Remote(label, mode)
            factory.return_value = remote
            authority.side_effect = ([grant, None] if mode == "grant-revoked" else
                                     [grant, grant, None] if mode == "grant-revoked-final" else None)
            authority.return_value = None if mode == "no-grant" else grant
            if mode in {"grant-revoked", "grant-revoked-final"}:
                answer(card)
                assert phase(label) == ("issued" if mode == "grant-revoked-final" else "aborted")
            else:
                before = graph.mutation_token()
                rejected(StorageError, lambda: answer(card))
                assert phase(label) is None and graph.mutation_token() == before
                assert not graph.neighbors(card.id, edge_type="answers", direction="in")
            assert "push" not in remote.calls
            authority.side_effect, authority.return_value = None, grant
            if mode == "grant-revoked-final":
                finish(label, run, pr, record)

        for mode in ("closed-before", "closed-during", "merged-before"):
            label = "execution-" + mode
            run, pr, record, card = fixture(label)
            remote = Remote(label, mode)
            factory.return_value = remote
            answer(card)
            assert "push" not in remote.calls
            assert service._mission_row(label)["state"] == ("MERGED" if mode == "merged-before" else "CANCELLED")
            if mode == "closed-during":
                assert phase(label) == "closed"
            else:
                assert phase(label) is None and "gate" not in remote.calls

        label = "execution-landing-busy"
        run, pr, record, card = fixture(label)
        remote = Remote(label)
        factory.return_value = remote
        mutex = service._repo_merge_lock(repository)
        entered, release = Event(), Event()
        def holder():
            assert mutex.acquire(blocking=False)
            try:
                entered.set()
                assert release.wait(10)
            finally:
                mutex.release()
        # While another merge holds the lock, an owner's resume queues this
        # episode's one background resume (2026-11-03): no remote call and no
        # attempt, one delivery.resume_queued Event and the queued status, and
        # a repeat answer starts nothing. The queued work is captured, not run,
        # so the exactly-once race below still decides the merge.
        queued = []
        service.ceremony_resume_start = queued.append
        with ThreadPoolExecutor(max_workers=1) as workers:
            held = workers.submit(holder)
            try:
                assert entered.wait(10)
                for _ in range(2):
                    assert answer(card)["delivery_status"] == "queued: another merge is running"
                assert not remote.calls and phase(label) is None and len(queued) == 1
                assert len([event for event in graph.events_matching(kind="delivery.resume_queued")
                            if event.payload.get("decision_id") == card.id]) == 1
            finally:
                release.set()
                del service.ceremony_resume_start
            held.result(timeout=10)
        from agentos.service import _CEREMONY_RESUME_LOCK, _CEREMONY_RESUMES_IN_FLIGHT
        with _CEREMONY_RESUME_LOCK:
            _CEREMONY_RESUMES_IN_FLIGHT.discard(str(card.payload.get("delivery_episode") or card.id))
        rejected(psycopg.errors.InsufficientPrivilege, lambda: reader._answer_delivery_recovery(
            decision=card, mission_id=label, choice="resume", approver="fixture"))
        assert phase(label) is None
        with ThreadPoolExecutor(max_workers=2) as workers:
            def compete(_):
                try:
                    return answer(card)
                except (StorageError, ServiceError) as exc:
                    return str(exc)
            list(workers.map(compete, range(2)))
        assert phase(label) == "merged" and remote.calls.count("push") == 1
        assert len(graph.neighbors(card.id, edge_type="answers", direction="in")) == 1
