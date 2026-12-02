"""Atomic owner recovery choices in disposable PostgreSQL; no model providers.

The journal-write cases replay interrupted pipeline and broker writes against
real stores: a competing session holds the workspace commit-order lock, a
commit acknowledgment is lost after a real commit or rollback, or a response
fails after its action committed. Counters prove which callbacks ran.

The response cases drive the real start_run and the guarded pipeline resume
over disposable Git candidates; only the executor and reviewer adapters are
deterministic. A second, genuinely separate workspace proves isolation.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.access_broker import AccessBroker, Observation, grant_revoked
from agentos.errors import ServiceError
from agentos.graph import GraphError
from agentos.runner.process import ProcessHandle
from agentos.service import MissionService
from agentos.storage import pipeline_choice_service as journal
from agentos.storage import pipeline_choices, pipeline_restart, recovery, startup_reconcile
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service_launch import bound_service, close_bound_service
from agentos.workflow import ObservedEvent
from tests.test_access_broker import AccessBrokerTest, NOW
from tools.postgres_approval_checks import exercise_approval
from tools.postgres_core_proof import rejected
from tools.postgres_pipeline_restart_proof import create
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, restored_native_fixture, proof_cli
from tools.postgres_startup_checks import IDENTITY


# Captured before the journal world pins recorded outcomes; a real launch reads its own.
REAL_OUTCOME = ProcessHandle.outcome


def offer(service, row):
    return service.delivery._pipeline_recovery_decision(row, observed_at=0)


def answer(service, card, choice):
    return service.answer_decision(decision_id=card.id, choice=choice, approver="fixture-owner", channel="browser")


def choices(service, reading, alternate):
    import psycopg
    graph = service.graph
    row = create(service, "owner-defer")
    with patch.object(service, "startup_canaries_ready", False):
        rejected(ServiceError, service.observe_orphaned_pipelines)
    rejected(psycopg.errors.InsufficientPrivilege, reading.observe_orphaned_pipelines)
    before = graph.mutation_token()
    with patch.object(GraphStore, "put_edge", side_effect=RuntimeError("fixture card linkage failure")):
        rejected(RuntimeError, lambda: offer(service, row))
    assert graph.mutation_token() == before
    rejected(psycopg.errors.InsufficientPrivilege, lambda: offer(reading, row))
    with graph.transaction() as tx:
        for index in range(1001):
            tx.put_node("Decision", {"kind": "pipeline_recovery", "pipeline_episode": f"unrelated:{index}"},
                        {"creator": "fixture"})
    with patch.object(service.notifier, "notify") as notify, ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: offer(service, row), range(3)))
    assert sum(created for _, created in results) == 1 and notify.call_count == 1
    card = results[0][0]
    assert card.payload["options"] == ["resume", "defer", "abandon"]
    orphan = graph.put_node("Decision", {**card.payload, "pipeline_episode": "unbound:VERIFYING:0"}, {"creator": "fixture"})
    rejected(ServiceError, lambda: answer(service, orphan, "defer"))
    rejected(StorageError, lambda: pipeline_choices.answer(graph, orphan, row, "defer", "fixture-owner",
        expected_epoch=service.registry.epoch, host=service.registry.host))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: answer(reading, card, "defer"))
    with patch.object(service, "startup_canaries_ready", False):
        rejected(ServiceError, lambda: answer(service, card, "resume"))
    before = graph.mutation_token()
    with patch.object(pipeline_choices, "set_blocked_in", side_effect=RuntimeError("fixture blocker failure")):
        rejected(RuntimeError, lambda: answer(service, card, "defer"))
    assert graph.mutation_token() == before and not graph.neighbors(card.id, edge_type="answers", direction="in")
    def defer(_):
        try:
            return answer(service, card, "defer")
        except (StorageError, ServiceError):
            return None
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(defer, range(3)))
    assert sum(item is not None for item in results) == 1
    assert len(graph.neighbors(card.id, edge_type="answers", direction="in")) == 1
    assert service._mission_row(row["mission_id"])["blocked_reason"] == pipeline_choices.PAUSED
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), patch.object(MissionService, "retry_pipeline") as retry:
        findings = service.observe_orphaned_pipelines()
        retry.assert_not_called()
    assert any(item.get("reason") == "storage.pipeline_restart_owner_deferred" for item in findings)
    assert service._mission_row(row["mission_id"])["blocked_reason"] == pipeline_choices.PAUSED
    row = create(service, "owner-abandon")
    card, _ = offer(service, row)
    before = graph.mutation_token()
    with patch.object(GraphStore, "apply_workflow", side_effect=RuntimeError("fixture abandon transition failure")):
        rejected(RuntimeError, lambda: answer(alternate, card, "abandon"))
    assert graph.mutation_token() == before and service._mission_row(row["mission_id"])["state"] == "VERIFYING"
    with patch.object(startup_reconcile, "load_recorded_identity", side_effect=AssertionError("abandon accessed process files")), \
            patch.object(MissionService, "retry_pipeline", side_effect=AssertionError("abandon executed pipeline")):
        answer(alternate, card, "abandon")
    assert service._mission_row(row["mission_id"])["state"] == "FAILED"
    assert len(graph.produced_events(row["run_id"], kind="pipeline.recovery_abandoned")) == 1


def resume_and_unknown(service):
    graph = service.graph
    row = create(service, "owner-resume")
    card, _ = offer(service, row)
    calls = []
    def retry(bound, mission_id, **kwargs):
        calls.append(mission_id)
        assert kwargs["_expected_row"]["run_id"] == row["run_id"]
        version = bound._cursor(mission_id).version
        with bound.graph.transaction() as tx:
            tx.apply_workflow(ObservedEvent(mission_id=mission_id, to_state="FAILED", trigger="verification_failed",
                expected_version=version, run_id=row["run_id"]))
    def resume(_):
        try:
            return answer(service, card, "resume")
        except (StorageError, ServiceError):
            return None
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), \
            patch.object(MissionService, "retry_pipeline", retry), ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(resume, range(3)))
    assert calls == [row["mission_id"]]
    with graph.transaction() as tx:
        claims = pipeline_restart.prior_claims(tx, row["run_id"])
        assert len(claims) == 1 and claims[0].payload["automatic"] is False
        assert len(pipeline_restart.related(tx, claims[0].id, "receipt_of", "in")) == 1
    row = create(service, "owner-unknown")
    service._claim_restart_recovery(row=row, action="retry_pipeline", failure_at=service.worker_started_at)
    card, _ = offer(service, row)
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), patch.object(MissionService, "retry_pipeline") as retry:
        rejected(StorageError, lambda: answer(service, card, "resume"))
        retry.assert_not_called()
    assert not graph.neighbors(card.id, edge_type="answers", direction="in")
    return card, row


def defer_after_claim(service):
    graph = service.graph
    row = create(service, "owner-defer-after-claim")
    card, _ = offer(service, row)
    original = MissionService._claim_restart_recovery
    def claim(bound, **kwargs):
        receipt = original(bound, **kwargs)
        if receipt is not None:
            answer(service, card, "defer")
        return receipt
    with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), \
            patch.object(MissionService, "_claim_restart_recovery", claim), \
            patch.object(MissionService, "_verify_and_review", side_effect=AssertionError("deferred pipeline ran")):
        findings = service.observe_orphaned_pipelines()
    assert any(item["mission"] == row["mission_id"] and item.get("reason") == "storage.pipeline_restart_owner_deferred"
               for item in findings)
    assert not graph.produced_events(row["run_id"], kind="recovery.pipeline_resumed")


def withdrawal_race(service, reading):
    import psycopg
    graph = service.graph
    row = create(service, "owner-withdrawal-race")
    card, _ = offer(service, row)
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reading._withdraw_advanced_pipeline_recovery_decisions(row["mission_id"]))
    service._withdraw_advanced_pipeline_recovery_decisions(row["mission_id"])
    assert not graph.neighbors(card.id, edge_type="answers", direction="in")
    with graph.transaction() as tx:
        tx.apply_workflow(ObservedEvent(mission_id=row["mission_id"], to_state="FAILED", trigger="verification_failed",
            expected_version=row["workflow_version"], run_id=row["run_id"]))
    before = graph.mutation_token()
    with patch.object(GraphStore, "put_edge", side_effect=RuntimeError("fixture withdrawal linkage failure")):
        rejected(RuntimeError, lambda: service._withdraw_advanced_pipeline_recovery_decisions(row["mission_id"]))
    assert graph.mutation_token() == before
    def attempt(index):
        if index < 2:
            service._withdraw_advanced_pipeline_recovery_decisions(row["mission_id"])
        else:
            try:
                answer(service, card, "defer")
            except (ServiceError, StorageError):
                pass
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(attempt, range(3)))
    responses = graph.neighbors(card.id, edge_type="answers", direction="in")
    assert len(responses) == 1 and responses[0][1].payload["choice"] == "withdrawn"


COMMIT_ORDER = "SELECT position FROM agentos.journal_heads WHERE workspace_id=%s FOR UPDATE"
SELECTED = "verification.test_impact_selected"


class Contention:
    """A competing PostgreSQL session holds the commit-order lock for ``blocked`` attempts.

    Every ``graph.transaction()`` entry is one counted attempt. ``change``
    commits through real stores at the first attempt, before the competitor
    takes the lock, so only that attempt's own write boundary or a later
    attempt's revalidation can observe it.
    """

    def __init__(self, dsn, graph, *, blocked, change=None):
        self.dsn, self.graph, self.blocked, self.change = dsn, graph, blocked, change
        self.attempts, self.errors, self.held = 0, [], False

    def __enter__(self):
        import psycopg
        from agentos import policy as policy_mod
        self.other = psycopg.connect(self.dsn)
        original = self.graph.transaction
        # Since 2043c4f9 a writer queues for the commit-order row up to
        # database.budget.commit_order_lock_ms (15 s) before failing; each
        # blocked attempt here must still fail promptly as commit-order busy.
        real_get_int = policy_mod.get_int
        self._pin = patch.object(policy_mod, "get_int", side_effect=lambda key: (
            1000 if key == "database.budget.commit_order_lock_ms" else real_get_int(key)))
        self._pin.start()

        @contextmanager
        def transaction():
            self.attempts += 1
            if self.change is not None:
                change, self.change = self.change, None
                del self.graph.transaction
                try:
                    change()
                finally:
                    self.graph.transaction = transaction
            if self.attempts <= self.blocked and not self.held:
                position = self.other.execute(COMMIT_ORDER, (self.graph.scope.workspace,)).fetchone()
                assert position is not None, "the competitor did not take the commit-order lock"
                self.held = True
            elif self.attempts > self.blocked and self.held:
                self.other.rollback()
                self.held = False
            try:
                with original() as tx:
                    yield tx
            except Exception as exc:
                self.errors.append(exc)
                raise
        self.graph.transaction = transaction
        return self

    def __exit__(self, *exc):
        del self.graph.transaction
        self._pin.stop()
        self.other.rollback()
        self.other.close()

    def assert_busy(self, count):
        """The blocked attempts failed with the real, marked lock timeout."""
        from psycopg.errors import LockNotAvailable
        from agentos.storage.database import commit_order_busy
        assert len(self.errors) == count, self.errors
        assert all(isinstance(exc, LockNotAvailable) and commit_order_busy(exc) for exc in self.errors), self.errors


class _Abort(Exception):
    pass


@contextmanager
def lost_commit(graph, *, committed):
    """The next transaction's commit acknowledgment is lost after a real commit or rollback."""
    import psycopg
    original, armed = graph.transaction, [True]

    @contextmanager
    def transaction():
        if not armed[0]:
            with original() as tx:
                yield tx
            return
        armed[0] = False
        try:
            with original() as tx:
                yield tx
                if not committed:
                    raise _Abort
        except _Abort:
            pass
        raise psycopg.OperationalError("fixture: connection lost awaiting the commit acknowledgment")
    graph.transaction = transaction
    try:
        yield armed
    finally:
        del graph.transaction


class Provider:
    """Deterministic external callback; refuses unless the intent is durable."""

    def __init__(self, broker, grant):
        self.broker, self.grant = broker, grant
        self.calls, self.observations, self.record, self.after = 0, 0, None, None

    def mutate(self):
        self.calls += 1
        if not any(node.payload.get("access_status") == "intent" for node in self.broker._receipts(self.grant.id)):
            raise AssertionError("provider reached before durable intent")
        self.record = {"number": 7, "url": "https://github.test/acme/private/pull/7", "repository": "acme/private",
                       "base_branch": "main", "head_branch": "agentos/run-1", "head_commit": "b" * 40,
                       "is_draft": True}
        if self.after is not None:
            self.after()
        return self.record

    def observe(self):
        self.observations += 1
        return (Observation.ABSENT, None) if self.record is None else (Observation.FOUND, self.record)


class Brokered:
    """One grant executed through a real broker over a project graph."""

    def __init__(self, graph, label, **grant):
        fixture = AccessBrokerTest()
        self.graph = graph
        self.grant = fixture._grant(mission_id=label, approving_answer_id=f"answer:{label}", **grant)
        self.request = fixture._request(self.grant)
        self.broker = AccessBroker(graph, clock=lambda: NOW)
        self.provider = Provider(self.broker, self.grant)

    def execute(self, broker=None, **changes):
        broker = broker or self.broker
        request = AccessBrokerTest._request(self.grant, **changes) if changes else self.request
        return broker.execute(grant=self.grant, request=request, mutate=self.provider.mutate,
                              observe=self.provider.observe, approval_check=lambda grant: (
                                  "access.approval_revoked" if grant_revoked(self.graph, grant.approving_answer_id)
                                  else None))

    def statuses(self, broker=None):
        return sorted(node.payload["access_status"] for node in (broker or self.broker)._receipts(self.grant.id))

    def revoke(self):
        self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
                                        "approving_answer_id": self.grant.approving_answer_id}, {"creator": "fixture-owner"})


def broker_cases(dsn, graph, fresh):
    """Intent before effect, bounded retries, uncertainty and authority on native receipts."""
    case = Brokered(graph, "intent-retry")
    with Contention(dsn, graph, blocked=1) as contention:
        receipt = case.execute()
    assert receipt.ok and receipt.recovery is None and case.provider.calls == 1
    assert contention.attempts == 3 and case.statuses() == ["intent", "success"]  # intent twice, then success
    contention.assert_busy(1)

    case = Brokered(graph, "intent-exhausted")
    with Contention(dsn, graph, blocked=10) as contention:
        first = case.execute()
    assert (first.status, first.code) == ("interrupted", "access.intent_not_recorded"), first
    assert first.recovery["attempts"] == 3 and first.recovery["retry_budget_exhausted"]
    assert "LockNotAvailable" in first.recovery["error"] and contention.attempts == 3
    contention.assert_busy(3)
    assert (case.provider.calls, case.statuses()) == (0, [])
    # A fresh broker over a fresh project graph shares the spent budget.
    again = AccessBroker(fresh, clock=lambda: NOW)
    with Contention(dsn, fresh, blocked=0) as contention:
        duplicate = case.execute(again)
    assert duplicate.code == "access.intent_not_recorded" and duplicate.recovery["retry_budget_exhausted"]
    assert contention.attempts == 0 and (case.provider.calls, case.statuses(again)) == (0, [])

    case = Brokered(graph, "intent-revoked")
    with Contention(dsn, graph, blocked=1, change=case.revoke) as contention:
        receipt = case.execute()
    assert (receipt.status, receipt.code, contention.attempts) == ("refused", "access.approval_revoked", 1), receipt
    assert (case.provider.calls, case.statuses()) == (0, [])
    assert case.execute().code == "access.approval_revoked" and case.provider.calls == 0

    case = Brokered(graph, "intent-bindings")
    with Contention(dsn, graph, blocked=0) as contention:
        stale = case.execute(reviewed_candidate_digest="review-digest-other")
        answer_changed = case.execute(approving_answer_id="answer:other")
        target_changed = case.execute(target={**case.grant.target, "head_commit": "c" * 40})
    assert (stale.code, answer_changed.code, target_changed.code) == (
        "access.reviewed_candidate_stale", "access.approving_answer_id_mismatch", "access.target_mismatch")
    assert contention.attempts == 0 and (case.provider.calls, case.statuses()) == (0, [])

    case = Brokered(graph, "intent-lost")
    with lost_commit(graph, committed=False):
        first = case.execute()
    assert (first.status, first.code) == ("interrupted", "access.intent_commit_uncertain"), first
    assert first.recovery["uncertain"] and first.recovery["committed"] is None and case.provider.calls == 0
    assert case.statuses() == []
    # Remaining attempts and an absent intent never authorize another write: both brokers only observe.
    for broker in (case.broker, AccessBroker(fresh, clock=lambda: NOW)):
        with Contention(dsn, broker.graph, blocked=0) as contention:
            continued = case.execute(broker)
        assert (continued.status, continued.code) == ("interrupted", "access.intent_commit_uncertain"), continued
        assert (continued.recovery["uncertain"], continued.recovery["attempts"]) == (True, 1), continued.recovery
        assert contention.attempts == 0 and case.provider.calls == 0 and case.statuses() == []

    case = Brokered(graph, "intent-landed")
    with lost_commit(graph, committed=True):
        receipt = case.execute()
    assert receipt.ok and case.provider.calls == 1 and case.statuses() == ["intent", "success"]

    case = Brokered(graph, "result-unrecorded")
    fault = lost_commit(graph, committed=False)
    case.provider.after = fault.__enter__
    first = case.execute()
    fault.__exit__(None, None, None)
    case.provider.after = None
    assert (first.status, first.code) == ("unresolved", "access.result_not_recorded"), first
    assert first.result["number"] == 7 and first.recovery["uncertain"]
    assert case.statuses() == ["intent"]  # A missing receipt does not prove a missing effect.
    # The provider is observed, never called again, and the uncertain receipt is not rewritten.
    with Contention(dsn, fresh, blocked=0) as contention:
        second = case.execute(AccessBroker(fresh, clock=lambda: NOW))
    assert (second.status, second.code) == ("unresolved", "access.result_not_recorded"), second
    assert second.result["number"] == 7 and second.recovery["uncertain"] and contention.attempts == 0
    assert (case.provider.calls, case.provider.observations) == (1, 1) and case.statuses() == ["intent"]

    case = Brokered(graph, "intent-unchanged")
    with Contention(dsn, graph, blocked=0) as contention:
        first, second = case.execute(), case.execute()
    assert first.ok and second.ok and first.recovery is None and case.provider.calls == 1
    assert contention.attempts == 2 and contention.errors == [] and case.statuses() == ["intent", "success"]



class Pipeline:
    """One native VERIFYING or REVIEWING mission and counted pipeline callbacks."""

    DETAIL = {"commands": [["python3", "-m", "unittest"]]}

    def __init__(self, service, label, *, reviewing=False):
        self.service, self.label = service, label
        self.row = create(service, label)
        if reviewing:
            with service.graph.transaction() as tx:
                tx.apply_workflow(ObservedEvent(mission_id=label, to_state="REVIEWING", trigger="review_begin",
                    expected_version=self.row["workflow_version"], run_id=self.row["run_id"]))
            self.row = service._mission_row(label)
        self.run = service.graph.require(self.row["run_id"])
        self.verifications, self.later, self.reviews = 0, 0, 0

    def current(self, service=None):
        return (service or self.service)._mission_row(self.label)

    def events(self, kind):
        return self.service.graph.produced_events(self.run.id, kind=kind)

    def cards(self):
        return [node for node in self.service.graph.iter_type("Decision")
                if node.payload.get("kind") == "pipeline_recovery" and node.payload.get("run_id") == self.run.id]

    def command(self, state, trigger):
        return lambda: self.service._command(self.label, state, trigger=trigger, cursor=self.service._cursor(self.label))

    def verify(self, service=None, *, fault=None):
        """The real interruption boundary around a counted verification callback."""
        service = service or self.service

        def inner(bound, mission_id, run, *args, **kwargs):
            self.verifications += 1
            with fault or nullcontext():
                bound._event(run.id, SELECTED, self.DETAIL)
            self.later += 1
        manager = Mock(observe_head=Mock(return_value="b" * 40), is_dirty=Mock(return_value=False))
        with patch.object(MissionService, "_verify_and_review_inner", inner), \
                patch.object(MissionService, "_record_executor_decision_ledger", return_value=None), \
                patch("agentos.service.executor_incomplete_observation", return_value=None):
            service._verify_and_review(self.label, self.run, Mock(base_commit="a" * 40), manager)

    def returned_review(self):
        """The reviewer callback; each scenario calls it once per returned verdict."""
        self.reviews += 1
        return {"approve": True, "blockers": [], "notes": "ok", "manifest_digest": "m" * 64,
                "head_commit": "b" * 40, "outcome": "approved"}

    def persist(self, payload, review_id, service=None):
        service = service or self.service
        with journal.interruption(service, self.label, self.run):
            return journal.persist_review(service, self.run, payload, {"creator": "overseer", "model": "fixture"},
                                          review_id=review_id)

    def interruption(self):
        [event] = self.events(journal.INTERRUPTED)
        return event.payload["recovery"]


def selection_cases(dsn, service):
    """The verification-selection record: bounded retry, exhaustion, uncertainty and fencing."""
    case = Pipeline(service, "selection-retry")
    with Contention(dsn, service.graph, blocked=1) as contention:
        case.verify(fault=nullcontext())
    contention.assert_busy(1)
    [event] = case.events(SELECTED)
    assert {key: value for key, value in event.payload.items() if key != "at"} == {"kind": SELECTED, **case.DETAIL}
    assert (case.verifications, case.later, case.cards(), contention.attempts) == (1, 1, [], 2)
    assert case.current()["state"] == "VERIFYING" and case.events(journal.INTERRUPTED) == []

    case = Pipeline(service, "selection-exhausted")
    with Contention(dsn, service.graph, blocked=3) as contention:
        case.verify()
    contention.assert_busy(3)
    # Nothing that depends on the selection record ran, and nothing was replayed.
    assert (case.verifications, case.later, case.events(SELECTED)) == (1, 0, [])
    details = case.interruption()
    assert (details["stage"], details["outcome"], details["attempts"]) == ("verification_selection", "rolled_back", 3)
    assert details["retry_budget_exhausted"] and details["restart_observed"] is False
    assert "LockNotAvailable" in details["error"]
    [card] = case.cards()
    assert card.payload["options"] == ["resume", "defer", "abandon"]
    assert "verification selection record" in card.payload["why_now"] and "restarted" not in card.payload["why_now"]
    hint = service.recovery_hint(case.label)
    assert hint["label"] == "Pipeline interrupted" and "retry budget is exhausted after 3 attempts" in hint["reason"]
    assert "LockNotAvailable" in case.current()["blocked_reason"]
    # Repeated observation reads state; it neither writes nor re-runs anything.
    token = service.graph.mutation_token()
    for _ in range(3):
        service.recovery_hint(case.label)
        service._mission_row(case.label)
    assert service.graph.mutation_token() == token
    assert (case.verifications, len(case.cards()), len(case.events(journal.INTERRUPTED))) == (1, 1, 1)
    exhausted = case

    case = Pipeline(service, "selection-lost")
    with lost_commit(service.graph, committed=False) as armed:
        case.verify()
    assert armed == [False] and (case.verifications, case.later, case.events(SELECTED)) == (1, 0, [])
    details = case.interruption()
    assert details["uncertain"] and details["committed"] is None and details["attempts"] == 1
    assert "could not confirm" in service.recovery_hint(case.label)["reason"] and len(case.cards()) == 1

    case = Pipeline(service, "selection-landed")
    with lost_commit(service.graph, committed=True) as armed:
        case.verify()
    # The committed record is re-read, not rewritten, and the pipeline continues.
    assert armed == [False] and len(case.events(SELECTED)) == 1 and (case.verifications, case.later) == (1, 1)
    assert case.events(journal.INTERRUPTED) == [] and case.cards() == []

    case = Pipeline(service, "selection-unchanged")
    with Contention(dsn, service.graph, blocked=0) as contention:
        case.verify()
    assert (contention.attempts, contention.errors, len(case.events(SELECTED))) == (1, [], 1)
    assert (case.verifications, case.later, case.cards(), case.events(journal.INTERRUPTED)) == (1, 1, [], [])
    return exhausted


def review_cases(dsn, service, fresh):
    """The returned Review is saved once under its bindings; nothing fabricates a verdict."""
    case = Pipeline(service, "review-retry", reviewing=True)
    payload = case.returned_review()
    with Contention(dsn, service.graph, blocked=2) as contention:
        review = case.persist(payload, "01REVIEWNATIVERETRY000000")
    contention.assert_busy(2)
    assert contention.attempts == 3 and case.reviews == 1 and dict(review.payload) == payload
    linked = [node for _, node in service.graph.neighbors(case.run.id, edge_type="reviewed_by", direction="out")]
    assert [node.id for node in linked] == [review.id] and service._approved_review_digest(case.run.id) == "m" * 64

    case = Pipeline(service, "review-exhausted", reviewing=True)
    payload = case.returned_review()
    with Contention(dsn, service.graph, blocked=3) as contention:
        assert case.persist(payload, "01REVIEWNATIVEEXHAUSTED00") is None
    contention.assert_busy(3)
    assert case.reviews == 1 and service.graph.get("01REVIEWNATIVEEXHAUSTED00") is None
    assert service._approved_review_digest(case.run.id) is None and case.current()["state"] == "REVIEWING"
    details = case.interruption()
    assert (details["stage"], details["attempts"], details["retry_budget_exhausted"]) == ("review_persistence", 3, True)
    [card] = case.cards()
    assert "returned review" in card.payload["why_now"]
    # A duplicate request through a fresh bound service shares the spent budget.
    exhausted_duplicate(dsn, fresh, lambda: journal.persist_review(
        fresh, case.run, payload, {"creator": "overseer", "model": "fixture"}, review_id="01REVIEWNATIVEEXHAUSTED00"))
    assert case.persist(payload, "01REVIEWNATIVEEXHAUSTED00", fresh) is None
    assert (case.reviews, len(case.cards()), len(case.events(journal.INTERRUPTED))) == (1, 1, 1)
    assert service._approved_review_digest(case.run.id) is None

    case = Pipeline(service, "review-uncertain", reviewing=True)
    with lost_commit(service.graph, committed=True):
        review = case.persist(case.returned_review(), "01REVIEWNATIVECOMMITTED00")
    assert review.id == "01REVIEWNATIVECOMMITTED00" and service._approved_review_digest(case.run.id) == "m" * 64
    with lost_commit(service.graph, committed=False):
        assert case.persist(case.returned_review(), "01REVIEWNATIVEUNCERTAIN00") is None
    # Missing evidence stays uncertain: no stored, linked or approved review appears for it.
    assert case.reviews == 2 and service.graph.get("01REVIEWNATIVEUNCERTAIN00") is None
    assert [node.id for _, node in service.graph.neighbors(case.run.id, edge_type="reviewed_by", direction="out")] == [
        "01REVIEWNATIVECOMMITTED00"]
    details = case.interruption()
    assert details["uncertain"] and details["stage"] == "review_persistence"

    case = Pipeline(service, "review-moved", reviewing=True)
    payload = case.returned_review()
    with Contention(dsn, service.graph, blocked=1, change=case.command("VERIFYING", "retry_pipeline")) as contention:
        rejected(ServiceError, lambda: case.persist(payload, "01REVIEWNATIVEMOVED000000"))
    assert contention.attempts == 1 and case.reviews == 1 and service.graph.get("01REVIEWNATIVEMOVED000000") is None
    assert service._approved_review_digest(case.run.id) is None and case.cards() == []


def exhausted_duplicate(dsn, fresh, work):
    """A duplicate request through a fresh bound service gets no attempt and no new budget."""
    with Contention(dsn, fresh.graph, blocked=0) as contention:
        try:
            work()
        except journal.JournalWriteInterrupted as exc:
            assert exc.recovery["retry_budget_exhausted"] and exc.recovery["attempts"] == 3, exc.recovery
        else:
            raise AssertionError("a duplicate journal write refilled its retry budget")
    assert contention.attempts == 0


def duplicate_selection(dsn, case, fresh):
    exhausted_duplicate(dsn, fresh, lambda: journal.record_event(fresh, case.run.id, SELECTED, case.DETAIL))
    with journal.interruption(fresh, case.label, case.run):
        journal.record_event(fresh, case.run.id, SELECTED, case.DETAIL)
    # The repeated report adds no record, card or claim, and verification is not re-run.
    assert (case.events(SELECTED), len(case.cards()), len(case.events(journal.INTERRUPTED))) == ([], 1, 1)
    assert (case.verifications, case.later) == (1, 0)


def scope_cases(dsn, graph, denied):
    """Reader, outsider and revoked principals are refused at their only attempt, without effect."""
    import psycopg
    for label, target, code in denied:
        token = graph.mutation_token()
        write = journal._event_write(label, "fixture.denied", {"principal": label})
        with Contention(dsn, target, blocked=0) as contention:
            refused(psycopg.errors.InsufficientPrivilege, code, lambda: journal.journal_write(
                target, write, stage="verification_selection", key=f"denied:{label}"))
        assert contention.attempts == 1 and len(contention.errors) == 1
        case = Brokered(target, f"denied-{label}")
        refused(psycopg.errors.InsufficientPrivilege, code, case.execute)
        assert case.provider.calls == 0 and case.statuses(AccessBroker(graph, clock=lambda: NOW)) == []
        assert graph.mutation_token() == token


def binding_cases(dsn, service, successor):
    """A retry after cancellation, a moved workflow or supersession is refused without a write."""
    def supersede(case):
        def change():
            with service.graph.transaction() as tx:
                tx.apply_workflow(ObservedEvent(mission_id=case.label, to_state="FAILED", trigger="verification_failed",
                    expected_version=case.current()["workflow_version"], run_id=case.run.id))
            service.cancel(case.label, superseded_by=successor, reason={"tag": "other", "note": "fixture successor"})
        return change
    for label, change, state in (
            ("selection-cancelled", lambda case: case.command("CANCELLED", "cancel"), "CANCELLED"),
            ("selection-moved", lambda case: case.command("VERIFYING", "retry_pipeline"), "VERIFYING"),
            ("selection-superseded", supersede, "CANCELLED")):
        case = Pipeline(service, label)
        with Contention(dsn, service.graph, blocked=1, change=change(case)) as contention:
            try:
                case.verify()
            except ServiceError as exc:
                assert exc.code == "pipeline.journal_binding_changed", exc
            else:
                raise AssertionError(f"{label}: the retry was not refused")
        contention.assert_busy(1)
        assert contention.attempts == 1 and (case.verifications, case.later) == (1, 0)
        assert (case.events(SELECTED), case.cards(), case.current()["state"]) == ([], [], state)
        assert case.events(journal.INTERRUPTED) == []


def refused(kind, code, work):
    """``work`` is rejected with exactly this error kind and stable code."""
    try:
        work()
    except kind as exc:
        observed = getattr(exc, "code", None) or str(exc)
        assert code in str(observed), (code, observed)
        return
    raise AssertionError(f"expected rejection: {code}")


def projection_lost(target):
    import psycopg
    return patch.object(target, "show", side_effect=psycopg.OperationalError("fixture: response projection lost"))


def spec_ready(service, label):
    from agentos.service import mission_digest
    from agentos.storage.workflow import WorkflowStore
    graph = service.graph
    payload = {"goal": label, "engine": "codex", "repository": {"root": str(service.state_root), "base_commit": "a" * 40},
               "verification_commands": [["python3", "-c", "pass"]], "writable_paths": ["fixture.py"]}
    decision = graph.put_node("Decision", {"title": "approve", "mission_digest": mission_digest(payload),
                              "options": ["approve", "reject"], "base_commit": "a" * 40},
                              {"creator": "fixture"})
    WorkflowStore(graph.database).create(graph.scope, graph.project, mission_id=label, goal=label, key=label,
                                         mission_payload=payload, decision_id=decision.id)
    return decision, mission_digest(payload)


class Effects:
    """Counts the external adapter callbacks while the real service code drives them.

    The executor launch, the verification run, the reviewer transport and the
    delivered-result hook each pass straight through to their real behavior.
    """

    def __init__(self, transport=None, run_id=None):
        self.transport, self.run_id, self.handles, self.verifications, self.deliveries = transport, run_id, [], 0, 0

    def counts(self):
        # A launch effect may dispatch another queued mission; only this run's launches are counted here.
        launches = [handle for handle in self.handles if self.run_id is None or handle.run_node_id == self.run_id]
        return {"launches": len(launches), "verifications": self.verifications,
                "reviews": len(self.transport.calls) if self.transport is not None else 0,
                "deliveries": self.deliveries}

    @contextmanager
    def counting(self, executor=None):
        from agentos.candidate_pipeline import CandidatePipeline
        verify, deliver = CandidatePipeline._run_impacted_verification, MissionService._capture_ready_visual

        def verification(pipeline):
            self.verifications += 1
            return verify(pipeline)

        def delivered(bound, *args, **kwargs):
            self.deliveries += 1
            return deliver(bound, *args, **kwargs)
        with patch.object(CandidatePipeline, "_run_impacted_verification", verification), \
                patch.object(MissionService, "_capture_ready_visual", delivered), \
                (self._launching(executor) if executor is not None else nullcontext()):
            yield self

    def _launching(self, executor):
        launch = executor.launch

        def counted(**kwargs):
            handle = launch(**kwargs)
            self.handles.append(handle)
            return handle
        return patch.object(executor, "launch", side_effect=counted)


def projection_after_commit(label, states):
    """This mission's response projection fails; the state it found proves the action had committed."""
    import psycopg
    real = MissionService.show

    def show(bound, mission_id, *args, **kwargs):
        if mission_id != label:
            return real(bound, mission_id, *args, **kwargs)
        states.append(bound._mission_row(mission_id)["state"])
        raise psycopg.OperationalError("fixture: response projection lost")
    return patch.object(MissionService, "show", show)


def approved_body(payload, label, **changes):
    import copy
    body = copy.deepcopy(payload)
    body["limits"]["max_fix_runs"] = 0
    body["limits"]["max_diff_lines"] = 5
    body["repository"]["slug"] = None
    body["delivery"]["requires_human"] = False
    body.update(changes)
    return body


def approve_fixture(graph, label, body, *, answer=None):
    """Real approval evidence and an APPROVED workflow for one disposable mission.

    The Decision is bound to the Mission digest and answered by a real
    approval, so the canonical approval lookup resolves it as the run's
    current authority. ``answer`` overrides that Answer's fields to make it
    stale or invalid; ``False`` leaves the Decision unanswered.
    """
    from agentos.mission import mission_digest
    from agentos.storage.workflow import WorkflowStore
    from agentos.workflow import WorkflowCommand
    decision = graph.put_node("Decision", {"kind": "approve", "mission_digest": mission_digest(body)},
                              {"creator": "fixture"})
    if answer is not False:
        approval = graph.put_node("Answer", {"choice": "approve", "workflow_mode": "guarded",
            "digest": mission_digest(body), "base_commit": body["repository"]["base_commit"], **(answer or {})},
            {"creator": "fixture"})
        graph.put_edge(approval.id, decision.id, "answers")
    workflow = WorkflowStore(graph.database)
    workflow.create(graph.scope, graph.project, mission_id=label, goal=body["goal"], key=label,
                    mission_payload=body, decision_id=decision.id)
    workflow.apply(graph.scope, graph.project, WorkflowCommand(mission_id=label, to_state="APPROVED", trigger="approve",
                   expected_version=0), key=f"approve:{label}")


def start_case(service, root, payload):
    """Real MissionService.start_run: one launch commits, its response fails, and nothing relaunches."""
    import psycopg
    from agentos.runner.remote import RemoteHost
    from agentos.storage.service import PostgresServicePersistence
    from tools.postgres_launch_checks import FixtureEngine
    graph, label = service.graph, "response-start"
    release = root / "response-start.release"
    release.touch()  # The deterministic executor finishes as soon as it is launched.
    starter = MissionService(graph, state_root=root / "start-state", engines={"stub": FixtureEngine(release)},
        oracle_transports={}, engine_slots={"stub": 4}, repo_slots={"default": 64},
        persistence=PostgresServicePersistence(graph, host=service.registry.host, notification_channels=[]),
        local_platform=RemoteHost("local", "", "", (), os="linux", architecture="x86_64", version="1"))
    approve_fixture(graph, label, approved_body(payload, label, engine="stub", writable_paths=["start-fixture.txt"],
                                                verification_commands=[["/usr/bin/true"]]))
    effects, states, handle = Effects(), [], None
    with patch.object(ProcessHandle, "outcome", REAL_OUTCOME):  # A real launch reads its own outcome.
        try:
            with effects.counting(starter.executor):
                with projection_after_commit(label, states):
                    refused(psycopg.OperationalError, "projection lost", lambda: starter.start_run(mission_id=label))
                row = starter._mission_row(label)
                handle, effects.run_id = starter.registry.get(row["run_id"]), row["run_id"]
                assert states == ["RUNNING"] and row["state"] == "RUNNING", (states, row)
                assert effects.counts()["launches"] == 1 and handle is not None
                assert len(graph.neighbors(label, edge_type="executed_as")) == 1
                assert len(graph.produced_events(row["run_id"], kind="run.started")) == 1
                # Reobservation reads the committed launch; a repeated start is refused, never relaunched.
                assert starter.show(label)["state"] == "RUNNING"
                refused(ServiceError, "run.state_invalid", lambda: starter.start_run(mission_id=label))
                assert handle.wait(timeout_seconds=30)["status"] == "succeeded"
                settled = starter.poll(mission_id=label)
                assert settled["state"] == "ALREADY_SATISFIED", (settled["state"], settled.get("blocked_reason"))
            assert effects.counts() == {"launches": 1, "verifications": 0, "reviews": 0, "deliveries": 0}, \
                effects.counts()
            assert len(graph.produced_events(row["run_id"], kind="run.started")) == 1
        finally:
            # Every deterministic executor exits once launched; wait rather than race its exit.
            for started in [handle, *effects.handles]:
                if started is not None:
                    started.wait(timeout_seconds=30)
            assert starter.notifier.close() == []

APPROVING_ANALYSIS = "The candidate keeps the tested offline admin behavior."


def review_turn(body, *, cited=True):
    """One reviewer response; an uncited confirmation is deliberately invalid evidence."""
    return {"criterion_analysis": APPROVING_ANALYSIS, "findings": [], "notes": "The only change is a comment.",
            "reviewed_criteria": [{"criterion": criterion, "citation": "verification command exited 0" if cited else ""}
                                  for criterion in body["success_criteria"]]}


class Candidate:
    """A real approved, interrupted candidate run whose owner card resumes the guarded pipeline."""

    def __init__(self, service, root, payload, label, *, cited=True, answer=None):
        import json
        from agentos.runner.process import RunPaths
        from agentos.storage.service import PostgresServicePersistence
        from tests.factories import ScriptedOracleTransport
        from tests.support_scorer import FakeGradeScorer
        self.graph, self.label = service.graph, label
        body = approved_body(payload, label, engine="claude")
        # The reviewer returns analysis then, only if needed, one confirmation pass.
        self.transport = ScriptedOracleTransport([review_turn(body, cited=cited), review_turn(body, cited=cited)])
        self.persistence = PostgresServicePersistence(self.graph, host=service.registry.host, notification_channels=[],
                                                      blobs=BlobStore(root / "bodies"))
        self.public = MissionService(self.graph, state_root=root / "candidate-state", engines={},
            oracle_transports={"stub": self.transport}, persistence=self.persistence)
        self.public.review_scorer = FakeGradeScorer()
        approve_fixture(self.graph, label, body, answer=answer)
        self.body = body
        self.manager = self.public._worktree_manager(body["repository"]["root"])
        self.allocation = self.manager.allocate(run_id=f"run-{label}", base_commit=body["repository"]["base_commit"],
                                                branch_name=f"agentos/{label}")
        paths = RunPaths((self.public.state_root / "runs" / f"run-{label}").resolve())
        paths.run_dir.mkdir(parents=True)
        paths.outcome.write_text(json.dumps({"status": "succeeded", "provider_exit_code": 0, "provider_group_dead": True}))
        paths.stdout.write_text("The approved change is implemented and ready for verification.")
        paths.stderr.write_text("")
        with (Path(self.allocation.worktree_path) / "app.py").open("a") as stream:
            stream.write("\n# Offline admin help remains available.\n")
        self.public._register_local_run(mission_id=label, run_id=f"run-{label}",
            handle=ProcessHandle(f"run-{label}", 4242, paths), run_payload={"engine": "claude", "supervisor_pid": 4242,
            "run_dir": str(paths.run_dir), "allocation": self.allocation.to_dict()}, codex_execution={},
            cursor=self.public._cursor(label))
        self.run = self.graph.require(f"run-{label}")
        self.effects = Effects(self.transport)

    def interrupt(self, *, reviewed=False):
        """Interrupt at a pipeline boundary, retaining real manifest/receipt/Review bindings."""
        from agentos.candidate_pipeline import CandidatePipeline
        target, method = (MissionService, "_deliver") if reviewed else (CandidatePipeline, "_run_impacted_verification")
        with patch.object(target, method, side_effect=RuntimeError("fixture pipeline interruption")):
            rejected(RuntimeError, lambda: self.public.poll(mission_id=self.label))
        row = self.public._mission_row(self.label)
        assert row["state"] == ("REVIEWING" if reviewed else "VERIFYING")
        assert self.graph.produced_events(self.run.id, kind="manifest.observed")
        if reviewed:
            [review] = self.reviews(approved=True)
            assert self.public._approved_review_digest(self.run.id) == review.payload["manifest_digest"]
            assert self.public._verification_receipts_valid(self.run, self.allocation, self.body, review.payload["head_commit"])
        card, created = offer(self.public, row)
        assert created and card.payload["options"] == ["resume", "defer", "abandon"]
        return card

    def reviews(self, *, approved=None):
        return [node for _, node in self.graph.neighbors(self.run.id, edge_type="reviewed_by", direction="out")
                if node.type == "Review" and not node.payload.get("checkpoint")
                and (approved is None or bool(node.payload.get("approve")) is approved)]

    def ready(self):
        return [node for node in self.graph.produced_events(self.label, kind="workflow.transition")
                if node.payload.get("trigger") == "delivery_blocked"]

    def close(self):
        self.persistence.artifact_recorder.close()
        assert self.public.notifier.close() == []
        if Path(self.allocation.worktree_path).exists():
            self.manager.cleanup(self.allocation, force=True)


def guarded_resume_case(service, root, payload):
    """Real guarded retry_pipeline: the resumed pipeline commits, its response fails, nothing repeats."""
    case = Candidate(service, root, payload, "response-resume")
    try:
        card = case.interrupt()
        states = []
        with case.effects.counting():
            with projection_after_commit(case.label, states):
                response = answer(case.public, card, "resume")
            details = response["response_interrupted"]
            assert (details["committed"], details["action"], response["state"]) == (True, "pipeline_resume", "WAITING"), \
                response
            assert "must not be repeated" in details["next_action"] and "projection lost" in details["error"]
            assert states and set(states) == {"WAITING"}, states  # every failed projection followed the commit
            committed = case.effects.counts()
            assert committed == {"launches": 0, "verifications": 1, "reviews": 1, "deliveries": 1}, committed
            # Reobservation reads the committed result; a repeated resume is refused, never replayed.
            view = case.public.show(case.label)
            assert view["state"] == "WAITING" and "branch is ready locally" in view["blocked_reason"], view
            assert view["evidence"]["passed"]
            refused(ServiceError, "decision.already_answered", lambda: answer(case.public, card, "resume"))
            assert case.public.show(case.label)["state"] == "WAITING"
            assert case.effects.counts() == committed, case.effects.counts()
        [review] = case.reviews(approved=True)
        assert review.payload["reviewer_engine"] == "stub" and len(case.ready()) == 1
        assert service._approved_review_digest(case.run.id) == review.payload["manifest_digest"]
        with service.graph.transaction() as tx:
            [claim] = pipeline_restart.prior_claims(tx, case.run.id)
            assert len(pipeline_restart.related(tx, claim.id, "receipt_of", "in")) == 1
        assert len(case.graph.neighbors(card.id, edge_type="answers", direction="in")) == 1
        assert len(case.graph.produced_events(case.run.id, kind=journal.RESUMED)) == 1
        return case, review, card
    except BaseException:
        case.close()
        raise


def mismatched_stored_review(case, review):
    """A stored approving Review bound to other artifacts is refused by the real delivery check."""
    before = case.effects.counts()
    forged = case.graph.put_node("Review", {**review.payload, "manifest_digest": "0" * 64},
                                 {"creator": "overseer", "model": "stub"})
    case.graph.put_edge(case.run.id, forged.id, "reviewed_by")
    with case.effects.counting():
        view = case.public.retry_delivery(case.label)
    assert view["state"] == "RECOVERY_REQUIRED", view
    invalidated = case.graph.produced_events(case.run.id, kind="manifest.invalidated")
    assert [(node.payload["stage"], node.payload["manifest_digest"]) for node in invalidated] == [("delivery", "0" * 64)]
    assert case.effects.counts() == before and len(case.ready()) == 1, case.effects.counts()
    # A repeated delivery request meets the same binding check and still delivers nothing.
    with case.effects.counting():
        try:
            repeated = case.public.retry_delivery(case.label)["state"]
        except ServiceError as exc:
            repeated = exc.code
    assert repeated in ("RECOVERY_REQUIRED", "retry.state_invalid") or repeated.startswith("recovery."), repeated
    assert case.effects.counts() == before and len(case.ready()) == 1, case.effects.counts()
    assert case.public.show(case.label)["state"] == "RECOVERY_REQUIRED"


def invalid_returned_review(service, root, payload):
    """An uncited returned Review is blocked by real validation; nothing approved and nothing delivered."""
    case = Candidate(service, root, payload, "response-review-invalid", cited=False)
    try:
        card = case.interrupt()
        with case.effects.counting():
            response = answer(case.public, card, "resume")
            assert response["state"] in ("FAILED", "RECOVERY_REQUIRED"), response
            observed = case.effects.counts()
            assert (observed["launches"], observed["verifications"], observed["deliveries"]) == (0, 1, 0), observed
            assert observed["reviews"] >= 1
            refused(ServiceError, "decision.already_answered", lambda: answer(case.public, card, "resume"))
            assert case.public.show(case.label)["state"] == response["state"]
            assert case.effects.counts() == observed
        [review] = case.reviews()
        assert review.payload["approve"] is False and any(
            blocker.startswith("criterion_unverified.") for blocker in review.payload["blockers"]), review.payload
        assert case.reviews(approved=True) == [] and service._approved_review_digest(case.run.id) is None
        assert case.ready() == []
    finally:
        case.close()


MANIFEST = "manifest.observed"
NOTHING_DOWNSTREAM = {"launches": 0, "verifications": 0, "reviews": 0, "deliveries": 0}


@contextmanager
def at_publication(fault):
    """Arm ``fault`` once the real manifest is generated, so it meets the publication.

    The real ``CandidatePipeline.verify`` generates and validates the manifest,
    then publishes it through ``MissionService._event``; only the graph
    boundary under that publication is faulted. The yielded list receives the
    exact observation the pipeline publishes next.
    """
    from contextlib import ExitStack
    from agentos.candidate_pipeline import CandidatePipeline
    from agentos.manifest import manifest_observation_payload
    bind, published, stack = CandidatePipeline._bind_manifest, [], ExitStack()

    def armed(pipeline, *, enforce):
        outcome = bind(pipeline, enforce=enforce)
        if outcome is None and not published:
            published.append(manifest_observation_payload(pipeline._changed_manifest, pipeline._stats))
            stack.enter_context(fault)
        return outcome
    with stack, patch.object(CandidatePipeline, "_bind_manifest", armed):
        yield published


def publication_busy(contention, count):
    """The publication's first ``count`` attempts met the real, marked commit-order lock timeout."""
    from psycopg.errors import LockNotAvailable
    from agentos.storage.database import commit_order_busy
    busy = [exc for exc in contention.errors if isinstance(exc, LockNotAvailable)]
    assert len(busy) == count and contention.errors[:count] == busy, contention.errors
    assert all(commit_order_busy(exc) for exc in busy), busy


def published(case):
    return case.graph.produced_events(case.run.id, kind=MANIFEST)


def publication_interruption(case):
    [event] = case.graph.produced_events(case.run.id, kind=journal.INTERRUPTED)
    [card] = [node for node in case.graph.iter_type("Decision")
              if node.payload.get("kind") == "pipeline_recovery" and node.payload.get("run_id") == case.run.id]
    assert card.payload["options"] == ["resume", "defer", "abandon"]
    assert "changed-file manifest record" in card.payload["why_now"] and "restarted" not in card.payload["why_now"]
    return event.payload["recovery"]


def first_pass(case, fault):
    """The run's real first pipeline pass with ``fault`` at its manifest publication."""
    with at_publication(fault) as detail:
        view = case.public.poll(mission_id=case.label)
    assert len(detail) == 1, detail
    return view, detail[0]


def assert_bound(case, node, detail):
    binding = node.payload["publication"]
    row = case.public._mission_row(case.label)
    assert {key: value for key, value in node.payload.items() if key not in ("at", "publication")} == {
        "kind": MANIFEST, **detail}
    assert (binding["mission"], binding["run"], binding["epoch"]) == (case.label, case.run.id, case.public.registry.epoch)
    assert binding["workflow_version"] <= row["workflow_version"] and binding["authority"] is not None
    assert (binding["base_commit"], binding["head_commit"], binding["manifest_digest"]) == (
        detail["base_commit"], detail["head_commit"], detail["manifest_digest"])


def continuation(case, target):
    """One same-binding continuation of the run's pipeline through the real factory and CandidatePipeline.

    The candidate is admitted and verified exactly as the service consumer does,
    publishing through ``target``'s own ``_event``; only the workflow re-entry is
    not reapplied, so the operation's original bindings are unchanged.
    """
    import copy
    from agentos.candidate_pipeline_factory import for_service
    run = target.graph.require(case.run.id)
    pipeline = for_service(target, MissionService, case.label, run, case.allocation, case.manager,
                           copy.deepcopy(dict(target.graph.require(case.label).payload)),
                           amendment=None, verify_trigger="verify_begin", verify_actor="agentos")
    pipeline.admit()
    return pipeline.verify()


def operation(case):
    """The run's pinned publication operation: ``(used, error, uncertain, original binding)``."""
    return journal._attempts.get(f"manifest:{case.run.id}:pre_verification")


def observed_only(dsn, case, targets, *, attempts, exhausted, uncertain):
    """Each continuation is admitted for observation only: no transaction, no budget, nothing downstream."""
    pinned = operation(case)
    for target in targets:
        with Contention(dsn, target.graph, blocked=0) as contention:
            try:
                continuation(case, target)
            except journal.JournalWriteInterrupted as exc:
                assert (exc.recovery["attempts"], exc.recovery["retry_budget_exhausted"],
                        exc.recovery["uncertain"]) == (attempts, exhausted, uncertain), exc.recovery
            else:
                raise AssertionError("an unfinished manifest publication was written or assumed absent")
        assert contention.attempts == 0 and operation(case) == pinned, (contention.attempts, operation(case))
    assert case.effects.counts() == NOTHING_DOWNSTREAM, case.effects.counts()


def current_card(case):
    """The run's one unanswered recovery card under the current episode, epoch and workflow version."""
    row = case.public._mission_row(case.label)
    with case.graph.transaction() as tx:
        key = pipeline_choices.episode(tx, row)
    [card] = [node for node in case.graph.iter_type("Decision")
              if node.payload.get("kind") == "pipeline_recovery" and node.payload.get("run_id") == case.run.id
              and node.payload.get("pipeline_episode") == key
              and node.payload.get("workflow_version") == row["workflow_version"]
              and node.payload.get("recovery_epoch") == case.public.registry.epoch
              and not responses(case.public, node)]
    return card


def resumed_after_interruption(case, field):
    """The owner's real resume reapplies the workflow; the pinned operation refuses it unspent."""
    pinned, card = operation(case), current_card(case)
    before = [node.id for node in published(case)]
    try:
        answer(case.public, card, "resume")
    except ServiceError as exc:
        assert (exc.code, exc.detail) == ("pipeline.journal_binding_changed", f"manifest:{field}"), exc
    else:
        raise AssertionError("a continuation under a changed binding was published")
    assert operation(case) == pinned and case.effects.counts() == NOTHING_DOWNSTREAM, case.effects.counts()
    assert [node.id for node in published(case)] == before
    refused(ServiceError, "decision.already_answered", lambda: answer(case.public, card, "resume"))
    assert responses(case.public, card) == ["resume"]


def refused_without_candidate_evidence(case):
    """No manifest was ever published, so the owner's real resume stops at the candidate guard.

    That guard precedes the answer: the card stays unanswered, so a repeat meets
    the same guard, and the pinned operation keeps its spent budget.
    """
    pinned, card = operation(case), current_card(case)
    for _ in range(2):
        refused(StorageError, "storage.pipeline_restart_candidate_changed",
                lambda: answer(case.public, card, "resume"))
        assert unresumed(case, card) == [] and operation(case) == pinned, operation(case)


def resumed_into_exhaustion(dsn, case):
    """The real guarded resume re-enters verification; its publication under the new version exhausts.

    This is the resume an owner's answer executes, driven without that answer:
    an answered resume whose pass is interrupted leaves its own claim's outcome
    unknown, which would refuse every later resume before any publication. It
    runs on the service's ordinary graph, where the contention fixture holds
    the commit-order lock across the publication's attempts.
    """
    from agentos.storage.startup_reconcile import verified_handle
    row = case.public._mission_row(case.label)
    verified_handle(case.public, row)
    contention = Contention(dsn, case.graph, blocked=3)
    with at_publication(contention) as detail:
        view = case.public.retry_pipeline(case.label, _expected_row=row)
    assert len(detail) == 1, detail
    publication_busy(contention, 3)
    return row, view, detail[0]


def revoke_current(case):
    """The owner revokes the run's current, real approval through its revocation receipt."""
    current = case.public._delivery_approval(case.label, dict(case.graph.require(case.label).payload))
    assert current is not None, "the fixture has no current approval to revoke"
    case.graph.put_node("Receipt", {"effect": "access_grant_revocation", "approving_answer_id": current.id},
                        {"creator": "fixture-owner"})


# Each first publication lacks valid authority in one way; the Decision itself is always real and bound.
UNAUTHORIZED = (("manifest-unapproved", False, False), ("manifest-stale-base", {"base_commit": "0" * 40}, False),
                ("manifest-stale-digest", {"digest": "sha256:" + "0" * 64}, False),
                ("manifest-rejected", {"choice": "reject"}, False), ("manifest-revoked", None, True))


def first_publication_refused(dsn, service, root, payload, label, answer, revoke):
    """Without current, valid, unrevoked authority the first publication writes nothing and runs nothing."""
    case = Candidate(service, root, payload, label, answer=answer)
    try:
        if revoke:
            revoke_current(case)
        contention = Contention(dsn, case.graph, blocked=0)
        with case.effects.counting():
            try:
                first_pass(case, contention)
            except ServiceError as exc:
                assert (exc.code, exc.detail) == ("pipeline.manifest_publication_refused", "manifest:authority"), exc
            else:
                raise AssertionError(f"{label}: an unauthorized manifest was published")
        assert contention.attempts == 0 and published(case) == [] and operation(case) is None, label
        assert case.effects.counts() == NOTHING_DOWNSTREAM, case.effects.counts()
        assert case.graph.produced_events(case.run.id, kind=journal.INTERRUPTED) == []
        # A continuation through the real pipeline meets the same refusal before any write.
        with Contention(dsn, case.graph, blocked=0) as contention:
            refused(ServiceError, "pipeline.manifest_publication_refused", lambda: continuation(case, case.public))
        assert contention.attempts == 0 and published(case) == [] and case.effects.counts() == NOTHING_DOWNSTREAM
    finally:
        case.close()


def manifest_cases(dsn, service, fresh, root, payload):
    """The pre-verification manifest record through the real CandidatePipeline publication."""
    from agentos.manifest import validate_manifest
    # Rolled back once by the real commit-order lock, retried, then everything downstream runs once.
    case = Candidate(service, root, payload, "manifest-retry")
    try:
        contention = Contention(dsn, case.graph, blocked=1)
        with case.effects.counting():
            view, detail = first_pass(case, contention)
        publication_busy(contention, 1)
        [record] = published(case)
        assert_bound(case, record, detail)
        validate_manifest(dict(record.payload["manifest"]), record.payload["manifest_digest"],
                          base_commit=detail["base_commit"], head_commit=detail["head_commit"])
        assert view["state"] == "WAITING" and case.effects.counts() == {
            "launches": 0, "verifications": 1, "reviews": 1, "deliveries": 1}, (
                view["state"], view.get("blocked_reason"), case.effects.counts())
        assert case.graph.produced_events(case.run.id, kind=journal.INTERRUPTED) == []
    finally:
        case.close()

    # Exhausted rollback: nothing downstream, the existing owner choice, and no refill anywhere.
    case = Candidate(service, root, payload, "manifest-exhausted")
    try:
        contention = Contention(dsn, case.graph, blocked=3)
        with case.effects.counting():
            view, detail = first_pass(case, contention)
            publication_busy(contention, 3)
            assert (published(case), case.effects.counts()) == ([], NOTHING_DOWNSTREAM), case.effects.counts()
            details = publication_interruption(case)
            assert (details["stage"], details["outcome"], details["attempts"], details["committed"]) == (
                "manifest_publication", "rolled_back", 3, False)
            assert details["retry_budget_exhausted"] and "LockNotAvailable" in details["error"]
            assert view["state"] == "VERIFYING" and "LockNotAvailable" in view["blocked_reason"]
            # A duplicate pipeline pass and one through a fresh bound service share the spent budget.
            observed_only(dsn, case, (case.public, fresh), attempts=3, exhausted=True, uncertain=False)
            assert len(case.graph.produced_events(case.run.id, kind=journal.INTERRUPTED)) == 1
            refused_without_candidate_evidence(case)
            assert (published(case), case.effects.counts()) == ([], NOTHING_DOWNSTREAM), case.effects.counts()
    finally:
        case.close()

    # Exhausted after a genuine publication: the owner's resume passes the candidate guard and meets
    # the pinned operation's workflow version instead, without a fresh budget or a publication.
    case = Candidate(service, root, payload, "manifest-exhausted-resumed")
    try:
        with case.effects.counting():
            detail = published_then_interrupted(case)
            [record] = published(case)
            assert_bound(case, record, detail)
            first, created = offer(case.public, case.public._mission_row(case.label))
            assert created and operation(case) is None
            baseline = case.effects.counts()
            assert baseline == NOTHING_DOWNSTREAM, baseline
            row, view, republished = resumed_into_exhaustion(dsn, case)
            assert republished == detail and view["state"] == "VERIFYING", view
            assert [node.id for node in published(case)] == [record.id] and case.effects.counts() == baseline
            [event] = case.graph.produced_events(case.run.id, kind=journal.INTERRUPTED)
            details = event.payload["recovery"]
            assert (details["stage"], details["outcome"], details["attempts"], details["committed"]) == (
                "manifest_publication", "rolled_back", 3, False)
            assert details["retry_budget_exhausted"] and "LockNotAvailable" in details["error"]
            # The pinned operation is the exhausted one, under the resume's new workflow version.
            used, error, uncertain, binding = operation(case)
            moved = case.public._mission_row(case.label)["workflow_version"]
            assert (used, uncertain, binding["workflow_version"], details["workflow_version"]) == (3, False, moved, moved)
            assert record.payload["publication"]["workflow_version"] < moved and row["workflow_version"] < moved
            # The resume withdrew the earlier card; its interruption raised the current one.
            assert responses(case.public, first) == ["withdrawn"]
            card = current_card(case)
            assert card.id != first.id and "changed-file manifest record" in card.payload["why_now"]
            observed_only(dsn, case, (case.public, fresh), attempts=3, exhausted=True, uncertain=False)
            resumed_after_interruption(case, "workflow_version")
            assert operation(case) == (used, error, uncertain, binding)
            assert len(case.graph.produced_events(case.run.id, kind=journal.RESUMED)) == 2
        assert [node.id for node in published(case)] == [record.id] and case.effects.counts() == baseline
    finally:
        case.close()

    # Committed before the acknowledgment was lost: the exact linked record is reused, never republished.
    case = Candidate(service, root, payload, "manifest-landed")
    try:
        lost = lost_commit(case.graph, committed=True)
        with case.effects.counting():
            view, detail = first_pass(case, lost)
            [record] = published(case)
            assert_bound(case, record, detail)
            committed = case.effects.counts()
            assert view["state"] == "WAITING" and committed == {
                "launches": 0, "verifications": 1, "reviews": 1, "deliveries": 1}, (view["state"], committed)
            assert case.graph.produced_events(case.run.id, kind=journal.INTERRUPTED) == []
            # Reobservation reads the committed result; nothing republishes or runs again.
            assert case.public.show(case.label)["state"] == "WAITING"
            assert [node.id for node in published(case)] == [record.id] and case.effects.counts() == committed
    finally:
        case.close()

    # An unresolved commit is only ever reobserved: by duplicates, a fresh service and the owner's resume.
    case = Candidate(service, root, payload, "manifest-uncertain")
    try:
        with case.effects.counting():
            view, detail = first_pass(case, lost_commit(case.graph, committed=False))
            details = publication_interruption(case)
            assert (details["outcome"], details["committed"], details["uncertain"], details["attempts"]) == (
                "uncertain", None, True, 1)
            # Two attempts remain and nothing is stored; neither authorizes another write.
            observed_only(dsn, case, (case.public, fresh), attempts=1, exhausted=False, uncertain=True)
            assert published(case) == [] and "could not confirm" in case.public.recovery_hint(case.label)["reason"]
            # Stored records under any other binding are not evidence of this publication.
            binding = operation(case)[3]
            for changes in ({"workflow_version": binding["workflow_version"] + 1}, {"epoch": -1},
                            {"authority": "fixture-other-authority"}, {"manifest_digest": "0" * 64},
                            {"head_commit": "0" * 40}, {"mission": "fixture-other-mission"}):
                with case.graph.transaction() as tx:
                    journal._event_write(case.run.id, MANIFEST, {**detail, "publication": {**binding, **changes}})(tx)
            observed_only(dsn, case, (fresh,), attempts=1, exhausted=False, uncertain=True)
            resumed_after_interruption(case, "workflow_version")
            # Under the changed binding even the exact original record cannot settle it.
            with case.graph.transaction() as tx:
                journal._event_write(case.run.id, MANIFEST, {**detail, "publication": binding})(tx)
            with Contention(dsn, fresh.graph, blocked=0) as contention:
                refused(ServiceError, "pipeline.journal_binding_changed", lambda: continuation(case, fresh))
            assert contention.attempts == 0 and len(published(case)) == 7 and operation(case)[3] == binding
            assert case.effects.counts() == NOTHING_DOWNSTREAM, case.effects.counts()
    finally:
        case.close()

    # Committed, but the acknowledgment and the immediate re-read were both lost: a continuation settles it.
    case = Candidate(service, root, payload, "manifest-settled")
    try:
        import psycopg
        read = case.graph.produced_events

        def unreadable(node_id, *, kind):
            if kind == MANIFEST and case.graph.database._transactions.current[2]:
                raise psycopg.OperationalError("fixture: manifest re-read lost")
            return read(node_id, kind=kind)
        with case.effects.counting():
            with patch.object(case.graph, "produced_events", side_effect=unreadable):
                view, detail = first_pass(case, lost_commit(case.graph, committed=True))
            details = publication_interruption(case)
            assert (details["outcome"], details["uncertain"], details["attempts"]) == ("uncertain", True, 1), details
            [record] = published(case)
            assert case.effects.counts() == NOTHING_DOWNSTREAM, case.effects.counts()
            # The same-binding continuation reuses the exact record without republishing; verification runs once.
            outcome = continuation(case, fresh)
            assert operation(case) is None and outcome.changed_manifest.digest == detail["manifest_digest"]
            assert [node.id for node in published(case)] == [record.id]
            assert case.effects.counts()["verifications"] == 1, case.effects.counts()
            # A duplicate publication from either service returns the same record without a transaction.
            for target in (fresh, case.public):
                with Contention(dsn, target.graph, blocked=0) as contention:
                    again = target._event(case.run.id, MANIFEST, detail)
                assert contention.attempts == 0 and [node.id for node in published(case)] == [record.id], again
            assert case.effects.counts()["verifications"] == 1, case.effects.counts()
    finally:
        case.close()

    # Missing, stale, invalid or revoked authority is refused before the first publication, without contention.
    for label, answer, revoke in UNAUTHORIZED:
        first_publication_refused(dsn, service, root, payload, label, answer, revoke)

    # A changed authority or candidate refuses the publication; nothing publishes or runs. With one
    # blocked attempt the retry's revalidation observes it; with none, the first attempt's own write
    # boundary does, inside the transaction that would otherwise have committed it.
    def reapproved(case):
        from agentos.mission import mission_digest
        [(_, decision)] = case.graph.neighbors(case.label, edge_type="decides", direction="in")
        answer = case.graph.put_node("Answer", {"choice": "approve", "workflow_mode": "guarded",
            "digest": mission_digest(case.body), "base_commit": case.body["repository"]["base_commit"]},
            {"creator": "fixture"})
        case.graph.put_edge(answer.id, decision.id, "answers")

    def moved(case):
        import subprocess
        worktree = Path(case.allocation.worktree_path)
        (worktree / "app.py").write_text((worktree / "app.py").read_text() + "# moved after publication\n")
        for argv in (["add", "-A"], ["-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                                     "commit", "-qm", "fixture moved candidate"]):
            subprocess.run(["git", *argv], cwd=worktree, check=True, capture_output=True)
    changes = (("manifest-reapproved", reapproved, "authority"), ("manifest-revoked-later", revoke_current, "authority"),
               ("manifest-moved", moved, "candidate"))
    for blocked, (label, change, field) in ((blocked, case) for blocked in (1, 0) for case in changes):
        label = f"{label}-{'retry' if blocked else 'boundary'}"
        case = Candidate(service, root, payload, label)
        try:
            contention = Contention(dsn, case.graph, blocked=blocked,
                                    change=lambda case=case, change=change: change(case))
            with case.effects.counting():
                try:
                    first_pass(case, contention)
                except ServiceError as exc:
                    assert (exc.code, exc.detail) == ("pipeline.journal_binding_changed", f"manifest:{field}"), exc
                else:
                    raise AssertionError(f"{label}: a stale manifest binding was published")
            if blocked:
                contention.assert_busy(1)
            else:
                # The only attempt reached its write and was refused there, so it rolled back.
                assert [type(exc) for exc in contention.errors] == [ServiceError], contention.errors
            assert contention.attempts == 1 and published(case) == [], label
            assert case.effects.counts() == NOTHING_DOWNSTREAM, case.effects.counts()
            assert case.graph.produced_events(case.run.id, kind=journal.INTERRUPTED) == []
            assert case.public._mission_row(case.label)["state"] == "VERIFYING"
            # The refused operation keeps its original binding: a continuation is refused unspent.
            pinned = operation(case)
            with Contention(dsn, case.graph, blocked=0) as again:
                refused(ServiceError, "pipeline.journal_binding_changed", lambda: continuation(case, case.public))
            assert again.attempts == 0 and operation(case) == pinned and published(case) == [], label
            assert case.effects.counts() == NOTHING_DOWNSTREAM, case.effects.counts()
        finally:
            case.close()


def foreign_workspace_cases(admin, database, scope, root, case, card):
    """A genuinely different workspace neither reads nor changes this one; its own work still succeeds."""
    import psycopg
    foreign_scope, foreign_reader, foreign_project, _ = scoped_identity(admin, "pipeline choices foreign workspace")
    assert foreign_scope.workspace != scope.workspace and foreign_project != case.graph.project
    catalog = IdentityAdmin(admin)
    foreign_host = catalog.host(foreign_scope.workspace, "foreign")
    state = root / "foreign"
    state.mkdir()
    graph, before = case.graph, case.effects.counts()
    token = graph.mutation_token()
    with mission_services(database, foreign_scope, foreign_reader, foreign_project, foreign_host, state) as (foreign, _):
        # Same identifiers, other workspace: nothing is disclosed and nothing resolves.
        for node_id in (case.run.id, card.id, case.label):
            assert foreign.graph.get(node_id) is None, node_id
        assert foreign._maybe_mission_row(case.label) is None
        with case.effects.counting():
            refused(ServiceError, "mission.not_found", lambda: foreign.retry_pipeline(case.label))
            refused(ServiceError, "mission.not_found", lambda: foreign.retry_delivery(case.label))
            refused(ServiceError, "mission.not_found", lambda: foreign.cancel(case.label))
            refused(GraphError, "graph.node_not_found", lambda: answer(foreign, card, "resume"))
        # Crossing the boundary with either identity is refused by the store itself.
        crossings = (("foreign principal", Scope(foreign_scope.workspace, foreign_scope.principal), graph.project,
                      "storage.project_forbidden"),
                     ("owner in foreign workspace", Scope(foreign_scope.workspace, scope.principal), graph.project,
                      "storage.principal_unavailable"),
                     ("foreign principal here", Scope(scope.workspace, foreign_scope.principal), graph.project,
                      "storage.principal_unavailable"))
        for label, crossing, project, code in crossings:
            target = ProjectGraph(database, crossing, project)
            refused(psycopg.errors.InsufficientPrivilege, code, lambda: target.get(case.run.id))
            refused(psycopg.errors.InsufficientPrivilege, code, lambda: journal.journal_write(
                target, journal._event_write(case.run.id, SELECTED, {"crossing": label}),
                stage="verification_selection", key=f"crossing:{label}"))
            brokered = Brokered(target, f"crossing-{label}")
            refused(psycopg.errors.InsufficientPrivilege, code, brokered.execute)
            assert brokered.provider.calls == 0
        assert graph.mutation_token() == token
        assert case.effects.counts() == before
        # Authorized control: the foreign owner's own record and effect succeed inside its workspace.
        mine = Brokered(foreign.graph, "foreign-owner")
        receipt = mine.execute()
        assert receipt.ok and mine.provider.calls == 1 and mine.statuses() == ["intent", "success"]
        node = foreign.graph.put_node("Event", {"kind": "fixture.foreign_owned"}, {"creator": "fixture"})
        assert foreign.graph.get(node.id) is not None and graph.get(node.id) is None
        assert graph.mutation_token() == token
    # The owning workspace still reads its own committed result.
    assert case.public.show(case.label)["state"] == "RECOVERY_REQUIRED"
    assert len(graph.neighbors(card.id, edge_type="answers", direction="in")) == 1


def response_cases(service):
    """An action committed before its response failed is reported, re-read and never repeated."""
    spec_ready(service, "response-cancel")
    before = service._mission_row("response-cancel")["workflow_version"]
    with projection_lost(service):
        response = service.cancel("response-cancel")
    details = response["response_interrupted"]
    assert (response["state"], details["committed"], details["action"]) == ("CANCELLED", True, "cancel"), response
    assert "projection lost" in details["error"] and details["restart_observed"] is False
    assert service.show("response-cancel")["state"] == "CANCELLED"
    refused(ServiceError, "cancel.state_invalid", lambda: service.cancel("response-cancel"))
    after = service._mission_row("response-cancel")
    assert (after["state"], after["workflow_version"]) == ("CANCELLED", before + 1)

    decision, digest = spec_ready(service, "response-approve")
    approve = dict(mission_id="response-approve", digest=digest, base_commit="a" * 40,
                   override_preflight=True, preflight_override_reason="fixture override")
    with patch("agentos.service.obligation_contract_problems", return_value=[]):
        with projection_lost(service):
            response = service.approve(**approve)
        assert response["state"] == "APPROVED" and response["response_interrupted"]["committed"], response
        assert response["response_interrupted"]["action"] == "approve"
        assert service.show("response-approve")["state"] == "APPROVED"
        refused(ServiceError, "approve.state_invalid", lambda: service.approve(**approve))
    answers = [node for _, node in service.graph.neighbors(decision.id, edge_type="answers", direction="in")]
    assert [node.payload["choice"] for node in answers] == ["approve"]
    assert service._mission_row("response-approve")["state"] == "APPROVED"

    # The response helper itself: a committed record is re-read once, and the response says so.
    case = Pipeline(service, "response-helper")
    with lost_commit(service.graph, committed=True):
        response = journal.respond(service, case.label, "start", record=lambda: service._event(
            case.run.id, "run.started", {"host": "local"}))
    details = response["response_interrupted"]
    assert (response["mission_id"], details["action"], details["committed"]) == (case.label, "start", True)
    assert "must not be repeated" in details["next_action"] and "connection lost" in details["error"]
    assert len(case.events("run.started")) == 1  # Re-observation finds the committed record once.


def interrupted_card(service, label):
    """A real uncertain interruption and the owner choice it offers."""
    case = Pipeline(service, label)
    with lost_commit(service.graph, committed=False):
        case.verify()
    [card] = case.cards()
    return case, card


def responses(service, card):
    return [node.payload.get("choice") for _, node in service.graph.neighbors(card.id, edge_type="answers", direction="in")]


def unresumed(case, card):
    """The card was never answered by a resume, and nothing downstream ran or resumed."""
    assert case.effects.counts() == NOTHING_DOWNSTREAM, case.effects.counts()
    assert case.graph.produced_events(case.run.id, kind=journal.RESUMED) == []
    return responses(case.public, card)


def resume_refusals(service, reading, revoked, successor, root, payload):
    """Real candidate guards and service operations refuse invalid continuations."""
    import psycopg
    for reason in ("candidate", "authority", "moved", "cancelled", "superseded"):
        case = Candidate(service, root, payload, f"resume-{reason}")
        try:
            card = case.interrupt(reviewed=reason in ("candidate", "authority"))
            effects, reviews = case.effects.counts(), [node.id for node in case.reviews()]
            current = lambda: case.public._mission_row(case.label)
            assert case.public._pipeline_candidate_matches(current())
            before = case.graph.mutation_token()
            with case.effects.counting():
                refused(psycopg.errors.InsufficientPrivilege, "storage.project_forbidden",
                        lambda: answer(reading, card, "resume"))
                refused(psycopg.errors.InsufficientPrivilege, "storage.principal_unavailable",
                        lambda: answer(revoked, card, "resume"))
                assert case.graph.mutation_token() == before and responses(case.public, card) == []
                if reason == "candidate":
                    with (Path(case.allocation.worktree_path) / "app.py").open("a") as stream:
                        stream.write("# candidate moved after the card\n")
                    refused(StorageError, "storage.pipeline_restart_candidate_changed",
                            lambda: answer(case.public, card, "resume"))
                    assert responses(case.public, card) == [] and case.graph.mutation_token() == before
                elif reason == "authority":
                    revoke_current(case)
                    refused(ServiceError, "pipeline.manifest_publication_refused",
                            lambda: answer(case.public, card, "resume"))
                    assert responses(case.public, card) == ["resume"]
                else:
                    if reason == "moved":
                        case.public._command(case.label, "VERIFYING", trigger="retry_pipeline",
                                             cursor=case.public._cursor(case.label))
                    else:
                        with case.graph.transaction() as tx:
                            tx.apply_workflow(ObservedEvent(mission_id=case.label, to_state="FAILED",
                                trigger="verification_failed", expected_version=current()["workflow_version"],
                                run_id=case.run.id))
                        if reason == "cancelled":
                            case.public.cancel(case.label, reason="fixture owner cancelled the failed attempt")
                        else:
                            case.public.cancel(case.label, superseded_by=successor,
                                               reason={"tag": "other", "note": "fixture successor"})
                    refused(ServiceError, "decision.already_answered", lambda: answer(case.public, card, "resume"))
                    assert responses(case.public, card) == ["withdrawn"], responses(case.public, card)
                    assert current()["state"] == ("VERIFYING" if reason == "moved" else "CANCELLED")
            assert case.effects.counts() == effects, case.effects.counts()
            assert len(published(case)) == 1 and [node.id for node in case.reviews()] == reviews and not case.ready()
        finally:
            case.close()


def prepare_manifest(case):
    """Stop at the explicit publication boundary after real candidate preparation."""
    @contextmanager
    def stop():
        raise _Abort
        yield
    with at_publication(stop()) as details:
        rejected(_Abort, lambda: case.public.poll(mission_id=case.label))
    assert len(details) == 1 and published(case) == [] and operation(case) is None
    return details[0]


def published_then_interrupted(case):
    """The real first pass publishes its manifest, then dies in verification; returns what it published."""
    from agentos.candidate_pipeline import CandidatePipeline
    with patch.object(CandidatePipeline, "_run_impacted_verification",
                      side_effect=RuntimeError("fixture pipeline interruption")), \
            at_publication(nullcontext()) as detail:
        rejected(RuntimeError, lambda: case.public.poll(mission_id=case.label))
    assert len(detail) == 1 and case.public._mission_row(case.label)["state"] == "VERIFYING"
    return detail[0]


def concurrent_manifest(service, root, payload):
    """Both native callers observe absence before either can acquire the write lock."""
    from threading import Barrier, local
    from uuid import UUID
    case = Candidate(service, root, payload, "manifest-concurrent")
    try:
        detail = prepare_manifest(case)
        barrier, thread = Barrier(2, timeout=10), local()
        read = case.graph.produced_events

        def observed(node_id, *, kind):
            rows = read(node_id, kind=kind)
            if node_id == case.run.id and kind == MANIFEST and not getattr(thread, "observed", False):
                thread.observed = True
                assert rows == []
                barrier.wait()
            return rows

        with patch.object(case.graph, "produced_events", observed), ThreadPoolExecutor(max_workers=2) as pool:
            records = list(pool.map(lambda _: journal.publish_manifest(case.public, case.run.id, detail), range(2)))
        [record] = published(case)
        assert [node.id for node in records] == [record.id, record.id]
        assert len([edge for edge, node in case.graph.neighbors(case.run.id, edge_type="produced", direction="out")
                    if node.id == record.id]) == 1
        assert isinstance(case.graph.scope.workspace, UUID) and isinstance(case.graph.project, UUID)
        assert record.payload["publication"]["scope"] == [str(case.graph.scope.workspace), str(case.graph.project)]
        assert journal.publish_manifest(case.public, case.run.id, detail).id == record.id
        assert case.effects.counts() == NOTHING_DOWNSTREAM
    finally:
        case.close()


def epoch_manifest_cases(database, service, scope, project, root, payload):
    """An ordinary ProjectGraph must not accept a record using its stale cached epoch."""
    import psycopg
    from contextlib import ExitStack
    with ExitStack() as cleanup:
        duplicate = Candidate(service, root, payload, "manifest-epoch-duplicate")
        cleanup.callback(duplicate.close)
        uncertain = Candidate(service, root, payload, "manifest-epoch-uncertain")
        cleanup.callback(uncertain.close)
        detail = prepare_manifest(duplicate)
        pending = prepare_manifest(uncertain)
        record = journal.publish_manifest(duplicate.public, duplicate.run.id, detail)
        assert journal.publish_manifest(duplicate.public, duplicate.run.id, detail).id == record.id
        cached = service.registry.epoch
        assert type(duplicate.graph) is ProjectGraph and type(duplicate.graph.database) is Database
        transaction = uncertain.graph.transaction

        @contextmanager
        def fenced_commit():
            with transaction() as tx:
                yield tx
            recovery.fence_project(database, scope, project, reason="fixture lost commit then database epoch advanced")
            raise psycopg.OperationalError("fixture: acknowledgment lost after epoch advanced")

        with patch.object(uncertain.graph, "transaction", fenced_commit):
            refused(journal.JournalWriteInterrupted, "pipeline.journal_write_interrupted",
                    lambda: journal.publish_manifest(uncertain.public, uncertain.run.id, pending))
        [committed] = published(uncertain)
        assert operation(uncertain)[2] is True
        before, pinned = service.graph.mutation_token(), operation(uncertain)
        for case, observation, expected in ((duplicate, detail, record), (uncertain, pending, committed)):
            assert case.public.registry.epoch == cached
            with case.effects.counting():
                kind = journal.JournalWriteInterrupted if case is uncertain else StorageError
                code = "pipeline.journal_write_interrupted" if case is uncertain else "storage.pipeline_choice_worker_fenced"
                refused(kind, code, lambda: journal.publish_manifest(case.public, case.run.id, observation))
                refused(kind, code, lambda: continuation(case, case.public))
            assert [node.id for node in published(case)] == [expected.id]
            assert case.effects.counts() == NOTHING_DOWNSTREAM and service.graph.mutation_token() == before
        assert operation(uncertain) == pinned and service.registry.epoch == cached


def fenced_cases(dsn, database, service, scope, project, root, payload):
    """A stale worker epoch neither retries its journal write nor resumes a valid candidate."""
    from agentos.storage.startup_reconcile import epoch_graph
    case = Candidate(service, root, payload, "fenced-resume")
    try:
        card = case.interrupt(reviewed=True)
        effects = case.effects.counts()
        assert case.public._pipeline_candidate_matches(case.public._mission_row(case.label))
        stale = Pipeline(service, "fenced-selection")
        bound = bound_service(service, service._native_reconcile.__self__, epoch_graph(service), executor=service.executor)
        try:
            epoch_manifest_cases(database, service, scope, project, root, payload)
            write = journal._event_write(stale.run.id, SELECTED, stale.DETAIL)
            with Contention(dsn, bound.graph, blocked=0) as contention:
                refused(StorageError, "storage.startup_worker_fenced", lambda: stale.verify(bound))
                assert contention.attempts == 0 and (stale.verifications, stale.later) == (1, 0)
                refused(StorageError, "storage.startup_worker_fenced", lambda: journal.journal_write(
                    bound.graph, write, stage="verification_selection", key=f"fenced:{stale.run.id}"))
            assert contention.attempts == 1 and [str(exc) for exc in contention.errors] == ["storage.startup_worker_fenced"]
            assert (stale.events(SELECTED), stale.cards(), stale.events(journal.INTERRUPTED)) == ([], [], [])
        finally:
            close_bound_service(bound)
        with case.effects.counting():
            refused(StorageError, "storage.startup_worker_fenced", lambda: answer(case.public, card, "resume"))
        assert case.effects.counts() == effects and responses(case.public, card) == []
    finally:
        case.close()


def journal_cases(dsn, admin, database, scope, reader, project, private, host, root):
    """Interrupted journal writes in their own disposable project, apart from the legacy world."""
    catalog = IdentityAdmin(admin)
    catalog.bind_checkout(scope.workspace, host, f"/fixture/{private}", private)
    catalog.membership(scope.workspace, private, reader, "reader")
    person = catalog.person(scope.workspace, "journal fixture")
    revocable = catalog.principal(scope.workspace, person, provider="fixture", subject="revocable")
    outsider = catalog.principal(scope.workspace, person, provider="fixture", subject="outsider")
    catalog.membership(scope.workspace, private, revocable, "writer")
    catalog.membership(scope.workspace, project, outsider, "writer")
    state = root / "journal"
    state.mkdir()
    with mission_services(database, scope, reader, private, host, state) as (service, reading), \
            mission_services(database, scope, reader, private, host, state) as (fresh, _), \
            mission_services(database, Scope(scope.workspace, revocable), reader, private, host, state) as (revoked, _), \
            patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY), \
            patch.object(ProcessHandle, "outcome", return_value={"status": "succeeded"}):
        # A real disposable Git repository and planned, approved mission payload.
        payload = exercise_approval(service, reading, state, admin=admin)
        broker_cases(dsn, service.graph, fresh.graph)
        exhausted = selection_cases(dsn, service)
        duplicate_selection(dsn, exhausted, fresh)
        review_cases(dsn, service, fresh)
        manifest_cases(dsn, service, fresh, state, payload)
        concurrent_manifest(service, state, payload)
        successor = create(service, "journal-successor")["mission_id"]
        binding_cases(dsn, service, successor)
        response_cases(service)
        start_case(service, state, payload)
        resumed, review, card = guarded_resume_case(service, state, payload)
        try:
            mismatched_stored_review(resumed, review)
            invalid_returned_review(service, state, payload)
            foreign_workspace_cases(admin, database, scope, state, resumed, card)
        finally:
            resumed.close()
        catalog.revoke(scope.workspace, revocable)
        scope_cases(dsn, service.graph, [
            ("reader", reading.graph, "storage.project_forbidden"),
            ("revoked", revoked.graph, "storage.principal_unavailable"),
            ("outsider", ProjectGraph(database, Scope(scope.workspace, outsider), private), "storage.project_forbidden")])
        resume_refusals(service, reading, revoked, successor, state, payload)
        fenced_cases(dsn, database, service, scope, private, state, payload)
    return {"journal_contention_retries_then_effects_once": True, "intent_before_external_effect": True,
            "exhausted_budget_never_refills": True, "selection_and_review_saved_once": True,
            "manifest_published_once_before_verification": True,
            "manifest_first_publication_requires_authority": True,
            "manifest_continuations_keep_original_bindings_and_observe_uncertainty": True,
            "committed_responses_reobserved_not_repeated": True, "uncertain_commits_reobserved": True,
            "stale_bindings_scope_revocation_and_epoch_refused": True,
            "cancellation_and_supersession_prevent_resume": True,
            "real_start_and_guarded_resume_responses_not_repeated": True,
            "invalid_returned_and_mismatched_stored_reviews_never_deliver": True,
            "foreign_workspace_neither_discloses_nor_mutates": True}


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix="aos-pipeline-choices-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, "pipeline choices")
        catalog = IdentityAdmin(admin)
        host, other = catalog.host(scope.workspace, "first"), catalog.host(scope.workspace, "other")
        catalog.bind_checkout(scope.workspace, host, f"/fixture/{project}", project)
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with mission_services(database, scope, reader, project, host, root) as (service, reading), \
                    mission_services(database, scope, reader, project, other, root) as (alternate, _), \
                    patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY), \
                    patch.object(ProcessHandle, "outcome", return_value={"status": "succeeded"}), \
                    patch.object(MissionService, "_record_decision_memory"), \
                    patch.object(MissionService, "show", lambda bound, mission_id: bound._mission_row(mission_id)):
                choices(service, reading, alternate)
                withdrawal_race(service, reading)
                defer_after_claim(service)
                card, row = resume_and_unknown(service)
                blobs = BlobStore(root / "bodies")
                with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, _):
                    restored_db = Database(make_conninfo(restored.info.dsn, user="aos_runtime"))
                    try:
                        recovery.fence_project(restored_db, scope, project, reason="fixture restore")
                        with mission_services(restored_db, scope, reader, project, host, root) as (fresh, _):
                            rejected(StorageError, lambda: answer(fresh, card, "abandon"))
                            renewed, created = offer(fresh, fresh._mission_row(row["mission_id"]))
                            assert created and renewed.id != card.id
                            assert fresh.graph.neighbors(card.id, edge_type="answers", direction="in")
                            with patch.object(startup_reconcile, "load_recorded_identity", side_effect=AssertionError("restore abandon read PID")):
                                rejected(StorageError, lambda: answer(fresh, renewed, "resume"))
                                assert not fresh.graph.neighbors(renewed.id, edge_type="answers", direction="in")
                                assert answer(fresh, renewed, "abandon")["state"] == "FAILED"
                    finally:
                        restored_db.close()
                row = create(service, "owner-mid-fence")
                card, _ = offer(service, row)
                def retry(bound, mission_id, **kwargs):
                    recovery.fence_project(database, scope, project, reason="fixture owner callback fence")
                    bound.graph.put_node("Event", {"kind": "must-not-write"}, {"creator": "fixture"})
                with patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), patch.object(MissionService, "retry_pipeline", retry):
                    rejected(StorageError, lambda: answer(service, card, "resume"))
                rejected(StorageError, lambda: offer(service, row))
            interrupted_writes = journal_cases(dsn, admin, database, scope, reader, project, private, host, root)
            return {"atomic_offer_answer_and_workflow": True, "concurrent_owner_resume_once": True,
                "stale_card_retirement_is_atomic_with_owner_answers": True,
                "defer_survives_startup": True, "abandon_has_no_process_effect": True,
                "unknown_outcome_cannot_be_overridden": True, "restore_and_mid_callback_fencing": True,
                **interrupted_writes, "providers_invoked": False, "production_connected": False}
        finally:
            database.close()


if __name__ == "__main__":
    proof_cli(prove, __doc__)
