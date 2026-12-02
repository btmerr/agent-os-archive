"""Socket-free proofs for recovery at interrupted pipeline journal writes.

Every scenario injects a real failure at a real boundary: a competing
PostgreSQL session holding the workspace commit-order lock (a rolled-back,
retry-eligible write), a commit whose acknowledgment is lost after or instead
of committing (an uncertain outcome), or a response projection that fails
after a committed action. Effect counters prove which external callbacks ran.
The fixtures build their world only through public service, broker and graph
APIs on a disposable PostgreSQL project. The classes named Sqlite* pin cases
the native store cannot express; each says why.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext, redirect_stderr
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time
import types
import unittest
from unittest import mock

from agentos import candidate_pipeline, remote_poll
from agentos.access_broker import (
    CREATE_GITHUB_DRAFT, AccessBroker, AccessGrant, AccessRequest, Observation,
)
from agentos.errors import ServiceError
from agentos.graph import Graph
from agentos.runner.worktrees import WorktreeAllocation
from agentos.server import Driver
from agentos.service import MissionService, mission_digest
from agentos.usage import parse_timestamp
from agentos.storage import pipeline_choice_service as recovery
from agentos.storage.pipeline_restart import advance_live, advancing
from agentos.storage.database import StorageError, _commit_order_wait, commit_order_busy
from tests.factories import NativeGraphCase, make_service
from tests.native_case import NativeCase, refuse_sqlite_graph

NOW = datetime(2026, 10, 2, 12, 0, tzinfo=timezone.utc)
SELECTED = "verification.test_impact_selected"


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


# The SQLite fault helpers below serve tests.test_changed_manifest's SQLite
# publication cases, which import them.
class Contention:
    """A competing connection holds the journal write lock for ``blocked`` attempts."""

    def __init__(self, graph: Graph, *, blocked: int) -> None:
        self.graph, self.blocked, self.attempts = graph, blocked, 0
        self.other = sqlite3.connect(graph.db_path, isolation_level=None, timeout=0)

    def __enter__(self) -> "Contention":
        self.graph._conn.execute("PRAGMA busy_timeout=5")
        self.other.execute("BEGIN IMMEDIATE")
        original = self.graph.transaction

        @contextmanager
        def transaction():
            self.attempts += 1
            if self.attempts > self.blocked and self.other.in_transaction:
                self.other.rollback()
            with original() as tx:
                yield tx
        self.graph.transaction = transaction
        return self

    def __exit__(self, *exc) -> None:
        if self.other.in_transaction:
            self.other.rollback()
        self.other.close()
        del self.graph.transaction
        self.graph._conn.execute("PRAGMA busy_timeout=5000")


class Interleaved(Contention):
    """Contention whose competitor commits ``change`` during the first attempt."""

    def __init__(self, graph: Graph, *, blocked: int, change) -> None:
        super().__init__(graph, blocked=blocked)
        self.change = change

    def __enter__(self) -> "Interleaved":
        super().__enter__()
        contended = self.graph.transaction

        @contextmanager
        def transaction():
            if self.change is not None:
                change, self.change = self.change, None
                del self.graph.transaction
                self.other.rollback()
                try:
                    change()
                finally:
                    self.other.execute("BEGIN IMMEDIATE")
                    self.graph.transaction = transaction
            with contended() as tx:
                yield tx
        self.graph.transaction = transaction
        return self


class _FaultyCommit:
    def __init__(self, real: sqlite3.Connection, committed: bool) -> None:
        self.real, self.committed, self.armed = real, committed, True

    def commit(self) -> None:
        if not self.armed:
            return self.real.commit()
        self.armed = False
        (self.real.commit if self.committed else self.real.rollback)()
        raise sqlite3.OperationalError("disk I/O error during commit")

    def __getattr__(self, name):
        return getattr(self.real, name)

    def __enter__(self):
        return self.real.__enter__()

    def __exit__(self, *exc):
        return self.real.__exit__(*exc)


@contextmanager
def commit_fault(graph: Graph, *, committed: bool):
    """The next transaction commit fails; the write did or did not land."""
    real = graph._conn
    graph._conn = _FaultyCommit(real, committed)
    try:
        yield
    finally:
        graph._conn = real


class Provider:
    """Counts external mutations and observations; refuses before intent."""

    def __init__(self, graph: Graph) -> None:
        self.graph, self.calls, self.observations, self.record = graph, 0, 0, None

    def mutate(self):
        self.calls += 1
        if not [node for node in self.graph.nodes_of_type("Receipt", limit=50)
                if node.payload.get("access_status") == "intent"]:
            raise AssertionError("provider reached before durable intent")
        self.record = {
            "number": 7, "url": "https://github.test/acme/private/pull/7",
            "repository": "acme/private", "base_branch": "main",
            "head_branch": "agentos/run-1", "head_commit": "b" * 40, "is_draft": True,
        }
        return self.record

    def observe(self):
        self.observations += 1
        return (Observation.ABSENT, None) if self.record is None else (Observation.FOUND, self.record)


def busy():
    """A real commit-order lock timeout, marked the way the native journal marks it."""
    from psycopg.errors import LockNotAvailable
    try:
        with _commit_order_wait():
            raise LockNotAvailable("canceling statement due to lock timeout")
    except LockNotAvailable as exc:
        return exc


class Fixture(NativeGraphCase):
    """A disposable PostgreSQL project with the journal retry budgets reset.

    A competing session holds the workspace commit-order lock in place of the
    SQLite write lock, and a lost commit acknowledgment replaces the faulty
    SQLite commit (tools/postgres_pipeline_choices_proof.py owns both)."""

    LOCKED = "LockNotAvailable"
    LOST = "connection lost awaiting the commit acknowledgment"

    def setUp(self) -> None:
        super().setUp()
        # Budgets are process-wide by operation identity; fixtures reuse identities.
        self.addCleanup(recovery._attempts.clear)
        self.addCleanup(recovery._unrecorded.clear)
        recovery._attempts.clear()

    def receipts(self):
        return [node.payload["access_status"] for node in self.graph.nodes_of_type("Receipt", limit=100)]

    def drive(self, mission_id, state, *, run_id):
        """Bring a new Build to ``state`` through the workflow store; each step
        is a command or an observation as its trigger requires."""
        from agentos.workflow import COMMAND, ObservedEvent, WorkflowCommand, trigger_kind
        for to_state, trigger in STEPS[state]:
            version = self.workflow.get(self.graph.scope, self.graph.project, mission_id)["version"]
            request = WorkflowCommand if trigger_kind(trigger) == COMMAND else ObservedEvent
            self.workflow.apply(self.graph.scope, self.graph.project, request(
                mission_id=mission_id, to_state=to_state, trigger=trigger, expected_version=version,
                run_id=run_id), key=f"{mission_id}:{version}")

    def contention(self, *, blocked, change=None):
        from tools.postgres_pipeline_choices_proof import Contention as CommitOrderContention
        return CommitOrderContention(self.dsn, self.graph, blocked=blocked, change=change)

    def commit_fault(self, *, committed):
        from tools.postgres_pipeline_choices_proof import lost_commit
        return lost_commit(self.graph, committed=committed)

    @contextmanager
    def commit_lost_at(self, attempt):
        """The ``attempt``-th transaction rolls back and its commit acknowledgment
        is lost; earlier attempts (rolled back by contention or by their own
        body) and later ones run unchanged."""
        import psycopg
        patched = "transaction" in vars(self.graph)
        inner, calls = self.graph.transaction, []

        class Abort(Exception):
            pass

        @contextmanager
        def transaction():
            calls.append(1)
            if len(calls) != attempt:
                with inner() as tx:
                    yield tx
                return
            try:
                with inner() as tx:
                    yield tx
                    raise Abort
            except Abort:
                pass
            raise psycopg.OperationalError("fixture: connection lost awaiting the commit acknowledgment")
        self.graph.transaction = transaction
        try:
            yield
        finally:
            if patched:
                self.graph.transaction = inner
            else:
                del self.graph.transaction


class BrokerFixture(Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.broker = AccessBroker(self.graph, clock=lambda: NOW)
        self.provider = Provider(self.graph)
        self.approval = None

    def grant(self, minutes=5, **changes):
        values = {
            "workspace": "/workspace/private", "repository": "acme/private",
            "mission_id": "mission-1", "run_id": "run-1", "principal": "agentos",
            "operation": CREATE_GITHUB_DRAFT,
            "target": {"repository": "acme/private", "base_branch": "main", "base_commit": "a" * 40,
                       "head_branch": "agentos/run-1", "head_commit": "b" * 40, "is_draft": True},
            "reviewed_candidate_digest": "review-digest-1",
            "destination": {"provider": "github", "repository": "acme/private",
                            "base_branch": "main", "head_branch": "agentos/run-1"},
            "expires_at": (NOW + timedelta(minutes=minutes)).isoformat(),
            "use_limit": 1, "approving_answer_id": "answer-1",
        }
        values.update(changes)
        return AccessGrant.derive(**values)

    def execute(self, grant, **request_changes):
        values = {key: getattr(grant, key) for key in (
            "workspace", "repository", "mission_id", "run_id", "principal", "operation",
            "target", "reviewed_candidate_digest", "destination", "approving_answer_id")}
        values.update(request_changes)
        return self.broker.execute(
            grant=grant, request=AccessRequest(**values), approval_check=lambda unused: self.approval,
            mutate=self.provider.mutate, observe=self.provider.observe)


class BrokerIntentRecoveryTest(BrokerFixture):
    def test_rolled_back_intent_retries_then_mutates_once(self):
        grant = self.grant()
        with self.contention(blocked=1) as contention:
            receipt = self.execute(grant)
        self.assertTrue(receipt.ok)
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(contention.attempts, 3)  # intent twice, then the success receipt
        self.assertEqual(sorted(self.receipts()), ["intent", "success"])

    def test_exhausted_intent_never_mutates_and_duplicates_do_not_refill(self):
        grant = self.grant()
        with self.contention(blocked=10) as contention:
            first = self.execute(grant)
            self.assertEqual(contention.attempts, 3)
        self.assertEqual((first.status, first.code), ("interrupted", "access.intent_not_recorded"))
        self.assertEqual(first.recovery["attempts"], 3)
        self.assertTrue(first.recovery["retry_budget_exhausted"])
        self.assertIn(self.LOCKED, first.recovery["error"])
        self.assertEqual((self.provider.calls, self.receipts()), (0, []))
        with self.contention(blocked=0) as contention:
            duplicate = self.execute(grant)
        self.assertEqual(contention.attempts, 0)
        self.assertEqual(duplicate.code, "access.intent_not_recorded")
        self.assertEqual((self.provider.calls, self.receipts()), (0, []))
        # A freshly derived authorization is a new operation: intent first, one mutation.
        continued = self.execute(self.grant(minutes=6))
        self.assertTrue(continued.ok)
        self.assertEqual(self.provider.calls, 1)

    def test_authority_revoked_between_attempts_stops_without_effect(self):
        revoke = lambda: setattr(self, "approval", "access.approval_revoked")  # noqa: E731
        with self.contention(blocked=1, change=revoke) as contention:
            receipt = self.execute(self.grant())
        self.assertEqual(contention.attempts, 1)
        self.assertEqual((receipt.status, receipt.code), ("refused", "access.approval_revoked"))
        self.assertEqual((self.provider.calls, self.receipts()), (0, []))

    def test_changed_candidate_binding_is_refused_before_any_write(self):
        receipt = self.execute(self.grant(), reviewed_candidate_digest="other")
        self.assertEqual(receipt.code, "access.reviewed_candidate_stale")
        self.assertEqual((self.provider.calls, self.receipts()), (0, []))

    def test_uncertain_intent_commit_never_mutates_and_continuation_only_observes(self):
        grant = self.grant()
        with self.commit_fault(committed=False):
            first = self.execute(grant)
        self.assertEqual((first.status, first.code), ("interrupted", "access.intent_commit_uncertain"))
        self.assertTrue(first.recovery["uncertain"])
        self.assertEqual(self.provider.calls, 0)
        # Attempts remain and no intent is visible, yet neither authorizes another write.
        for broker in (self.broker, AccessBroker(self.graph, clock=lambda: NOW)):
            self.broker = broker
            with self.contention(blocked=0) as contention:
                second = self.execute(grant)
            self.assertEqual(contention.attempts, 0)
            self.assertEqual((second.status, second.code), ("interrupted", "access.intent_commit_uncertain"))
            self.assertEqual((second.recovery["uncertain"], second.recovery["attempts"],
                              second.recovery["retry_budget_exhausted"]), (True, 1, False))
        self.assertEqual((self.provider.calls, self.receipts()), (0, []))

    def test_uncertain_intent_that_committed_is_reused_not_rewritten(self):
        grant = self.grant()
        with self.commit_fault(committed=True):
            receipt = self.execute(grant)
        self.assertTrue(receipt.ok)
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(sorted(self.receipts()), ["intent", "success"])

    def test_unrecorded_result_stays_unresolved_and_continuation_only_observes(self):
        grant = self.grant()
        original = self.provider.mutate

        def mutate_then_fault():
            value = original()
            self._fault = self.commit_fault(committed=False)
            self._fault.__enter__()
            return value
        self.provider.mutate = mutate_then_fault
        first = self.execute(grant)
        self._fault.__exit__(None, None, None)
        self.assertEqual((first.status, first.code), ("unresolved", "access.result_not_recorded"))
        self.assertEqual(first.result["number"], 7)
        self.assertEqual(self.receipts(), ["intent"])  # no receipt does not mean no effect
        self.provider.mutate = original
        # The provider is observed, never called again; the uncertain receipt is not rewritten.
        with self.contention(blocked=0) as contention:
            second = self.execute(grant)
        self.assertEqual(contention.attempts, 0)
        self.assertEqual((second.status, second.code), ("unresolved", "access.result_not_recorded"))
        self.assertEqual((second.result["number"], second.recovery["uncertain"]), (7, True))
        self.assertEqual((self.provider.calls, self.provider.observations, self.receipts()), (1, 1, ["intent"]))

    def test_unchanged_success_keeps_its_receipts_and_single_effect(self):
        first = self.execute(self.grant())
        second = self.execute(self.grant())
        self.assertTrue(first.ok and second.ok)
        self.assertEqual(self.provider.calls, 1)
        self.assertIsNone(first.recovery)
        self.assertEqual(sorted(self.receipts()), ["intent", "success"])


_ABSENT = object()
_PSYCOPG_MODULES = ("psycopg", "psycopg.errors")


@contextmanager
def psycopg_errors_fixture():
    """Install test-local ``psycopg.errors`` types for the real commit-order wait.

    The installed modules replace whatever is present, so the scenario is the
    same with or without psycopg; the prior module state is restored on exit,
    whether the body succeeds or fails.
    """
    prior = {name: sys.modules.get(name, _ABSENT) for name in _PSYCOPG_MODULES}
    errors = types.ModuleType("psycopg.errors")
    for name in ("LockNotAvailable", "QueryCanceled", "TransactionTimeout"):
        setattr(errors, name, type(name, (Exception,), {"__module__": "psycopg.errors"}))
    package = types.ModuleType("psycopg")
    package.__path__ = []
    package.errors = errors
    sys.modules.update({"psycopg": package, "psycopg.errors": errors})
    try:
        yield errors
    finally:
        for name, module in prior.items():
            if module is _ABSENT:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


class JournalClassificationTest(Fixture):
    def test_commit_order_lock_timeout_is_a_retryable_rollback(self):
        before = {name: sys.modules.get(name, _ABSENT) for name in _PSYCOPG_MODULES}
        attempts, raised = [], []
        with psycopg_errors_fixture() as errors:
            def write(tx):
                attempts.append(1)
                if len(attempts) < 3:
                    injected = errors.LockNotAvailable("canceling statement due to lock timeout")
                    try:
                        with _commit_order_wait():
                            raise injected
                    except errors.LockNotAvailable as propagated:
                        raised.append((injected, propagated))
                        raise
                return tx.put_node("Event", {"kind": "x"}, {"creator": "test"})
            node = recovery.journal_write(self.graph, write, stage="test", key="classify:busy")
        self.assertEqual((len(attempts), node.payload["kind"]), (3, "x"))
        self.assertEqual(len(raised), 2)
        for injected, propagated in raised:
            self.assertIs(propagated, injected)
            self.assertIs(injected.agentos_commit_order_busy, True)
            self.assertTrue(commit_order_busy(injected))
            self.assertTrue(recovery.transient(injected))
        self.assertEqual({name: sys.modules.get(name, _ABSENT) for name in _PSYCOPG_MODULES}, before)
        # A failing body restores the same prior state.
        with self.assertRaises(RuntimeError):
            with psycopg_errors_fixture():
                raise RuntimeError("fixture body failed")
        self.assertEqual({name: sys.modules.get(name, _ABSENT) for name in _PSYCOPG_MODULES}, before)

    def test_fencing_and_scope_rejections_propagate_without_retry(self):
        for error in (StorageError("storage.pipeline_choice_worker_fenced"),
                      StorageError("storage.nested_scope_mismatch"),
                      ServiceError("access.approval_revoked")):
            attempts = []

            def write(tx):
                attempts.append(1)
                raise error
            with self.assertRaises(type(error)) as caught:
                recovery.journal_write(self.graph, write, stage="test", key=f"classify:{error}")
            self.assertIs(caught.exception, error)
            self.assertEqual(len(attempts), 1)
        self.assertEqual(self.graph.nodes_of_type("Event", limit=10), [])


class RetryBudgetCapacityTest(BrokerFixture):
    def locked(self, key, writes):
        """One distinct operation whose every attempt rolls back on a busy journal."""
        def write(tx):
            writes.append(key)
            tx.put_node("Event", {"kind": "never-durable", "key": key}, {"creator": "test"})
            raise busy()
        with self.assertRaises(recovery.JournalWriteInterrupted) as caught:
            recovery.journal_write(self.graph, write, stage="test", key=key)
        return caught.exception.recovery

    def test_capacity_pressure_never_refills_an_exhausted_operation(self):
        grant = self.grant()
        with self.contention(blocked=10) as contention:
            first = self.execute(grant)
        self.assertEqual((contention.attempts, first.code), (3, "access.intent_not_recorded"))
        self.assertTrue(first.recovery["retry_budget_exhausted"])
        # Fill the real bookkeeping to its bound with other exhausted operations.
        writes = []
        for index in range(recovery._LIMIT - 1):
            details = self.locked(f"fill:{index}", writes)
        self.assertEqual((details["attempts"], details["retry_budget_exhausted"]), (3, True))
        self.assertEqual((len(recovery._attempts), len(writes)), (recovery._LIMIT, 3 * (recovery._LIMIT - 1)))
        # More distinct operations are refused before they write; nothing is forgotten.
        writes.clear()
        for index in range(3):
            details = self.locked(f"extra:{index}", writes)
            self.assertEqual((details["attempts"], details["committed"], details["retry_budget_exhausted"]),
                             (0, False, False))
        refused = self.execute(self.grant(minutes=7))
        self.assertEqual((refused.status, refused.code), ("interrupted", "access.intent_not_recorded"))
        self.assertEqual(writes, [])
        self.assertEqual(len(recovery._attempts), recovery._LIMIT)
        self.assertIn(f"access:{grant.id}:intent", recovery._attempts)
        # The exhausted operation stays exhausted through a duplicate and a fresh broker.
        for broker in (self.broker, AccessBroker(self.graph, clock=lambda: NOW)):
            self.broker = broker
            with self.contention(blocked=0) as contention:
                again = self.execute(grant)
            self.assertEqual(contention.attempts, 0)
            self.assertEqual((again.status, again.code), ("interrupted", "access.intent_not_recorded"))
            self.assertEqual((again.recovery["attempts"], again.recovery["retry_budget_exhausted"]), (3, True))
            self.assertIn(self.LOCKED, again.recovery["error"])
        self.assertEqual((self.provider.calls, self.provider.observations, self.receipts()), (0, 0, []))
        self.assertEqual(self.graph.nodes_of_type("Event", limit=10), [])
        self.assertEqual(len(recovery._attempts), recovery._LIMIT)


class VerificationReadContentionTest(Fixture):
    """The read before a verification write survives a busy writer lock."""

    def write_result(self, failures, error):
        reads, writes = [], []

        def reobserve():
            reads.append(1)
            if len(reads) <= failures:
                raise error
            return None

        def write(tx):
            writes.append(1)
            return tx.put_node("Event", {"kind": "verification.command.result"}, {"creator": "test"})

        node = recovery._verification_write(
            self.graph, write, stage="verification_operation", key=f"read:{failures}", body={"a": 1},
            reobserve=reobserve, revalidate=None)
        return node, len(reads), len(writes)

    def test_a_cancelled_wait_for_the_writer_lock_is_read_again(self):
        node, reads, writes = self.write_result(2, busy())
        self.assertEqual((node.payload["kind"], reads, writes), ("verification.command.result", 3, 1))

    def test_the_read_stops_at_the_attempt_limit_and_writes_nothing(self):
        from psycopg.errors import LockNotAvailable
        with self.assertRaises(LockNotAvailable):
            self.write_result(3, busy())
        self.assertEqual(self.graph.nodes_of_type("Event", limit=10), [])

    def test_any_other_read_failure_is_not_repeated(self):
        reads = []

        def reobserve():
            reads.append(1)
            raise ServiceError("verification.operation_record_conflict")

        with self.assertRaises(ServiceError):
            recovery._verification_write(
                self.graph, lambda tx: None, stage="verification_operation", key="read:refused", body={"a": 1},
                reobserve=reobserve, revalidate=None)
        self.assertEqual(len(reads), 1)


class UncertainExhaustionTest(Fixture):
    NODE = "01UNCERTAINEXHAUSTED00000"
    PAYLOAD = {"kind": "fixture.selection", "commands": [["python3", "-m", "unittest"]]}

    def setUp(self) -> None:
        super().setUp()
        self.writes, self.observations, self.inconclusive = 0, 0, False

    def write(self, tx):
        self.writes += 1
        return tx.put_node("Event", self.PAYLOAD, {"creator": "test"}, node_id=self.NODE)

    def reobserve(self):
        self.observations += 1
        if self.inconclusive:
            import psycopg
            raise psycopg.OperationalError("read replica unavailable")
        stored = self.graph.get(self.NODE)
        return stored if stored is not None and dict(stored.payload) == self.PAYLOAD else None

    def attempt(self, fault=None):
        with self.assertRaises(recovery.JournalWriteInterrupted) as caught:
            with self.commit_fault(committed=False) if fault else nullcontext():
                recovery.journal_write(self.graph, self.write, stage="verification_selection",
                                       key="uncertain:selection", reobserve=self.reobserve)
        return caught.exception

    def assertUncertain(self, exc, *, attempts, exhausted):
        details = exc.recovery
        self.assertEqual(exc.outcome, recovery.UNCERTAIN)
        self.assertEqual((details["outcome"], details["committed"], details["uncertain"]),
                         (recovery.UNCERTAIN, None, True))
        self.assertEqual((details["attempts"], details["retry_budget_exhausted"]), (attempts, exhausted))
        self.assertIn(self.LOST, details["error"])

    def rollbacks_then_uncertain(self):
        """Two proven rollbacks, then a final attempt whose commit outcome is lost."""
        rolled_back = []

        def write(tx):
            if len(rolled_back) < 2:
                self.writes += 1
                rolled_back.append(busy())
                raise rolled_back[-1]
            return self.write(tx)
        with self.assertRaises(recovery.JournalWriteInterrupted) as caught, self.commit_lost_at(3):
            recovery.journal_write(self.graph, write, stage="verification_selection",
                                   key="uncertain:selection", reobserve=self.reobserve)
        self.assertUncertain(caught.exception, attempts=3, exhausted=True)
        self.assertEqual((self.writes, self.observations), (3, 1))

    def test_rollbacks_then_an_uncertain_final_commit_stay_uncertain(self):
        self.rollbacks_then_uncertain()
        # The duplicate is fenced from writing, but still re-reads authoritative state.
        self.assertUncertain(self.attempt(), attempts=3, exhausted=True)
        self.assertEqual((self.writes, self.observations), (3, 2))
        self.inconclusive = True
        self.assertUncertain(self.attempt(), attempts=3, exhausted=True)
        self.assertEqual((self.writes, self.observations), (3, 3))
        self.assertIsNone(self.graph.get(self.NODE))
        self.assertIn("could not confirm", recovery.interruption_copy(self.attempt().recovery))

    def test_continuation_after_an_uncertain_commit_only_observes(self):
        self.assertUncertain(self.attempt(fault=True), attempts=1, exhausted=False)
        self.assertEqual((self.writes, self.observations), (1, 1))

        def locked(tx):
            self.writes += 1
            raise busy()
        # Two attempts remain, and nothing is stored; neither is evidence of a rollback.
        for observed, write in ((2, locked), (3, self.write), (4, self.write)):
            with self.assertRaises(recovery.JournalWriteInterrupted) as caught:
                recovery.journal_write(self.graph, write, stage="verification_selection",
                                       key="uncertain:selection", reobserve=self.reobserve)
            self.assertUncertain(caught.exception, attempts=1, exhausted=False)
            self.assertEqual((self.writes, self.observations), (1, observed))
        self.inconclusive = True
        self.assertUncertain(self.attempt(), attempts=1, exhausted=False)
        self.assertEqual((self.writes, self.observations, self.graph.get(self.NODE)), (1, 5, None))
        self.assertEqual(recovery._attempts["uncertain:selection"][:3:2], (1, True))

    def test_only_the_exact_committed_record_settles_without_another_write(self):
        self.rollbacks_then_uncertain()
        stored = self.graph.put_node("Event", self.PAYLOAD, {"creator": "test"}, node_id=self.NODE)
        settled = recovery.journal_write(self.graph, self.write, stage="verification_selection",
                                         key="uncertain:selection", reobserve=self.reobserve)
        self.assertEqual((settled.id, dict(settled.payload)), (stored.id, self.PAYLOAD))
        self.assertEqual((self.writes, self.observations), (3, 2))
        self.assertNotIn("uncertain:selection", recovery._attempts)

    def test_a_mismatched_record_is_not_evidence(self):
        self.rollbacks_then_uncertain()
        self.graph.put_node("Event", {**self.PAYLOAD, "kind": "other"}, {"creator": "test"}, node_id=self.NODE)
        self.assertUncertain(self.attempt(), attempts=3, exhausted=True)
        self.assertEqual((self.writes, self.observations), (3, 2))


class UncertainBrokerExhaustionTest(BrokerFixture):
    def test_uncertain_intent_never_mutates_through_exhaustion(self):
        grant = self.grant()
        # Two proven rollbacks, then the final attempt's commit outcome is lost.
        with self.contention(blocked=2) as contention, self.commit_lost_at(3):
            receipt = self.execute(grant)
        self.assertEqual(contention.attempts, 3)
        self.assertEqual((receipt.status, receipt.code), ("interrupted", "access.intent_commit_uncertain"))
        self.assertEqual((receipt.recovery["attempts"], receipt.recovery["committed"],
                          receipt.recovery["retry_budget_exhausted"]), (3, None, True))
        for broker in (self.broker, AccessBroker(self.graph, clock=lambda: NOW)):
            self.broker = broker
            with self.contention(blocked=0) as contention:
                duplicate = self.execute(grant)
            self.assertEqual(contention.attempts, 0)
            self.assertEqual(duplicate.code, "access.intent_commit_uncertain")
            self.assertEqual((duplicate.recovery["outcome"], duplicate.recovery["committed"],
                              duplicate.recovery["retry_budget_exhausted"]), (recovery.UNCERTAIN, None, True))
            self.assertIn(self.LOST, duplicate.recovery["error"])
        self.assertEqual((self.provider.calls, self.provider.observations, self.receipts()), (0, 0, []))


_TO_VERIFYING = (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"))
_TO_REVIEWING = _TO_VERIFYING + (("REVIEWING", "review_begin"),)
_TO_DRAFT_READY = _TO_REVIEWING + (("DRAFT_READY", "delivered"),)
#: The workflow steps that bring a new Build to each state.
STEPS = {
    "RUNNING": _TO_VERIFYING[:2],
    "VERIFYING": _TO_VERIFYING,
    "REVIEWING": _TO_REVIEWING,
    "RECOVERY_REQUIRED": _TO_VERIFYING + (("RECOVERY_REQUIRED", "inspection_failed"),),
    "CANCELLED": _TO_VERIFYING + (("CANCELLED", "cancel"),),
    "ALREADY_SATISFIED": _TO_VERIFYING + (("ALREADY_SATISFIED", "already_satisfied"),),
    "DRAFT_READY": _TO_DRAFT_READY,
    "MERGED": _TO_DRAFT_READY + (("MERGED", "merge_finalized"),),
}


class PipelineFixture(Fixture):
    """One Build in ``STATE`` whose current run is the fixture Run, on a
    disposable PostgreSQL project."""

    STATE = "VERIFYING"

    def setUp(self, *, goal="recover writes", payload=None) -> None:
        super().setUp()
        self.service = self.make_service()
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        (self.root / "repo").mkdir()
        self.verifications = 0
        self.reviews = 0
        if self.REGISTERED_RUN:
            self.registered_run()
            return
        self.mission = NativeCase.mission(self, "recover-writes", goal=goal, payload=payload)
        self.run = self.graph.put_node("Run", {
            "engine": "codex", "run_dir": str(self.root / "run"),
            "allocation": {"run_id": "r", "repository_root": str(self.root / "repo"), "base_commit": "a" * 40,
                           "branch_name": "agentos/r", "worktree_path": str(self.worktree),
                           "created_at": "now"},
        }, {"creator": "test", "mission": self.mission.id})
        self.graph.put_edge(self.mission.id, self.run.id, "executed_as")
        self.drive(self.mission.id, self.STATE, run_id=self.run.id)

    REGISTERED_RUN = False

    def registered_run(self):
        """Replace the fixture Run with one this host's registry launched and adopted,
        as the native owner resume requires (tools/postgres_pipeline_restart_proof.create)."""
        from tools import postgres_launch_recovery_proof as launch_proof
        from tools.postgres_pipeline_restart_proof import create
        self.identities.bind_checkout(self.scope.workspace, self.service.registry.host,
                                      f"/fixture/{self.project}", self.project)
        attach = launch_proof.SupervisorAttachment

        def attachment(label, identity, run_id, handle, payload):
            # The proof's Run records a placeholder allocation; resume reads a real one.
            return attach(label, identity, run_id, handle, {**payload, "allocation": {
                "run_id": run_id, "repository_root": str(self.root / "repo"), "base_commit": "a" * 40,
                "branch_name": "agentos/r", "worktree_path": str(self.worktree), "created_at": "now"}})
        with mock.patch.object(launch_proof, "SupervisorAttachment", attachment):
            row = create(self.service, "recover-registered")
        self.mission = self.graph.require(row["mission_id"])
        self.run = self.graph.require(row["run_id"])

    def row(self):
        return self.service._mission_row(self.mission.id)

    def events(self, kind):
        return self.graph.produced_events(self.run.id, kind=kind)

    def cards(self):
        return [node for node in self.graph.nodes_of_type("Decision", limit=50)
                if node.payload.get("kind") == "pipeline_recovery"]

    def pipeline(self, *, contention=None, after=None):
        """A pipeline seam: verification runs, then its selection record is written."""
        def inner(service, mission_id, run, *args, **kwargs):
            self.verifications += 1
            if contention is not None:
                contention.__enter__()
            try:
                service._event(run.id, SELECTED, {"commands": [["python3", "-m", "unittest"]]})
            finally:
                if contention is not None:
                    contention.__exit__(None, None, None)
            if after is not None:
                after()
        manager = mock.Mock(observe_head=mock.Mock(return_value="b" * 40), is_dirty=mock.Mock(return_value=False))
        with mock.patch.object(MissionService, "_verify_and_review_inner", inner), \
                mock.patch.object(MissionService, "_record_executor_decision_ledger", return_value=None), \
                mock.patch("agentos.service.executor_incomplete_observation", return_value=None):
            self.service._verify_and_review(self.mission.id, self.run, mock.Mock(), manager)


class FailedDriverAdvanceRecoveryTest(PipelineFixture):
    def seed_commands(self, *, pending=False):
        for operation in ("first", "second"):
            detail = {"operation_id": operation, "command_id": "test:0"}
            self.service._event(self.run.id, "verification.command.dispatch", detail)
            if not pending or operation == "first":
                self.service._event(self.run.id, "verification.command.result", {**detail, "exit_code": 0})

    def fail_advance(self, *, run_id=None, error=None):
        output = io.StringIO()
        error = error if error is not None else ValueError("private exception message")
        try:
            line = sys._getframe().f_lineno + 1
            raise error
        except Exception as exc:
            with redirect_stderr(output):
                self.service.recover_failed_advance(self.mission.id, run_id or self.run.id, exc)
        for secret in ("private exception message", "private detail"):
            self.assertNotIn(secret, output.getvalue())
            self.assertNotIn(secret, self.row()["blocked_reason"] or "")
        [record] = output.getvalue().splitlines()
        return error, f"{Path(__file__).name}:{line}", json.loads(record)

    def assert_failure_reason(self, error, location):
        reason = self.row()["blocked_reason"]
        self.assertIn(type(error).__name__, reason)
        self.assertIn(location, reason)

    def test_settled_verifying_and_reviewing_recover_immediately(self):
        for state in ("VERIFYING", "REVIEWING"):
            with self.subTest(state=state):
                self.setUp()
                self.seed_commands()
                if state == "REVIEWING":
                    self.service._observe(self.mission.id, state, trigger="review_begin")
                with mock.patch.object(self.service, "_observe", wraps=self.service._observe) as observe:
                    error, location, _ = self.fail_advance()
                self.assertEqual(self.row()["state"], "RECOVERY_REQUIRED")
                self.assert_failure_reason(error, location)
                observe.assert_called_once_with(
                    self.mission.id, "RECOVERY_REQUIRED", trigger="inspection_failed", cursor=mock.ANY,
                    blocked=self.row()["blocked_reason"])
                self.assertEqual((self.verifications, self.reviews), (0, 0))

    def test_a_command_announced_but_never_sent_recovers_immediately(self):
        self.service._event(self.run.id, "verification.command.intent",
                            {"operation_id": "first", "command_id": "setup"})
        error, location, _ = self.fail_advance()
        self.assertEqual(self.row()["state"], "RECOVERY_REQUIRED")
        self.assert_failure_reason(error, location)

    def test_changed_run_or_other_state_keeps_state_and_blocked_reason(self):
        for state, run_id in (("VERIFYING", "other-run"), ("RUNNING", None),
                              ("RECOVERY_REQUIRED", None), ("CANCELLED", None)):
            with self.subTest(state=state, run_id=run_id):
                self.STATE = state
                self.setUp()
                self.seed_commands()
                self.service._set_blocked(self.mission.id, "existing blocker", run_id=self.run.id)
                before = self.row()
                self.fail_advance(run_id=run_id)
                self.assertEqual(self.row(), before)

    def test_pending_or_undispatched_commands_only_set_the_blocked_reason(self):
        for dispatched in (True, False):
            with self.subTest(dispatched=dispatched):
                self.setUp()
                if dispatched:
                    self.seed_commands(pending=True)
                before = self.row()
                with mock.patch.object(self.service, "_observe") as observe, \
                        mock.patch.object(self.service, "_set_blocked", wraps=self.service._set_blocked) as block:
                    error, location, _ = self.fail_advance()
                self.assertEqual(self.row()["state"], "VERIFYING")
                self.assertEqual(self.row()["workflow_version"], before["workflow_version"])
                self.assert_failure_reason(error, location)
                observe.assert_not_called()
                block.assert_called_once_with(self.mission.id, self.row()["blocked_reason"], run_id=self.run.id,
                                              run_states=("VERIFYING", "REVIEWING"))

    def test_failure_log_is_one_sanitized_json_line(self):
        for error, code in ((ServiceError("verification.failed", "private detail"), "verification.failed"),
                            (ValueError("private exception message"), None),
                            (StorageError("storage.commit_failed"), "storage.commit_failed")):
            with self.subTest(exception=type(error).__name__):
                caught, location, record = self.fail_advance(error=error)
                path = record.pop("path")
                self.assertEqual(record, {"driver_advance_failed": self.mission.id, "code": code,
                                          "exception": type(caught).__name__, "at": location})
                self.assertEqual(path[-1].rsplit(":", 1)[0], location)
                self.assertTrue(all(len(frame.split(":")) == 3 for frame in path), path)
                self.assertNotIn("private", json.dumps(path))
                self.assertNotIn("private detail", self.row()["blocked_reason"])

    def test_reviewing_build_with_a_pending_command_records_its_blocked_reason(self):
        """Native set_blocked once changed nothing unless the Build was RUNNING,
        so a REVIEWING Build whose advance failed stalled with no reason."""
        self.seed_commands(pending=True)
        self.service._observe(self.mission.id, "REVIEWING", trigger="review_begin")
        before = self.row()
        error, location, _ = self.fail_advance()
        after = self.row()
        self.assertEqual((after["state"], after["workflow_version"]), ("REVIEWING", before["workflow_version"]))
        self.assert_failure_reason(error, location)
        [event] = self.graph.produced_events(self.mission.id, kind="mission.blocker_updated")
        self.assertEqual((event.payload["blocked"], event.payload["run_id"], event.payload["workflow_version"]),
                         (after["blocked_reason"], self.run.id, before["workflow_version"]))


class DriverAdvanceRetryTest(PipelineFixture):
    """One transient database failure while a Driver advance only prepares.

    Every failure is raised inside a real transaction on the disposable
    PostgreSQL project, so psycopg rolls it back. The remote poll seam,
    GitHub, the provider launch and the push are mocked effects, and the
    jittered pause is recorded instead of slept.
    """

    STATE = "RUNNING"

    def setUp(self):
        super().setUp(payload={"repository": {"slug": "acme/private", "base_branch": "main",
                                               "base_commit": "a" * 40}})
        from psycopg import errors
        self.errors = (errors.QueryCanceled, errors.SerializationFailure, errors.LockNotAvailable)
        self.trace, self.output, self.on_pause = [], io.StringIO(), None
        self.enterContext(redirect_stderr(self.output))
        self.enterContext(mock.patch("agentos.server.incidents.record"))
        self.enterContext(mock.patch.object(self.service, "show", return_value={}))
        self.jitter = self.enterContext(mock.patch("agentos.service.random")).uniform
        self.jitter.return_value = 0.125
        self.enterContext(mock.patch("agentos.service.time", wraps=time)).sleep.side_effect = self.pause
        transaction, maybe_row = self.database.transaction, self.service._maybe_mission_row

        @contextmanager
        def traced(scope, **options):
            outer = not self.database.transaction_active
            try:
                with transaction(scope, **options) as conn:
                    yield conn
            except BaseException:
                if outer:
                    self.trace.append("rollback")
                raise

        def row(mission_id):
            self.trace.append("row")
            return maybe_row(mission_id)
        self.enterContext(mock.patch.object(self.database, "transaction", traced))
        self.enterContext(mock.patch.object(self.service, "_maybe_mission_row", side_effect=row))
        self.driver = Driver(self.service, interval=1.0)

    def pause(self, seconds):
        self.assertFalse(self.database.transaction_active)
        self.assertEqual(seconds, 0.125)
        self.trace.append("pause")
        if self.on_pause is not None:
            self.on_pause()

    def rolled_back(self, error, rollback_error=None):
        """``error`` from inside a real transaction, which psycopg rolls back."""
        self.trace.append("fail")
        try:
            with self.database.transaction(self.graph.scope) as conn:
                conn.execute("SELECT 1")
                raise error("private detail")
        except error as exc:
            if rollback_error is not None:
                raise rollback_error from exc
            raise

    def records(self, kind):
        return [record for line in self.output.getvalue().splitlines()
                if line.startswith("{") and kind in (record := json.loads(line))]

    def assert_retried_once(self, error):
        start = self.trace.index("fail")
        self.assertEqual(self.trace[start:start + 4], ["fail", "rollback", "pause", "row"])
        self.assertEqual(self.trace.count("fail"), 1)
        self.jitter.assert_called_once_with(0.05, 0.2)
        [record] = self.records("driver_advance_retried")
        self.assertEqual(record["exception"], error.__name__)
        self.assertEqual(self.records("driver_advance_failed"), [])
        self.assertNotIn("private detail", self.output.getvalue())

    def assert_failed_once(self, error, *, attempts, retried):
        self.assertEqual(self.trace.count("fail"), attempts)
        self.assertEqual(len(self.records("driver_advance_retried")), retried)
        [record] = self.records("driver_advance_failed")
        self.assertEqual(record["exception"], error.__name__)

    @contextmanager
    def advance(self, error, *, driver=0, running=0, effect=None, rollback_error=None):
        """A Driver advance whose first ``driver`` ownership checks (before the
        poll's nested step) and first ``running`` run loads fail with ``error``;
        the remote poll seam then runs ``effect``."""
        owns, require, loads = self.service._owns_running_build, self.graph.require, []
        failures = {"driver": driver, "running": running}

        def failing(boundary):
            if failures[boundary]:
                failures[boundary] -= 1
                self.rolled_back(error, rollback_error)

        def owned(*args):
            failing("driver")
            return owns(*args)

        def load(node_id):
            if node_id != self.run.id:
                return require(node_id)
            loads.append(node_id)
            failing("running")
            run = require(node_id)
            return types.SimpleNamespace(id=run.id, payload={**run.payload, "execution_host": "fly-test"})

        def remote(row, run, cursor):
            self.trace.append("remote")
            if effect is not None:
                effect(cursor)
        with mock.patch.object(self.service, "_owns_running_build", side_effect=owned), \
                mock.patch.object(self.graph, "require", side_effect=load), \
                mock.patch.object(self.service, "_poll_remote_running", side_effect=remote) as seam:
            yield loads, seam

    def supersede(self):
        """A newer run takes the Build over and begins verifying it."""
        newer = self.graph.put_node("Run", dict(self.run.payload), {"creator": "test", "mission": self.mission.id})
        self.graph.put_edge(self.mission.id, newer.id, "executed_as")
        self.service._observe(self.mission.id, "RUNNING", trigger="reconcile", run_id=newer.id)
        self.service._observe(self.mission.id, "VERIFYING", trigger="verify_begin", run_id=newer.id)
        self.newer = newer.id

    def test_each_eligible_failure_rolls_back_pauses_reloads_and_succeeds_on_the_retry(self):
        for error in self.errors:
            for boundary in ("driver", "running"):
                with self.subTest(error=error.__name__, boundary=boundary):
                    self.setUp()
                    with self.advance(error, **{boundary: 1}) as (loads, seam):
                        self.driver._advance_one(self.mission.id)
                    self.assert_retried_once(error)
                    seam.assert_called_once()
                    self.assertLess(self.trace.index("pause"), self.trace.index("remote"))
                    self.assertEqual(len(loads), 1 + (boundary == "running"))

    def test_a_second_eligible_failure_reaches_driver_recovery_after_two_attempts(self):
        for driver, running in ((2, 0), (0, 2), (1, 1)):
            with self.subTest(driver=driver, running=running):
                self.setUp()
                with self.advance(self.errors[0], driver=driver, running=running) as (loads, seam):
                    self.driver._advance_one(self.mission.id)
                self.assert_failed_once(self.errors[0], attempts=2, retried=1)
                self.assertEqual(len(loads), running)
                seam.assert_not_called()

    def test_unrelated_errors_failed_rollback_and_caller_transactions_are_not_repeated(self):
        from psycopg import OperationalError
        from psycopg.errors import DeadlockDetected
        for error, rollback, caller in ((ValueError, None, False), (StorageError, None, False),
                                        (DeadlockDetected, None, False),
                                        (self.errors[1], OperationalError, False), (self.errors[2], None, True)):
            with self.subTest(error=error.__name__, rollback_failed=rollback is not None, caller=caller):
                self.setUp()
                with self.advance(error, running=1, rollback_error=rollback and rollback("rollback failed")) \
                        as (loads, seam), \
                        (self.database.transaction(self.graph.scope) if caller else nullcontext()):
                    self.driver._advance_one(self.mission.id)
                self.assert_failed_once(rollback or error, attempts=1, retried=0)
                self.assertEqual(len(loads), 1)
                self.assertNotIn("pause", self.trace)
                seam.assert_not_called()

    def test_failures_once_a_launch_or_push_began_are_never_replayed(self):
        for name in ("provider launch", "push"):
            for raises in (False, True):
                with self.subTest(effect=name, effect_raises=raises):
                    self.setUp()
                    invoked = mock.Mock(name=name, side_effect=self.errors[0]() if raises else None)

                    def effect(cursor):
                        self.service._observe(self.mission.id, "VERIFYING", trigger="verify_begin", cursor=cursor)
                        invoked()
                        self.rolled_back(self.errors[0])
                    with self.advance(self.errors[0], effect=effect) as (loads, seam):
                        self.driver._advance_one(self.mission.id)
                    invoked.assert_called_once()
                    self.assertEqual(len(loads), 1)
                    self.assertNotIn("pause", self.trace)
                    self.assertEqual(self.records("driver_advance_retried"), [])
                    self.assertEqual(len(self.records("driver_advance_failed")), 1)
                    # The existing recovery still reports the dead advance on its run.
                    self.assertIn("driver advance failed: QueryCanceled", self.row()["blocked_reason"])

    def test_an_advance_whose_build_moved_to_a_newer_run_stands_down(self):
        for boundary in ("driver", "running"):
            with self.subTest(boundary=boundary):
                self.setUp()
                self.on_pause = self.supersede
                with self.advance(self.errors[0], **{boundary: 1}) as (loads, seam):
                    self.driver._advance_one(self.mission.id)
                seam.assert_not_called()
                self.assertEqual(len(loads), int(boundary == "running"))
                self.assertEqual(self.records("driver_advance_retried"), [])
                self.assertEqual(self.records("driver_advance_failed"), [])
                row = self.row()
                self.assertEqual((row["state"], row["run_id"], row["blocked_reason"]),
                                 ("VERIFYING", self.newer, None))

    @contextmanager
    def delivery(self, error, *, failures=1, effect_raises=False, after_effect=False):
        """The remote poll seam begins review and delivers; the first ``failures``
        lookups of an earlier pull-request receipt fail with ``error``."""
        from contextlib import ExitStack
        allocation = WorktreeAllocation.from_dict(dict(self.run.payload["allocation"]))
        payload, lookups, delivered = dict(self.mission.payload), [], []
        remote = mock.Mock()
        remote.create_or_recover.side_effect = error("GitHub call failed") if effect_raises else None

        def lookup(run_id, effect):
            if delivered:
                return mock.Mock(payload={})
            lookups.append(run_id)
            if len(lookups) <= failures:
                self.rolled_back(error)
            return None

        def execute(**kwargs):
            self.assertFalse(self.database.transaction_active)
            kwargs["mutate"]()
            delivered.append(1)
            return types.SimpleNamespace(status="success", result={})

        def review(cursor):
            for state, trigger in (("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin")):
                self.service._observe(self.mission.id, state, trigger=trigger, cursor=cursor)
            FailedDriverAdvanceRecoveryTest.seed_commands(self)
            self.service._deliver(self.mission.id, self.run, allocation, "b" * 40, payload, cursor=cursor)
        with ExitStack() as stack:
            for target, name, options in (
                    (self.service, "_receipt_for", {"side_effect": lookup}),
                    (self.service, "_artifacts_match_review", {"return_value": True}),
                    (self.service, "_pr_body", {"return_value": "reviewed branch"}),
                    (self.service, "remote_factory", {"return_value": remote}),
                    (self.service.access_broker, "execute", {"side_effect": execute}),
                    (self.service.merge_grants, "automatic", {"return_value": None}),
                    (MissionService, "_delivery_approval", {"return_value": types.SimpleNamespace(id="approval")}),
                    (MissionService, "_approved_review_digest", {"return_value": "m" * 64}),
                    (MissionService, "_materialize_access_result", {
                        "side_effect": error("after the pull request") if after_effect else None}),
                    (MissionService, "_capture_ready_visual", {})):
                stack.enter_context(mock.patch.object(target, name, **options))
            stack.enter_context(mock.patch("agentos.service.await_core_release", return_value=True))
            yield review, lookups, remote

    def test_delivery_preparation_retries_each_eligible_failure_once(self):
        for error in self.errors:
            with self.subTest(error=error.__name__):
                self.setUp()
                with self.delivery(error) as (review, lookups, remote), self.advance(error, effect=review):
                    self.driver._advance_one(self.mission.id)
                self.assert_retried_once(error)
                self.assertEqual(len(lookups), 2)
                remote.create_or_recover.assert_called_once()
                self.assertEqual(self.row()["state"], "DRAFT_READY")

    def test_delivery_exhaustion_and_github_failures_use_the_existing_recovery(self):
        error = self.errors[2]
        for driver, failures, raises, after in ((0, 2, False, False), (1, 1, False, False),
                                                (0, 0, True, False), (0, 0, False, True)):
            with self.subTest(driver=driver, failures=failures, effect_raises=raises, after_effect=after):
                self.setUp()
                with self.delivery(error, failures=failures, effect_raises=raises, after_effect=after) \
                        as (review, lookups, remote), self.advance(error, driver=driver, effect=review):
                    self.driver._advance_one(self.mission.id)
                attempts = driver + failures
                if attempts:
                    self.assert_failed_once(error, attempts=attempts, retried=1)
                else:
                    self.assertEqual(self.records("driver_advance_retried"), [])
                    self.assertEqual(len(self.records("driver_advance_failed")), 1)
                self.assertEqual(len(lookups), max(1, failures))
                self.assertEqual(remote.create_or_recover.call_count, int(not attempts))
                self.assertEqual(self.row()["state"], "RECOVERY_REQUIRED")

    def test_a_state_write_while_preparing_delivery_is_never_replayed(self):
        observe = self.service._observe

        def write(mission_id, state, **kwargs):
            if kwargs.get("trigger") == "delivery_failed":
                self.rolled_back(self.errors[1])
            return observe(mission_id, state, **kwargs)
        with self.delivery(self.errors[1], failures=0) as (review, lookups, remote), \
                self.advance(self.errors[1], effect=review), \
                mock.patch.object(MissionService, "_delivery_approval", return_value=None), \
                mock.patch.object(self.service, "_observe", side_effect=write):
            self.driver._advance_one(self.mission.id)
        self.assert_failed_once(self.errors[1], attempts=1, retried=0)
        self.assertEqual(len(lookups), 1)
        remote.create_or_recover.assert_not_called()

    def test_delivery_whose_build_moved_on_stands_down(self):
        def moved():
            self.service._observe(self.mission.id, "RECOVERY_REQUIRED", trigger="inspection_failed",
                                  blocked="moved on")
        self.on_pause = moved
        with self.delivery(self.errors[0]) as (review, lookups, remote), self.advance(self.errors[0], effect=review):
            self.driver._advance_one(self.mission.id)
        self.assertEqual(len(lookups), 1)
        remote.create_or_recover.assert_not_called()
        self.assertEqual(self.records("driver_advance_retried"), [])
        self.assertEqual(self.records("driver_advance_failed"), [])
        self.assertEqual((self.row()["state"], self.row()["blocked_reason"]), ("RECOVERY_REQUIRED", "moved on"))


class ReconciledRunVerificationTest(Fixture):
    """An older Driver advance must not strand the current run's verification.

    Diagnosed transition (2026-11-08, Builds 01M6WRVYAW and 01M6WQ0RY8):
    prior state VERIFYING, requested state VERIFYING, trigger verify_begin,
    rejected as transition.wrong_trigger. Call path: Driver._advance_one
    captures run_id run-remote-r1 and polls it; remote_poll.adopt_succeeded
    reconciles the Build onto the adopted local Run (RUNNING -> RUNNING,
    trigger reconcile, run_id run-local-r2), and the current run's own
    advance commits verify_begin (RUNNING -> VERIFYING on run-local-r2) and
    starts verification. The older advance then rereads the Build and
    re-enters _poll_running for run-local-r2, the Build's current Run, at
    the current workflow version: it touched the candidate under
    verification and asked verify_begin again (transitions.py:300).
    recover_failed_advance ignored the failure, because the advance's
    captured run-remote-r1 is no longer the Build's Run; the Builds sat in
    VERIFYING with no verification Event. An advance that observed
    run-remote-r1 before the reconcile and acts after verify_begin
    instead force-cleaned run-local-r2's worktree when its own reconcile
    lost the compare-and-swap.

    The remote transport, worktree manager and contained verification are
    test doubles; the Driver advance, adoption, reconcile, verify_begin and
    the stale-run fences run for real.
    """

    REMOTE, LOCAL = "run-remote-r1", "run-local-r2"

    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        repository = str(self.root / "repo")

        def allocation(name):
            return {"run_id": name, "repository_root": repository, "base_commit": "a" * 40,
                    "branch_name": f"agentos/{name}", "worktree_path": str(self.root / name),
                    "created_at": "now"}
        self.mission = NativeCase.mission(self, "reconciled-run", goal="verify the adopted candidate",
                                          payload={"repository": {"root": repository, "base_commit": "a" * 40}})
        remote = self.graph.put_node("Run", {
            "engine": "codex", "execution_host": "fly-test", "run_dir": str(self.root / "remote"),
            "started_at": "2026-11-08T05:50:00.000Z", "allocation": allocation("r1"),
        }, {"creator": "test", "mission": self.mission.id}, node_id=self.REMOTE)
        self.graph.put_edge(self.mission.id, remote.id, "executed_as")
        self.drive(self.mission.id, "RUNNING", run_id=remote.id)
        self.outcome = {"status": "succeeded", "provider_exit_code": 0, "handoff": {
            "base_commit": "a" * 40, "branch": "agentos/r1", "head_commit": "b" * 40}}
        self.manager = mock.Mock()
        self.manager.is_exact_candidate.return_value = True
        self.manager.observe_head.return_value = "a" * 40
        self.manager.is_dirty.return_value = False
        self.manager.ensure_allocation.return_value = WorktreeAllocation.from_dict(allocation("r2"))
        self.admitted, self.started, self.intruded = [], [], None

    def row(self):
        return self.service._mission_row(self.mission.id)

    def remote_succeeded(self, service, row, run, cursor):
        """The remote boundary: the transport observed run.succeeded."""
        remote_poll.adopt_succeeded(service, row["mission_id"], run, self.outcome,
                                    types.SimpleNamespace(name="fly-test"), self.root / "remote", cursor)

    def pipeline(self, service, service_class, mission_id, run, allocation, manager, payload, *,
                 amendment, verify_trigger, verify_actor):
        """The contained verification boundary; admission enters VERIFYING for real."""
        test = self
        self.admitted.append(run.id)

        class Pipeline:
            def admit(self):
                return candidate_pipeline.CandidateAdmission(
                    kind=candidate_pipeline.ADMITTED, fast_path=False, head="b" * 40, stats={},
                    enter_verifying=candidate_pipeline.Disposition(
                        target_state="VERIFYING", trigger=verify_trigger, actor=verify_actor))

            def verify(self):
                return test.verify(run)
        return Pipeline()

    def verify(self, run):
        """Verification of ``run``: the older advance resumes while it is in flight."""
        row = self.row()
        self.started.append((run.id, row["state"], row["run_id"]))
        touched = len(self.manager.mock_calls)
        self.verifying.set()
        self.assertTrue(self.older_done.wait(10))
        self.intruded = self.manager.mock_calls[touched:]
        return candidate_pipeline.VerificationOutcome(
            kind=candidate_pipeline.VERIFICATION_FAILED, head="b" * 40,
            disposition=candidate_pipeline.Disposition(
                target_state="RECOVERY_REQUIRED", trigger="inspection_failed",
                blocked=f"stub verification of {run.id} finished"))

    def pause_older(self, real):
        """``real``, holding the older advance's thread once, before or after the call."""
        def paused(*args, **kwargs):
            if threading.current_thread() is not self.older or self.paused.is_set():
                return real(*args, **kwargs)
            result = real(*args, **kwargs) if self.pause_after else None
            self.paused.set()
            self.assertTrue(self.verifying.wait(10))
            return result if self.pause_after else real(*args, **kwargs)
        return paused

    def race(self, *, hold, pause_after):
        """The older Driver advance pauses at ``hold``; the current run's advance verifies."""
        driver = Driver(self.service, interval=1.0)
        self.paused, self.verifying, self.older_done = threading.Event(), threading.Event(), threading.Event()
        self.pause_after = pause_after

        def older_advance():
            try:
                driver._advance_one(self.mission.id)
            finally:
                self.older_done.set()
        self.older = threading.Thread(target=older_advance, name="older-advance", daemon=True)
        output = io.StringIO()
        with mock.patch("agentos.remote_poll.poll", self.remote_succeeded), \
                mock.patch("agentos.storage.remote_return.record"), \
                mock.patch("agentos.prepared_candidate.ulid", return_value=self.LOCAL.upper()), \
                mock.patch("agentos.candidate_pipeline_factory.for_service", self.pipeline), \
                mock.patch("agentos.service.executor_incomplete_observation", return_value=None), \
                mock.patch.object(MissionService, "_record_executor_decision_ledger", return_value=None), \
                mock.patch.object(self.service, "_worktree_manager", return_value=self.manager), \
                mock.patch.multiple(self.service, _mark_remote_supervisor=mock.DEFAULT,
                                    _record_remote_pool_outcome=mock.DEFAULT,
                                    _record_terminal_engine_quota=mock.DEFAULT, _record_run_usage=mock.DEFAULT), \
                mock.patch.object(self.service, hold, self.pause_older(getattr(self.service, hold))), \
                redirect_stderr(output):
            self.older.start()
            self.assertTrue(self.paused.wait(10))
            if self.row()["run_id"] == self.REMOTE:
                # Another advance reconciles the Build onto the adopted Run.
                with remote_poll.defer_adopted_poll():
                    self.remote_succeeded(self.service, self.row(), self.graph.require(self.REMOTE),
                                          self.service._cursor(self.mission.id))
            driver._advance_one(self.mission.id)
            self.older.join(10)
        self.assertFalse(self.older.is_alive())
        return output.getvalue()

    def assert_current_run_verified(self, output):
        self.assertEqual(self.started, [(self.LOCAL, "VERIFYING", self.LOCAL)])
        self.assertEqual(self.admitted, [self.LOCAL])
        self.assertEqual(self.intruded, [])
        self.assertNotIn("driver_advance_failed", output)
        self.assertEqual(self.graph.produced_events(self.LOCAL, kind="worktree.cleaned"), [])
        row = self.row()
        self.assertEqual((row["state"], row["run_id"], row["blocked_reason"]),
                         ("RECOVERY_REQUIRED", self.LOCAL, f"stub verification of {self.LOCAL} finished"))
        transitions = sorted(
            (node.payload for _, node in self.graph.neighbors(
                self.mission.id, edge_type="produced", direction="out")
             if node.type == "Event" and node.payload.get("kind") == "workflow.transition"),
            key=lambda payload: payload["version"])
        # The fixture's own approve and launch come first; the race adds exactly these.
        fixture = len(STEPS["RUNNING"])
        self.assertEqual([(item["prior_state"], item["state"], item["trigger"]) for item in transitions], [
            ("SPEC_READY", "APPROVED", "approve"), ("APPROVED", "RUNNING", "launch"),
            ("RUNNING", "RUNNING", "reconcile"), ("RUNNING", "VERIFYING", "verify_begin"),
            ("VERIFYING", "RECOVERY_REQUIRED", "inspection_failed")])
        self.assertEqual(transitions[fixture]["run_id"], self.LOCAL)

    def test_the_adopting_advance_rereads_after_the_current_run_began_verifying(self):
        # Current-run ordering: the older advance reconciled the Build itself,
        # and its reread arrives after the current run's verify_begin.
        output = self.race(hold="_adopt_remote_candidate", pause_after=True)
        self.assert_current_run_verified(output)

    def test_an_advance_that_observed_the_old_run_arrives_after_verify_begin(self):
        # Stale ordering: the older advance observed run-remote-r1 before the
        # reconcile and acts only after verify_begin on run-local-r2.
        output = self.race(hold="_poll_running", pause_after=False)
        self.assert_current_run_verified(output)


class StalledVerificationSweepTest(PipelineFixture):
    #: The fixture's own transitions predate every scenario's clock, as the
    #: bare SQLite row did; each scenario records its entry with entered().
    FIXTURE_AT = "2026-01-01T00:00:00.000Z"

    def setUp(self, *, timeout=60):
        with mock.patch("agentos.storage.workflow.utc_now", return_value=self.FIXTURE_AT), \
                mock.patch("agentos.storage.graph.utc_now", return_value=self.FIXTURE_AT):
            super().setUp(goal="recover stalled verification", payload={"limits": {"timeout_seconds": timeout}})

    def seed(self, *, result=True, newer_dispatch=False, recent=False):
        for kind in (["dispatch", "result"] if result else ["dispatch"]):
            self.service._event(self.run.id, "verification.command." + kind,
                                {"operation_id": "op", "command_id": "cmd"})
        if newer_dispatch:
            self.service._event(self.run.id, "verification.command.dispatch",
                                {"operation_id": "op", "command_id": "next"})
        latest = max(node.created_at for node in self.events("verification.command.dispatch"))
        self.clock = parse_timestamp(latest).timestamp() + (359 if recent else 362)

    def sweep(self, *, live=False):
        handle = mock.Mock(supervisor_alive=mock.Mock(return_value=True)) if live else None
        with mock.patch.object(self.service.registry, "get", return_value=handle), \
                mock.patch("agentos.service.time.time", return_value=self.clock):
            return self.service.reconcile_supersession_cleanup()

    def test_stalled_verification_recovers_and_accepts_structured_cancel(self):
        self.seed()
        self.sweep()
        self.assertEqual(self.row()["state"], "RECOVERY_REQUIRED")
        self.assertTrue(self.row()["blocked_reason"].startswith("verification stalled: no live operation"))
        with mock.patch("agentos.prepared_candidate.PreparedCandidateMixin._run_outcome",
                        return_value={"status": "succeeded"}), \
                mock.patch.object(self.service, "_recovery_worktree_observer", return_value=mock.Mock()), \
                mock.patch.object(self.service, "_observe_candidate_stats", return_value={"files": 1}), \
                mock.patch.object(self.service, "_pipeline_candidate_matches", return_value=True):
            # The stalled candidate is assumed intact (committed and bound), so
            # retry_pipeline's candidate check would accept it.
            self.assertEqual(self.service.recovery_hint(self.mission.id)["recommended_action"], "retry_pipeline")
        successor = NativeCase.mission(self, "replacement", goal="replacement")
        self.service.cancel(self.mission.id, superseded_by=successor.id,
                            reason={"tag": "other", "note": "stalled verification"})
        self.assertEqual(self.row()["state"], "CANCELLED")

    def test_live_command_or_supervisor_and_grace_are_untouched(self):
        for changes, live in (({"result": False}, False), ({"newer_dispatch": True}, False),
                              ({}, True), ({"recent": True}, False)):
            with self.subTest(changes=changes, live=live):
                self.setUp()
                self.seed(**changes)
                self.sweep(live=live)
                self.assertEqual(self.row()["state"], "VERIFYING")

    def claimed(self, age, *, settled=()):
        """Patch the restart-claim seams: one open claim written ``age`` seconds before the sweep."""
        return (mock.patch("agentos.storage.pipeline_restart.claimed_at",
                           side_effect=lambda service, run_id: None if age is None else self.clock - age),
                mock.patch("agentos.storage.pipeline_restart.settle_stalled", return_value=list(settled)))

    def test_a_fresh_retry_claim_restarts_the_idle_clock(self):
        # 2026-11-10: a retry claimed eight minutes earlier was parked on the prior attempt's idle time.
        self.seed()
        at, settle = self.claimed(360)
        with at, settle as settled:
            self.sweep()
        self.assertEqual(self.row()["state"], "VERIFYING")
        self.assertIsNone(self.row()["blocked_reason"])
        settled.assert_not_called()

    def test_a_stall_past_the_claim_parks_the_build_and_settles_the_claim(self):
        # The first native pass also walks the full-sweep backlog, which visits
        # this open Build a second time; later passes visit it once.
        self.clock = datetime.now(timezone.utc).timestamp()
        self.sweep()
        self.seed()
        at, settle = self.claimed(361)
        with at, settle as settled:
            self.sweep()
        self.assertEqual(self.row()["state"], "RECOVERY_REQUIRED")
        settled.assert_called_once_with(self.service, self.mission.id, self.run.id,
                                        quiet_seconds=360, now=self.clock)

    def test_a_build_already_parked_by_the_sweep_has_its_open_claim_settled_once_quiet(self):
        self.seed()
        self.sweep()
        version = self.row()["workflow_version"]
        for age, live, calls in ((None, False, 0), (360, False, 0), (361, True, 0), (361, False, 1)):
            with self.subTest(age=age, live=live):
                at, settle = self.claimed(age)
                with at, settle as settled:
                    self.assertEqual(self.sweep(live=live), [])
                self.assertEqual(settled.call_count, calls)
                self.assertEqual((self.row()["state"], self.row()["workflow_version"]),
                                 ("RECOVERY_REQUIRED", version))

    def test_a_build_parked_for_another_reason_has_its_open_claim_settled_once_quiet(self):
        """A retried Build that parks on its own failure still holds the retry's claim."""
        self.seed()
        self.service._observe(self.mission.id, "RECOVERY_REQUIRED", trigger="inspection_failed",
                              cursor=self.service._cursor_for(self.mission.id, self.row()),
                              blocked="verification.check_cell_unavailable: check_cell.machine_lost")
        version = self.row()["workflow_version"]
        for age, live, calls in ((None, False, 0), (360, False, 0), (361, True, 0), (361, False, 1)):
            with self.subTest(age=age, live=live):
                at, settle = self.claimed(age)
                with at, settle as settled:
                    self.assertEqual(self.sweep(live=live), [])
                self.assertEqual(settled.call_count, calls)
                row = self.row()
                self.assertEqual((row["state"], row["workflow_version"]), ("RECOVERY_REQUIRED", version))
                self.assertTrue(row["blocked_reason"].startswith("verification.check_cell_unavailable"))

    def unanswered(self, *, expected=600, since=902, second=False):
        """One dispatched command whose intent expects ``expected`` seconds, with no result."""
        for command_id in (["cmd", "next"] if second else ["cmd"]):
            data = {} if command_id == "next" or expected is None else {"expected_duration_seconds": expected}
            self.service._event(self.run.id, "verification.command.intent",
                                {"operation_id": "op", "command_id": command_id, "data": data})
            self.service._event(self.run.id, "verification.command.dispatch",
                                {"operation_id": "op", "command_id": command_id})
        latest = max(node.created_at for node in self.events("verification.command.dispatch"))
        self.clock = parse_timestamp(latest).timestamp() + since

    def test_a_command_that_never_returned_recovers_after_its_own_deadline(self):
        # The waiter's deadline (600 s) outlasts the Mission timeout (60 s) and governs.
        self.unanswered()
        self.sweep()
        self.assertEqual(self.row()["state"], "RECOVERY_REQUIRED")
        self.assertEqual(self.row()["blocked_reason"], "verification stalled: no live operation "
                         "for 902 seconds, and a command never returned its result")

    def test_a_command_that_never_returned_waits_while_it_could_still_answer(self):
        for changes, live in (({"since": 899}, False), ({}, True), ({"expected": None}, False),
                              ({"expected": True}, False), ({"second": True}, False)):
            with self.subTest(changes=changes, live=live):
                self.setUp()
                self.unanswered(**changes)
                self.sweep(live=live)
                self.assertEqual(self.row()["state"], "VERIFYING")
                self.assertIsNone(self.row()["blocked_reason"])

    def test_a_command_announced_but_never_sent_recovers_after_the_mission_timeout(self):
        # 2026-11-06: an advance died between the setup intent and its dispatch.
        # Nothing was sent, so the intent's own 600 seconds hold nothing.
        for since, live, state in ((362, False, "RECOVERY_REQUIRED"), (359, False, "VERIFYING"),
                                   (362, True, "VERIFYING")):
            with self.subTest(since=since, live=live):
                self.setUp()
                self.service._event(self.run.id, "verification.command.intent", {
                    "operation_id": "op", "command_id": "setup", "data": {"expected_duration_seconds": 600}})
                [intent] = self.events("verification.command.intent")
                self.clock = parse_timestamp(intent.created_at).timestamp() + since
                self.sweep(live=live)
                self.assertEqual(self.row()["state"], state)
                if state == "RECOVERY_REQUIRED":
                    self.assertEqual(self.row()["blocked_reason"],
                                     "verification stalled: no live operation for 362 seconds")

    def entered(self, at):
        """Record the transition that put this Mission in its current state at ``at``."""
        event = self.graph.put_node("Event", {
            "kind": "workflow.transition", "state": self.STATE, "trigger": "verify_begin",
            "at": at.strftime("%Y-%m-%dT%H:%M:%S.000Z")}, {"creator": "test"})
        self.graph.put_edge(self.mission.id, event.id, "produced")
        self.clock = at.timestamp()

    def test_an_advance_that_died_before_any_command_recovers_after_the_mission_timeout(self):
        # 2026-11-08: the Driver advance failed right after verify_begin; no
        # verification Event followed, so no waiter could ever give up.
        start = datetime(2026, 11, 8, 5, 59, 37, tzinfo=timezone.utc)
        for since, live, state in ((362, False, "RECOVERY_REQUIRED"), (359, False, "VERIFYING"),
                                   (362, True, "VERIFYING")):
            with self.subTest(since=since, live=live):
                self.setUp()
                self.entered(start)
                self.clock += since
                self.sweep(live=live)
                self.assertEqual(self.row()["state"], state)
                if state == "RECOVERY_REQUIRED":
                    self.assertEqual(self.row()["blocked_reason"],
                                     "verification stalled: no live operation for 362 seconds")

    def test_an_unannounced_pipeline_counts_from_its_latest_event(self):
        start = datetime(2026, 11, 8, 5, 59, 37, tzinfo=timezone.utc)
        self.entered(start)
        with mock.patch("agentos.storage.graph.utc_now",
                        return_value=(start + timedelta(seconds=300)).strftime("%Y-%m-%dT%H:%M:%S.000Z")):
            self.service._event(self.run.id, "verification.security_scanned", {})
        self.clock = start.timestamp() + 362
        self.sweep()
        self.assertEqual(self.row()["state"], "VERIFYING")

    def test_a_resumed_pipeline_restarts_the_idle_clock(self):
        self.seed()
        last = parse_timestamp(max(node.created_at for node in self.events("verification.command.dispatch")))
        resumed_at = (last + timedelta(seconds=300)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        with mock.patch("agentos.storage.graph.utc_now", return_value=resumed_at):
            self.service._event(self.run.id, "recovery.pipeline_resumed", {})
        self.sweep()
        self.assertEqual(self.row()["state"], "VERIFYING")

    def test_reviewing_also_recovers(self):
        self.seed()
        self.service._observe(self.mission.id, "REVIEWING", trigger="review_begin")
        self.sweep()
        self.assertEqual(self.row()["state"], "RECOVERY_REQUIRED")

    def test_failed_delivery_after_recorded_review_recovers_on_the_first_quiet_sweep(self):
        self.setUp(timeout=5400)
        start = datetime(2030, 1, 1, tzinfo=timezone.utc)
        binding = {"head_commit": "b" * 40, "manifest_digest": "m" * 64}
        with mock.patch("agentos.storage.graph.utc_now", return_value=start.isoformat()):
            self.seed()  # Earlier, settled verification must not retain the 5400-second timeout.
            evidence = self.graph.put_node("Evidence", {**binding, "passed": True}, {"creator": "test"})
            self.graph.put_edge(self.run.id, evidence.id, "produced")
            self.service._observe(self.mission.id, "REVIEWING", trigger="review_begin")
            self.service._event(self.run.id, "verification.review_started", {})
            claim = self.graph.put_node("Receipt", {
                "effect": "restart_recovery", "mission": self.mission.id, "run": self.run.id,
                "action": "retry_pipeline", "host": str(self.service.registry.host),
                "epoch": self.service.registry.epoch, "workflow_version": self.row()["workflow_version"],
            }, {"creator": "test"})
            self.graph.put_edge(claim.id, self.run.id, "receipt_of")

        def returned_review_then_delivery():
            self.reviews += 1
            recovery.persist_review(self.service, self.run, {
                **binding, "approve": True, "outcome": "approved", "blockers": [],
            }, {"creator": "overseer"}, review_id="01REVIEWDELIVERYSTALL00000")
            self.assertTrue(advance_live(self.run.id))
            self.service._deliver(self.mission.id, self.run, mock.Mock(), binding["head_commit"], {})

        completed = start + timedelta(seconds=100)
        with mock.patch("agentos.storage.graph.utc_now", return_value=completed.isoformat()), \
                mock.patch.object(self.service, "_deliver", side_effect=RuntimeError("delivery advance died")) as deliver:
            with self.assertRaisesRegex(RuntimeError, "delivery advance died"):
                self.pipeline(after=returned_review_then_delivery)
        self.assertFalse(advance_live(self.run.id))
        self.assertEqual(self.row()["state"], "REVIEWING")
        for age in (899, 900):
            self.clock = completed.timestamp() + age
            self.sweep()
            self.assertEqual(self.row()["state"], "REVIEWING")
        self.clock = completed.timestamp() + 901
        self.assertEqual(self.sweep(), [{"mission_id": self.mission.id, "state": "RECOVERY_REQUIRED"}])
        recovered = self.row()
        self.assertEqual(recovered["blocked_reason"], "verification stalled: no live operation for 901 seconds")
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.row()["workflow_version"], recovered["workflow_version"])
        results = [node for node in self.graph.nodes_of_type("Receipt", limit=100)
                   if node.payload.get("effect") == "restart_recovery_result"
                   and node.payload.get("claim_id") == claim.id]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].payload["settled_by"], "stalled_verification")
        self.assertEqual((deliver.call_count, self.verifications, self.reviews), (1, 1, 1))

    def dead_advance(self, *, state="VERIFYING", prior_events=()):
        self.setUp(timeout=5400)
        start = datetime(2030, 1, 1, tzinfo=timezone.utc)
        with mock.patch("agentos.storage.graph.utc_now", return_value=(start - timedelta(seconds=1)).isoformat()):
            for kind in prior_events:
                self.service._event(self.run.id, kind, {"operation_id": "op", "command_id": "cmd"})
        if state == "REVIEWING":
            self.service._observe(self.mission.id, state, trigger="review_begin")
        with mock.patch.object(self, "STATE", state):
            self.entered(start)
        return start

    def test_dead_advance_parks_after_900_seconds_in_either_state(self):
        for state in ("VERIFYING", "REVIEWING"):
            for since, expected in ((899, state), (900, state), (901, "RECOVERY_REQUIRED")):
                with self.subTest(state=state, since=since):
                    self.dead_advance(state=state)
                    self.clock += since
                    self.sweep()
                    self.assertEqual(self.row()["state"], expected)
                    if expected == "RECOVERY_REQUIRED":
                        self.assertEqual(self.row()["blocked_reason"],
                                         "verification stalled: no live operation for 901 seconds")

    def test_verification_events_before_entry_do_not_delay_a_dead_advance(self):
        for state in ("VERIFYING", "REVIEWING"):
            with self.subTest(state=state):
                self.dead_advance(state=state, prior_events=(
                    "verification.command.intent", "verification.command.dispatch",
                    "verification.command.result", "verification.review_started"))
                self.clock += 901
                self.sweep()
                self.assertEqual(self.row()["state"], "RECOVERY_REQUIRED")
                self.assertTrue(self.row()["blocked_reason"].startswith(
                    "verification stalled: no live operation"))

    def test_live_supervisor_claim_or_advance_protects_a_dead_advance(self):
        for state in ("VERIFYING", "REVIEWING"):
            for protection in ("supervisor", "claim", "advance"):
                with self.subTest(state=state, protection=protection):
                    self.dead_advance(state=state)
                    self.clock += 901
                    at, settle = self.claimed(899 if protection == "claim" else None)
                    with at, settle as settled, (advancing(self.run.id)
                                                 if protection == "advance" else nullcontext()):
                        self.sweep(live=protection == "supervisor")
                    self.assertEqual(self.row()["state"], state)
                    self.assertIsNone(self.row()["blocked_reason"])
                    settled.assert_not_called()
                    if protection == "advance":
                        self.sweep()
                        self.assertEqual(self.row()["state"], "RECOVERY_REQUIRED")

    def test_any_verification_event_in_the_attempt_keeps_the_long_quiet_rule(self):
        for state in ("VERIFYING", "REVIEWING"):
            for kind in ("verification.command.intent", "verification.command.dispatch",
                         "verification.review_started", "verification.security_scanned"):
                with self.subTest(state=state, kind=kind):
                    start = self.dead_advance(state=state)
                    with mock.patch("agentos.storage.graph.utc_now", return_value=start.isoformat()):
                        self.service._event(self.run.id, kind, {"operation_id": "op", "command_id": "cmd"})
                    self.clock += 901
                    self.sweep()
                    self.assertEqual(self.row()["state"], state)

    def test_a_resume_starts_a_fresh_dead_advance_attempt(self):
        for since, expected in ((899, "VERIFYING"), (901, "RECOVERY_REQUIRED")):
            with self.subTest(since=since):
                start = self.dead_advance(prior_events=("verification.security_scanned",))
                with mock.patch("agentos.storage.graph.utc_now", return_value=(start + timedelta(seconds=1)).isoformat()):
                    self.service._event(self.run.id, "verification.security_scanned", {})
                resumed = start + timedelta(seconds=1000)
                with mock.patch("agentos.storage.graph.utc_now", return_value=resumed.isoformat()):
                    self.service._event(self.run.id, "recovery.pipeline_resumed", {})
                self.clock = resumed.timestamp() + since
                self.sweep()
                self.assertEqual(self.row()["state"], expected)

    def test_an_unanswered_prior_command_keeps_the_long_quiet_rule(self):
        self.dead_advance(prior_events=("verification.command.intent", "verification.command.dispatch"))
        self.clock += 901
        self.sweep()
        self.assertEqual(self.row()["state"], "VERIFYING")

    def test_advancing_tracks_nested_overlapping_threads_and_releases_on_error(self):
        entered, release = threading.Event(), threading.Event()

        def overlap():
            with advancing(self.run.id):
                entered.set()
                release.wait(timeout=5)

        thread = threading.Thread(target=overlap)
        try:
            with advancing(self.run.id):
                with self.assertRaisesRegex(RuntimeError, "advance failed"):
                    with advancing(self.run.id):
                        raise RuntimeError("advance failed")
                self.assertTrue(advance_live(self.run.id))
                self.assertFalse(advance_live("another-run"))
                thread.start()
                self.assertTrue(entered.wait(timeout=5))
            self.assertTrue(advance_live(self.run.id))
        finally:
            release.set()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(advance_live(self.run.id))

    def test_verify_and_review_holds_the_run_and_releases_on_each_exit(self):
        for outcome in ("returned", "raised", "incomplete"):
            with self.subTest(outcome=outcome):
                def inspect(*args, **kwargs):
                    self.assertTrue(advance_live(self.run.id))
                    return "b" * 40

                def verify(*args, **kwargs):
                    self.assertTrue(advance_live(self.run.id))
                    if outcome == "raised":
                        raise ValueError("verification failed")

                incomplete = {"reason": "incomplete", "detail": "unfinished", "blocked": "unfinished"}
                manager = mock.Mock(observe_head=mock.Mock(side_effect=inspect))
                with mock.patch.object(MissionService, "_verify_and_review_inner", side_effect=verify) as inner, \
                        mock.patch.object(MissionService, "_record_executor_decision_ledger", side_effect=inspect), \
                        mock.patch("agentos.service.executor_incomplete_observation",
                                   return_value=incomplete if outcome == "incomplete" else None), \
                        mock.patch("agentos.service.corrective_replan_mod.record_executor_incomplete",
                                   side_effect=inspect), \
                        (self.assertRaisesRegex(ValueError, "verification failed")
                         if outcome == "raised" else nullcontext()):
                    self.service._verify_and_review(self.mission.id, self.run, mock.Mock(), manager)
                self.assertEqual(inner.call_count, 0 if outcome == "incomplete" else 1)
                self.assertFalse(advance_live(self.run.id))


class SelectionRecordRecoveryTest(PipelineFixture):
    def test_selection_record_survives_one_rolled_back_attempt(self):
        later = []
        self.pipeline(contention=self.contention(blocked=1), after=lambda: later.append(1))
        self.assertEqual(len(self.events(SELECTED)), 1)
        self.assertEqual((self.verifications, later, self.cards()), (1, [1], []))
        self.assertEqual(self.row()["state"], "VERIFYING")

    def test_exhausted_selection_record_stops_and_offers_existing_choice(self):
        later = []
        self.pipeline(contention=self.contention(blocked=3), after=lambda: later.append(1))
        # Nothing that depends on the selection record ran, and nothing was replayed.
        self.assertEqual((self.verifications, later, self.events(SELECTED)), (1, [], []))
        [card] = self.cards()
        self.assertEqual(card.payload["options"], ["resume", "defer", "abandon"])
        self.assertNotIn("restarted", card.payload["why_now"])
        self.assertIn("verification selection record", card.payload["why_now"])
        [event] = self.events(recovery.INTERRUPTED)
        details = event.payload["recovery"]
        self.assertEqual((details["stage"], details["outcome"], details["attempts"]),
                         ("verification_selection", "rolled_back", 3))
        self.assertTrue(details["retry_budget_exhausted"])
        self.assertFalse(details["restart_observed"])
        status = self.service.mission_status(self.mission.id)
        self.assertEqual(status["recovery_hint"]["label"], "Pipeline interrupted")
        self.assertIn("retry budget is exhausted after 3 attempts", status["recovery_hint"]["reason"])
        self.assertIn(self.LOCKED, status["recovery_hint"]["reason"])
        self.assertIn(self.LOCKED, self.row()["blocked_reason"])
        # Repeated observation reads state; it neither writes nor re-runs anything.
        before = len(self.graph.nodes_of_type("Event", limit=500))
        for _ in range(3):
            self.service.show(self.mission.id)
            self.service.poll(mission_id=self.mission.id)
        self.assertEqual(len(self.graph.nodes_of_type("Event", limit=500)), before)
        self.assertEqual((self.verifications, len(self.cards())), (1, 1))

    def test_uncertain_selection_commit_is_reobserved_not_assumed_absent(self):
        @contextmanager
        def fault_once():
            with self.commit_fault(committed=False):
                yield

        class Fault:
            def __enter__(inner):
                inner.cm = fault_once()
                inner.cm.__enter__()

            def __exit__(inner, *exc):
                inner.cm.__exit__(*exc)
        self.pipeline(contention=Fault())
        self.assertEqual(self.events(SELECTED), [])
        [event] = self.events(recovery.INTERRUPTED)
        self.assertTrue(event.payload["recovery"]["uncertain"])
        self.assertEqual(event.payload["recovery"]["attempts"], 1)
        self.assertIn("could not confirm", self.service.recovery_hint(self.mission.id)["reason"])

    def test_same_stage_reports_append_changed_evidence_and_skip_identical_ones(self):
        self.pipeline(contention=self.contention(blocked=3))
        [card] = self.cards()
        version = self.row()["workflow_version"]
        other = {"commands": [["python3", "-m", "unittest", "tests.other"]]}

        def report(fault=None, detail=None):
            with fault or nullcontext(), recovery.interruption(self.service, self.mission.id, self.run):
                self.service._event(self.run.id, SELECTED, detail or {"commands": [["python3", "-m", "unittest"]]})
        report()  # The exhausted record observed again: identical evidence adds nothing.
        report(self.commit_fault(committed=False), other)  # Same stage, new evidence.
        report(detail=other)  # Re-observing the uncertain record adds nothing either.
        first, second = sorted(self.events(recovery.INTERRUPTED), key=lambda node: (node.created_at, node.id))
        fields = ("stage", "outcome", "committed", "uncertain", "attempts", "retry_budget_exhausted")
        self.assertEqual(tuple(first.payload["recovery"][field] for field in fields),
                         ("verification_selection", "rolled_back", False, False, 3, True))
        self.assertEqual(tuple(second.payload["recovery"][field] for field in fields),
                         ("verification_selection", "uncertain", None, True, 1, False))
        self.assertIn(self.LOCKED, first.payload["recovery"]["error"])
        self.assertIn(self.LOST, second.payload["recovery"]["error"])
        # One owner choice, still unanswered, under the same workflow version.
        self.assertEqual([node.id for node in self.cards()], [card.id])
        self.assertEqual(self.graph.neighbors(card.id, edge_type="answers", direction="in"), [])
        self.assertEqual(self.row()["workflow_version"], version)
        self.assertIn("could not confirm", self.service.recovery_hint(self.mission.id)["reason"])
        self.assertIn("could not confirm", self.row()["blocked_reason"])
        self.assertEqual((self.verifications, self.events(SELECTED)), (1, []))

    def command(self, state, trigger):
        return lambda: self.service._command(self.mission.id, state, trigger=trigger,
                                             cursor=self.service._cursor(self.mission.id))

    def test_cancellation_between_attempts_rejects_the_retry(self):
        with mock.patch.object(self.service, "_worktree_manager", return_value=mock.Mock()), \
                self.assertRaises(ServiceError) as caught:
            self.pipeline(contention=self.contention(blocked=1, change=self.command("CANCELLED", "cancel")))
        self.assertEqual(caught.exception.code, "pipeline.journal_binding_changed")
        self.assertEqual((self.events(SELECTED), self.cards(), self.row()["state"]), ([], [], "CANCELLED"))

    def test_stale_workflow_version_rejects_the_retry(self):
        with self.assertRaises(ServiceError) as caught:
            self.pipeline(contention=self.contention(
                blocked=1, change=self.command("VERIFYING", "retry_pipeline")))
        self.assertEqual(caught.exception.code, "pipeline.journal_binding_changed")
        self.assertEqual((self.events(SELECTED), self.cards()), ([], []))

    def test_fenced_worker_epoch_is_not_retried_or_offered(self):
        attempts = []

        @contextmanager
        def fenced():
            attempts.append(1)
            raise StorageError("storage.startup_worker_fenced")
            yield
        self.graph.transaction = fenced
        try:
            with self.assertRaises(StorageError):
                self.pipeline()
        finally:
            del self.graph.transaction
        self.assertEqual((len(attempts), self.events(SELECTED), self.cards()), (1, [], []))


class PipelineFallbackRecoveryTest(PipelineFixture):
    def exhausted_selection_before_restart(self):
        # The interruption was journaled, but its recovery card could not be
        # offered before the process stopped. Startup must use that evidence.
        with mock.patch.object(self.service.delivery, "_pipeline_recovery_decision",
                               side_effect=StorageError("storage.pipeline_choice_worker_fenced")), \
                redirect_stderr(io.StringIO()):
            self.pipeline(contention=self.contention(blocked=3))
        [event] = self.events(recovery.INTERRUPTED)
        self.assertEqual(self.cards(), [])
        recovery._unrecorded.clear()
        recovery._attempts.clear()
        self.service = self.make_service()
        return event.payload["recovery"]

    def test_startup_fallback_uses_recorded_selection_interruption(self):
        details = self.exhausted_selection_before_restart()
        row = self.row()
        with mock.patch.object(self.service, "_verify_and_review") as verify:
            result = recovery.fallback(self.service, row, "storage.pipeline_restart_unsettled")
        verify.assert_not_called()
        [card] = self.cards()
        self.assertEqual(result["action"], "decision_requested")
        self.assertEqual(result["decision_id"], card.id)
        self.assertEqual(card.payload["interruption"], details)
        self.assertNotIn("interruption", row)  # The caller's row is unchanged.
        for copy in (card.payload["why_now"], self.row()["blocked_reason"]):
            self.assertEqual(copy, recovery.interruption_copy(details))
            self.assertIn("verification selection record", copy)
            self.assertIn(self.LOCKED, copy)
            self.assertIn("retry budget is exhausted after 3 attempts", copy)
            self.assertNotIn("restarted", copy)
        self.assertEqual((self.verifications, self.events(SELECTED)), (1, []))

    def test_repeated_startup_fallback_adds_no_card_event_or_verification(self):
        self.exhausted_selection_before_restart()
        with mock.patch.object(self.service, "_verify_and_review") as verify:
            first = recovery.fallback(self.service, self.row(), "storage.pipeline_restart_unsettled")
            before = [(node.id, node.digest) for node in self.graph.nodes_of_type("Event", limit=500)]
            second = recovery.fallback(self.service, self.row(), "storage.pipeline_restart_unsettled")
        verify.assert_not_called()
        self.assertEqual(second["action"], "decision_already_recorded")
        self.assertEqual(second["decision_id"], first["decision_id"])
        self.assertEqual([card.id for card in self.cards()], [first["decision_id"]])
        self.assertEqual([(node.id, node.digest) for node in self.graph.nodes_of_type("Event", limit=500)], before)
        self.assertEqual(self.verifications, 1)

    def test_startup_fallback_without_interruption_keeps_restart_copy(self):
        with mock.patch.object(self.service, "_verify_and_review") as verify:
            result = recovery.fallback(self.service, self.row(), "storage.pipeline_restart_unsettled")
        verify.assert_not_called()
        [card] = self.cards()
        self.assertEqual(result["action"], "decision_requested")
        self.assertIn("Agent OS restarted", card.payload["why_now"])
        self.assertNotIn("interruption", card.payload)
        self.assertEqual((self.row()["state"], self.verifications), ("VERIFYING", 0))


class ReviewPersistenceRecoveryTest(PipelineFixture):
    STATE = "REVIEWING"

    def review_result(self):
        """The returned provider result; the provider is called exactly once per scenario."""
        self.reviews += 1
        return {"approve": True, "blockers": [], "notes": "ok", "manifest_digest": "m" * 64,
                "head_commit": "b" * 40, "outcome": "approved"}

    def persist(self, payload, review_id="01REVIEWRECOVERY000000000"):
        with recovery.interruption(self.service, self.mission.id, self.run):
            return recovery.persist_review(self.service, self.run, payload,
                                           {"creator": "overseer", "model": "codex"}, review_id=review_id)

    def test_returned_review_survives_retry_without_another_provider_call(self):
        payload = self.review_result()
        with self.contention(blocked=2) as contention:
            review = self.persist(payload)
        self.assertEqual(contention.attempts, 3)
        self.assertEqual(self.reviews, 1)
        self.assertEqual(dict(review.payload), payload)
        self.assertEqual(self.service._approved_review_digest(self.run.id), "m" * 64)

    def test_unavailable_review_never_becomes_an_approved_review(self):
        payload = self.review_result()
        with self.contention(blocked=3):
            review = self.persist(payload, review_id="01REVIEWEXHAUSTED00000000")
        self.assertIsNone(review)
        self.assertEqual(self.reviews, 1)
        self.assertEqual(self.graph.nodes_of_type("Review", limit=10), [])
        self.assertIsNone(self.service._approved_review_digest(self.run.id))
        [card] = self.cards()
        self.assertIn("returned review", card.payload["why_now"])
        self.assertEqual(self.row()["state"], "REVIEWING")
        # A duplicate persistence request shares the exhausted budget.
        again = self.persist(payload, review_id="01REVIEWEXHAUSTED00000000")
        self.assertIsNone(again)
        self.assertEqual((self.graph.nodes_of_type("Review", limit=10), self.reviews), ([], 1))
        self.assertEqual((len(self.cards()), len(self.events(recovery.INTERRUPTED))), (1, 1))

    def test_uncertain_review_commit_reuses_only_the_identical_stored_review(self):
        payload = self.review_result()
        with self.commit_fault(committed=True):
            review = self.persist(payload, review_id="01REVIEWCOMMITTED00000000")
        self.assertEqual(review.id, "01REVIEWCOMMITTED00000000")
        self.assertEqual(len(self.graph.nodes_of_type("Review", limit=10)), 1)
        with self.commit_fault(committed=False):
            lost = self.persist(self.review_result(), review_id="01REVIEWUNCERTAIN00000000")
        self.assertIsNone(lost)
        self.assertEqual(self.reviews, 2)
        self.assertIsNone(self.graph.get("01REVIEWUNCERTAIN00000000"))
        [event] = self.events(recovery.INTERRUPTED)
        self.assertTrue(event.payload["recovery"]["uncertain"])

    def test_moved_review_stage_rejects_the_retry(self):
        move = lambda: self.service._command(  # noqa: E731
            self.mission.id, "VERIFYING", trigger="retry_pipeline", cursor=self.service._cursor(self.mission.id))
        payload = self.review_result()
        with self.assertRaises(ServiceError) as caught, self.contention(blocked=1, change=move):
            self.persist(payload, review_id="01REVIEWSTALE000000000000")
        self.assertEqual(caught.exception.code, "pipeline.journal_binding_changed")
        self.assertEqual((self.graph.nodes_of_type("Review", limit=10), self.reviews), ([], 1))


class ManifestWriteBoundaryTest(Fixture):
    """First publication through the bound service, refused at the write boundary.

    The Mission carries a real approval for its base, and the Run's worktree is
    a real repository, so the existing authority and candidate guards decide.
    """

    def git(self, *args):
        import subprocess
        return subprocess.run(["git", "-C", str(self.worktree), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, text):
        (self.worktree / "seed.txt").write_text(text)
        self.git("add", "seed.txt")
        self.git("-c", "user.name=Boundary Test", "-c", "user.email=boundary@example.invalid",
                 "commit", "-q", "-m", text.strip())
        return self.git("rev-parse", "HEAD")

    def setUp(self) -> None:
        super().setUp()
        self.service = self.make_service()
        self.worktree = self.root.resolve() / "worktree"
        self.worktree.mkdir()
        self.git("init", "-q")
        self.base = self.commit("base\n")
        self.head = self.commit("head\n")
        payload = {"goal": "publish at the boundary", "engine": "codex",
                   "repository": {"root": str(self.worktree), "base_commit": self.base}}
        self.mission = NativeCase.mission(self, "manifest-boundary", goal=payload.pop("goal"), payload=payload)
        payload = dict(self.mission.payload)
        self.decision = self.graph.put_node("Decision", {"title": "approve", "mission_digest": mission_digest(payload)},
                                            {"creator": "test"})
        self.graph.put_edge(self.decision.id, self.mission.id, "decides")
        self.digest = mission_digest(payload)
        self.run = self.graph.put_node("Run", {
            "engine": "codex", "run_dir": str(self.root / "run"),
            "allocation": {"run_id": "r", "repository_root": str(self.worktree), "base_commit": self.base,
                           "branch_name": "agentos/r", "worktree_path": str(self.worktree), "created_at": "now"},
        }, {"creator": "test", "mission": self.mission.id})
        self.graph.put_edge(self.mission.id, self.run.id, "executed_as")
        self.drive(self.mission.id, "VERIFYING", run_id=self.run.id)
        self.downstream = []

    def approve(self):
        answer = self.graph.put_node("Answer", {"choice": "approve", "digest": self.digest,
                                                "base_commit": self.base}, {"creator": "owner"})
        self.graph.put_edge(answer.id, self.decision.id, "answers")
        return answer

    def publish(self, interleaved=None):
        """Publish the real manifest, then the stages that depend on it."""
        from agentos.manifest import generate_manifest, manifest_observation_payload
        detail = manifest_observation_payload(generate_manifest(self.worktree, self.base, self.head), {})
        with interleaved or nullcontext():
            self.service._event(self.run.id, recovery.MANIFEST_EVENT, detail)
        self.downstream.extend(["verification", "review", "delivery"])

    def manifests(self):
        return self.graph.produced_events(self.run.id, kind=recovery.MANIFEST_EVENT)

    def test_first_attempt_without_valid_authority_publishes_nothing(self):
        for reason in ("missing", "revoked"):
            with self.subTest(reason=reason):
                recovery._attempts.clear()
                if reason == "revoked":
                    self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
                                                    "approving_answer_id": self.approve().id}, {"creator": "owner"})
                with self.assertRaises(ServiceError) as caught:
                    self.publish()
                self.assertEqual((caught.exception.code, caught.exception.detail),
                                 ("pipeline.manifest_publication_refused", "manifest:authority"))
                self.assertEqual((self.manifests(), self.downstream, recovery._attempts), ([], [], {}))

    def test_changes_after_validation_are_refused_inside_the_write(self):
        def revoke():
            current = self.service._delivery_approval(self.mission.id, dict(self.mission.payload))
            self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
                                            "approving_answer_id": current.id}, {"creator": "owner"})

        def epoch():
            self.service.registry.epoch += 1

        def version():
            self.service._command(self.mission.id, "VERIFYING", trigger="retry_pipeline",
                                  cursor=self.service._cursor(self.mission.id))

        def moved():
            self.commit("moved\n")
        cases = (("authority", revoke), ("authority", self.approve), ("epoch", epoch),
                 ("workflow_version", version), ("candidate", moved))
        current_epoch = self.service.registry.epoch
        for field, change in cases:
            with self.subTest(field=field, change=change.__name__):
                recovery._attempts.clear()
                # The native write checks the worker fence, so an earlier case's epoch change is undone.
                self.service.registry.epoch = current_epoch
                self.approve()
                with self.assertRaises(ServiceError) as caught:
                    self.publish(self.contention(blocked=0, change=change))
                self.assertEqual((caught.exception.code, caught.exception.detail),
                                 ("pipeline.journal_binding_changed", f"manifest:{field}"))
                self.assertEqual((self.manifests(), self.downstream, self.events_interrupted()), ([], [], []))

    def events_interrupted(self):
        return self.graph.produced_events(self.run.id, kind=recovery.INTERRUPTED)

    def test_unchanged_valid_authority_publishes_once(self):
        approval = self.approve()
        self.publish(self.contention(blocked=0, change=lambda: None))
        self.publish()  # A duplicate reuses the exact durable record.
        [manifest] = self.manifests()
        binding = manifest.payload["publication"]
        self.assertEqual((binding["authority"], binding["mission"], binding["run"], binding["base_commit"],
                          binding["head_commit"]), (approval.id, self.mission.id, self.run.id, self.base, self.head))
        self.assertEqual((self.downstream.count("delivery"), recovery._attempts), (2, {}))


class SqliteSnapshotOperationRefusalTest(Fixture):
    """A SQLite report snapshot is refused native verification identity
    before any write."""

    def setUp(self) -> None:
        super().setUp()
        from agentos.storage.report_snapshot import export_snapshot
        path = self.root / "report.sqlite3"
        export_snapshot(None, path, graph=self.graph)
        self.snapshot = Graph.open_readonly(path)
        self.addCleanup(self.snapshot.close)

    def test_portable_graph_cannot_supply_native_execution_identity(self):
        # The refusal reads only service.graph, so a minimal service carries
        # the snapshot here.
        service = types.SimpleNamespace(graph=self.snapshot)
        before = self.snapshot.mutation_token()
        with self.assertRaises(ServiceError) as caught:
            recovery.VerificationOperation(service, "run-1")
        self.assertEqual(caught.exception.code, "verification.operation_native_required")
        self.assertEqual(self.snapshot.mutation_token(), before)

    def test_observer_requires_native_identity_and_has_no_execution_entry_point(self):
        service = types.SimpleNamespace(graph=self.snapshot)
        before = self.snapshot.mutation_token()
        with self.assertRaises(ServiceError) as caught:
            recovery.VerificationObservation(service, "run-1", "operation-1")
        self.assertEqual(caught.exception.code, "verification.operation_native_required")
        for method in ("claim_dispatch", "require_execution_authority", "record"):
            self.assertFalse(hasattr(recovery.VerificationObservation, method))
        self.assertEqual(self.snapshot.mutation_token(), before)


class VerificationOperationAdmissionTest(unittest.TestCase):
    def test_outer_transaction_is_refused_before_run_or_provider_access(self):
        from agentos.storage.project_graph import ProjectGraph
        graph = mock.Mock(spec=ProjectGraph)
        graph.database = types.SimpleNamespace(transaction_active=True)
        service = types.SimpleNamespace(graph=graph)
        with self.assertRaises(ServiceError) as caught:
            recovery.VerificationOperation(service, "run-1")
        self.assertEqual(caught.exception.code, "verification.operation_outer_transaction")
        graph.transaction.assert_not_called()
        with self.assertRaises(ServiceError) as caught:
            recovery.VerificationObservation(service, "run-1", "operation-1")
        self.assertEqual(caught.exception.code, "verification.operation_outer_transaction")
        graph.transaction.assert_not_called()

    def test_collection_authority_and_machine_record_refuse_outer_transactions_before_access(self):
        from agentos.storage.project_graph import ProjectGraph
        graph = mock.Mock(spec=ProjectGraph)
        graph.database = types.SimpleNamespace(transaction_active=True)
        observer = object.__new__(recovery.VerificationObservation)
        observer.graph = graph
        observer.service = types.SimpleNamespace(graph=graph)
        for action in (observer.require_collection_authority, lambda: observer.record_machine({"machine_id": "cell"})):
            with self.assertRaises(ServiceError) as caught:
                action()
            self.assertEqual(caught.exception.code, "verification.operation_outer_transaction")
        graph.transaction.assert_not_called()
        graph.get.assert_not_called()


class ReviewingCancellationTest(PipelineFixture):
    STATE = "REVIEWING"

    def test_recorded_review_without_live_advance_can_be_cancelled(self):
        review = recovery.persist_review(self.service, self.run, {
            "head_commit": "b" * 40, "manifest_digest": "m" * 64,
            "approve": True, "outcome": "approved", "blockers": [],
        }, {"creator": "overseer"}, review_id="01REVIEWCANCELLATION000000")
        self.assertFalse(advance_live(self.run.id))
        response = self.service.cancel(self.mission.id, reason="retire reviewed build")
        self.assertEqual(response["state"], "CANCELLED")
        self.assertEqual(self.row()["state"], "CANCELLED")
        self.assertEqual(self.service.show(self.mission.id)["state"], "CANCELLED")
        self.assertEqual(self.graph.require(review.id), review)

    def test_invalid_states_refuse_cancellation_without_changing_workflow(self):
        for state in ("VERIFYING", "CANCELLED", "ALREADY_SATISFIED", "MERGED"):
            with self.subTest(state=state):
                mission = NativeCase.mission(self, f"cancel-invalid-{state.lower()}", goal="invalid cancellation")
                self.drive(mission.id, state, run_id=self.run.id)
                before = self.service._mission_row(mission.id)
                with self.assertRaises(ServiceError) as caught:
                    self.service.cancel(mission.id, reason="must be refused")
                self.assertEqual(caught.exception.code, "cancel.state_invalid")
                self.assertEqual(caught.exception.detail, state)
                self.assertEqual(self.service._mission_row(mission.id), before)


class CommittedActionResponseTest(PipelineFixture):
    REGISTERED_RUN = True

    def mission_in(self, state):
        mission = NativeGraphCase.mission(self, f"response-{state.lower()}", goal=state.lower())
        steps = [("APPROVED", "approve"), ("RUNNING", "launch")]
        self.advance(mission.id, *steps[:1 + (state == "RUNNING")])
        return mission.id

    def failing_show(self):
        import psycopg
        return mock.patch.object(self.service, "show", side_effect=psycopg.OperationalError("projection lost"))

    def transitions(self, trigger):
        return [node for node in self.graph.nodes_of_type("Event", limit=500)
                if node.payload.get("trigger") == trigger]

    def test_cancel_committed_before_response_failure_stays_visible(self):
        mission_id = self.mission_in("APPROVED")
        with self.failing_show():
            response = self.service.cancel(mission_id)
        details = response["response_interrupted"]
        self.assertEqual((response["state"], details["committed"], details["action"]), ("CANCELLED", True, "cancel"))
        self.assertIn("projection lost", details["error"])
        self.assertFalse(details["restart_observed"])
        self.assertEqual(self.service.show(mission_id)["state"], "CANCELLED")
        with self.assertRaises(ServiceError) as caught:
            self.service.cancel(mission_id)
        self.assertEqual(caught.exception.code, "cancel.state_invalid")
        self.assertEqual(len([node for node in self.graph.nodes_of_type("Event", limit=500)
                              if node.payload.get("kind") == "workflow.transition"
                              and node.payload.get("state") == "CANCELLED"]), 1)

    def test_approve_committed_before_response_failure_is_not_repeated(self):
        payload = {"goal": "g", "engine": "codex", "repository": {"root": str(self.root), "base_commit": "a" * 40},
                   "verification_commands": [["python3", "-c", "pass"]], "writable_paths": ["x.py"]}
        decision = self.graph.put_node("Decision", {"title": "approve", "options": ["approve"],
            "mission_digest": mission_digest(payload), "base_commit": "a" * 40}, {"creator": "test"})
        # The workflow store binds the approval Decision when it creates the Mission.
        self.workflow.create(self.graph.scope, self.graph.project, mission_id="response-approve", goal="g",
                             key="response-approve", mission_payload=payload, decision_id=decision.id)
        mission = self.graph.require("response-approve")
        approve = dict(mission_id=mission.id, digest=mission_digest(payload), base_commit="a" * 40,
                       override_preflight=True, preflight_override_reason="fixture override")
        with mock.patch("agentos.service.obligation_contract_problems", return_value=[]):
            with self.failing_show():
                response = self.service.approve(**approve)
            self.assertEqual(response["state"], "APPROVED")
            self.assertTrue(response["response_interrupted"]["committed"])
            with self.assertRaises(ServiceError) as caught:
                self.service.approve(**approve)
        self.assertEqual(caught.exception.code, "approve.state_invalid")
        answers = [node for _, node in self.graph.neighbors(decision.id, edge_type="answers", direction="in")]
        self.assertEqual([node.payload["choice"] for node in answers], ["approve"])

    def test_approve_failure_before_commit_keeps_its_original_error(self):
        mission = NativeGraphCase.mission(self, "response-unapproved", goal="g", payload={"engine": "codex"})
        with mock.patch("agentos.service.obligation_contract_problems", return_value=[]), \
                self.assertRaises(Exception) as caught:
            self.service.approve(mission_id=mission.id, digest="wrong", base_commit="a" * 40)
        self.assertNotIsInstance(caught.exception, KeyError)
        self.assertEqual(self.service._mission_row(mission.id)["state"], "SPEC_READY")

    def test_start_response_failure_reports_the_committed_run(self):
        mission_id = self.mission_in("RUNNING")
        with self.contention(blocked=5):
            response = recovery.respond(self.service, mission_id, "start", record=lambda: self.service._event(
                self.run.id, "run.started", {"host": "local"}))
        self.assertEqual((response["mission_id"], response["state"]), (mission_id, "RUNNING"))
        self.assertIn(self.LOCKED, response["response_interrupted"]["error"])
        self.assertIn("must not be repeated", response["response_interrupted"]["next_action"])

    def test_pipeline_resume_commits_once_and_duplicate_is_refused(self):
        import psycopg
        from agentos.runner.process import ProcessHandle
        from agentos.storage import startup_reconcile
        from tools.postgres_startup_checks import IDENTITY
        self.pipeline(contention=self.contention(blocked=3))
        [card] = self.cards()
        resumed = []
        real_show = MissionService.show

        def failing_show(service, mission_id, *args, **kwargs):
            # The owner resume answers through a service bound to this epoch.
            if mission_id == self.mission.id and failing:
                raise psycopg.OperationalError("projection lost")
            return real_show(service, mission_id, *args, **kwargs)
        failing = False

        def stage(service, mission_id, run, *args, **kwargs):
            # The resumed pipeline settles: the native resume records its
            # result only after the Build leaves VERIFYING.
            resumed.append(1)
            for state, trigger in (("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered")):
                service._observe(mission_id, state, trigger=trigger, cursor=service._cursor(mission_id), run_id=run.id)
        with mock.patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY), \
                mock.patch.object(ProcessHandle, "outcome", return_value={"status": "succeeded"}), \
                mock.patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), \
                mock.patch.object(MissionService, "_worktree_manager", return_value=mock.Mock()), \
                mock.patch.object(MissionService, "show", failing_show), \
                mock.patch.object(MissionService, "_verify_and_review", stage):
            failing = True
            response = self.service.answer_decision(decision_id=card.id, choice="resume")
            failing = False
            self.assertTrue(response["response_interrupted"]["committed"])
            self.assertEqual(response["response_interrupted"]["action"], "pipeline_resume")
            with self.assertRaises(ServiceError) as caught:
                self.service.answer_decision(decision_id=card.id, choice="resume")
        self.assertEqual(caught.exception.code, "decision.already_answered")
        self.assertEqual(resumed, [1])
        self.assertEqual(len(self.events(recovery.RESUMED)), 1)
        # After the owner's resume, the old interruption is no longer the current status.
        self.assertNotEqual(self.service.recovery_hint(self.mission.id).get("label"), "Pipeline interrupted")
        self.assertIsNone(self.row()["blocked_reason"])


class RestartedVerificationResumeTest(PipelineFixture):
    """A resume answer either restarts verification or is refused with nothing recorded.

    The seeded operation was interrupted by a core restart after its command
    dispatches: its own result and cleanup were never written.
    """

    REGISTERED_RUN = True
    DISPATCH = "verification.command.dispatch"
    OLD_IMAGE = "registry.test/worker@sha256:" + "1" * 64
    NEW_IMAGE = "registry.test/worker@sha256:" + "2" * 64

    def setUp(self) -> None:
        super().setUp()
        # A lost commit acknowledgment offers the same owner choice at once;
        # an exhausted budget would wait out three commit-order lock timeouts
        # for every setUp, and several cases repeat setUp per subtest.
        self.pipeline(contention=self.commit_fault(committed=False))
        [self.card] = self.cards()
        self.supervisor_alive = False
        self.stage_runs = 0

    def put(self, kind, body):
        node = self.graph.put_node("Event", {"kind": kind, **body}, {"creator": "test"})
        self.graph.put_edge(self.run.id, node.id, "produced")
        return node

    def operation(self, manifest, *, image=OLD_IMAGE, results=True, machine=True, collected=False, cleaned=False,
                  lost=False, cell=None):
        """One manifest-bound operation with a dispatched command, as VerificationOperation records it.

        ``cell`` is an output root: the intents then carry what the check-cell runner records.
        """
        from agentos.ids import content_digest
        from agentos.runner.fly_verify import CELL_PROTOCOL
        binding = {**manifest.payload["publication"], "manifest_id": manifest.id,
                   "principal": str(self.scope.principal), "host": str(self.service.registry.host)}
        identity = content_digest({key: binding[key] for key in ("scope", "run", "manifest_id")})

        def record(kind, data, key=None):
            command_id = None if key is None else content_digest({"operation": identity, "command": key})
            return self.put(kind, {"operation_id": identity, "command_id": command_id, "command_key": key,
                                   "binding": binding, "data": data})
        intent, command = {"image": image}, {"argv_digest": "0" * 64}
        if cell is not None:
            intent.update(protocol=CELL_PROTOCOL, app="agentos-check-cell", repository_root=str(self.root / "repo"),
                          worktree=str(self.worktree), output_root=str(cell), guest={}, environment={})
            request = {"action": "run", "operation_id": identity, "image": image}
            command = {"request": request, "expected_duration_seconds": 600,
                       "request_sha256": hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest(),
                       "cell_command_id": hashlib.sha256(content_digest(
                           {"operation": identity, "command": "test:0"}).encode()).hexdigest()[:32]}
        record("verification.operation.intent", intent)
        record("verification.operation.dispatch", {})
        if machine:
            record("verification.operation.machine", {"machine_id": "cell-1"})
            record("verification.command.intent", command, "test:0")
            dispatch = record(self.DISPATCH, {}, "test:0")
            if results:
                record("verification.command.result", {"exit_code": 0}, "test:0")
        else:
            dispatch = None
        if collected:
            record("verification.operation.result", {"status": "collected",
                                                     **({recovery.LOST_COMMANDS: ["test:0"]} if lost else {})})
        if cleaned:
            record("verification.operation.cleanup", {"machine_id": "cell-1", "confirmed_absent": True})
        return identity, dispatch

    def manifest(self, version, *, valid=False):
        """A published manifest; a ``valid`` one also binds a real manifest, as collection requires."""
        from agentos.ids import content_digest
        from agentos.manifest import FORMAT, VERSION, artifact_policy
        detail = {"manifest_digest": "m" * 64}
        if valid:
            manifest = {"format": FORMAT, "version": VERSION, "base_commit": "a" * 40, "head_commit": "b" * 40,
                        "policy": artifact_policy(), "entries": []}
            canonical = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            detail = {"manifest": manifest, "manifest_digest": hashlib.sha256(canonical.encode()).hexdigest()}
        publication = {
            "scope": [str(self.scope.workspace), str(self.project)], "run": self.run.id,
            "mission": self.mission.id, "epoch": self.service.registry.epoch,
            "authority": "answer-1", "authority_digest": "d" * 64, "authority_base": "a" * 40,
            "base_commit": "a" * 40, "head_commit": "b" * 40, "manifest_digest": detail["manifest_digest"],
            "state": "VERIFYING", "workflow_version": version}
        if valid:
            publication.update(run_bound=True, payload_digest=content_digest(detail))
        return self.put(recovery.MANIFEST_EVENT, {**detail, "publication": publication})

    def interrupted(self, **changes):
        return self.operation(self.manifest(self.row()["workflow_version"]), **changes)

    def stage(self, service, mission_id, run, *args, **kwargs):
        """The resumed verification stage: enter, publish, admit a fresh operation, claim a command."""
        self.stage_runs += 1
        self.at_stage = self.resumed_records()
        service._command(mission_id, "VERIFYING", trigger="retry_pipeline", cursor=service._cursor(mission_id))
        manifest = self.manifest(service._mission_row(mission_id)["workflow_version"])
        with service.graph.transaction() as tx:
            recovery.require_resumable_verification(service, tx, run.id)
        self.operation(manifest, image=self.NEW_IMAGE, results=False)
        self.stage_state = service._mission_row(mission_id)["state"]
        # The native resume records its result only after the Build leaves
        # VERIFYING, so the stand-in stage then settles it.
        for state, trigger in (("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered")):
            service._observe(mission_id, state, trigger=trigger, cursor=service._cursor(mission_id), run_id=run.id)

    @contextmanager
    def worker(self, image):
        """This worker's identity after the restart, and its registry view of the Run's supervisor."""
        from agentos.runner.process import ProcessHandle
        from agentos.storage import startup_reconcile
        from agentos.storage.process_registry import PostgresProcessRegistry
        from tools.postgres_startup_checks import IDENTITY
        handle = mock.Mock(outcome=mock.Mock(return_value={"status": "succeeded"}),
                           supervisor_alive=mock.Mock(side_effect=lambda: self.supervisor_alive))
        # The owner resume answers through a service bound to this epoch, with
        # its own registry; the recorded supervisor identity is the fixture's.
        with mock.patch.object(PostgresProcessRegistry, "get", return_value=handle), \
                mock.patch.object(startup_reconcile, "load_recorded_identity", return_value=IDENTITY), \
                mock.patch.object(ProcessHandle, "outcome", return_value={"status": "succeeded"}), \
                mock.patch.dict("os.environ", {"AGENTOS_FLY_CHECK_IMAGE": image}):
            yield

    def answer(self):
        with self.worker(self.NEW_IMAGE), \
                mock.patch.object(MissionService, "_worktree_manager", return_value=mock.Mock()), \
                mock.patch.object(MissionService, "_pipeline_candidate_matches", return_value=True), \
                mock.patch.object(MissionService, "_verify_and_review",
                                  lambda service, *args, **kwargs: self.stage(service, *args, **kwargs)):
            return self.service.answer_decision(decision_id=self.card.id, choice="resume")

    def snapshot(self):
        events = sorted((node.id, node.digest) for node in self.graph.nodes_of_type("Event", limit=1000))
        answers = self.graph.neighbors(self.card.id, edge_type="answers", direction="in")
        row = self.row()
        return events, answers, (row["state"], row["workflow_version"], row["blocked_reason"])

    def resumed_records(self):
        transitions = [node for node in self.graph.nodes_of_type("Event", limit=1000)
                       if node.payload.get("trigger") == "retry_pipeline"]
        return (len(self.events("pipeline.recovery_answered")), len(self.events(recovery.RESUMED)), len(transitions))

    def assertRefused(self):
        before = self.snapshot()
        with self.assertRaises(ServiceError) as caught:
            self.answer()
        self.assertEqual(caught.exception.code, "verification.operation_previous_unknown")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((self.resumed_records(), self.stage_runs), ((0, 0, 0), 0))

    def test_settled_interrupted_operation_resumes_into_a_new_dispatch(self):
        old, prior_dispatch = self.interrupted()
        response = self.answer()
        # The resumed stage ran in VERIFYING; the answer returns once it settled.
        self.assertEqual((self.stage_state, response["state"]), ("VERIFYING", "DRAFT_READY"))
        self.assertEqual((self.resumed_records(), self.stage_runs), ((1, 1, 1), 1))
        dispatches = self.events(self.DISPATCH)
        [fresh] = [node for node in dispatches if node.id != prior_dispatch.id]
        self.assertNotEqual(fresh.payload["operation_id"], old)
        # The stage ran in this same answer, after the answer and resume records.
        self.assertEqual(self.at_stage, (1, 1, 0))
        self.assertEqual(len(self.events(recovery.MANIFEST_EVENT)), 2)

    def test_dispatched_command_without_result_is_refused_without_records(self):
        self.interrupted(results=False)
        self.assertRefused()
        [card] = self.cards()
        self.assertEqual(self.graph.neighbors(card.id, edge_type="answers", direction="in"), [])

    def test_live_supervisor_keeps_complete_command_results_unsettled(self):
        self.interrupted()
        self.supervisor_alive = True
        self.assertRefused()

    def test_refusal_and_recorded_retry_never_both_happen(self):
        for settled in (False, True):
            with self.subTest(settled=settled):
                self.setUp()
                self.interrupted(results=settled)
                before = self.snapshot()
                try:
                    self.answer()
                except ServiceError as exc:
                    self.assertEqual(exc.code, "verification.operation_previous_unknown")
                    refused = True
                else:
                    refused = False
                self.assertEqual(refused, not settled)
                self.assertEqual((self.resumed_records(), self.stage_runs),
                                 ((0, 0, 0), 0) if refused else ((1, 1, 1), 1))
                self.assertEqual(self.snapshot() == before, refused)

    def check(self, image, *, alive=False):
        self.supervisor_alive = alive
        with self.worker(image), self.graph.transaction() as tx:
            recovery.require_resumable_verification(self.service, tx, self.run.id)

    def test_settlement_shapes(self):
        """Only a confirmed cleanup, or complete command results with no live supervisor, settle."""
        cases = (
            ({}, False, True), ({"results": False}, False, False), ({}, True, False),
            ({"machine": False}, False, True), ({"collected": True}, False, False),
            ({"collected": True, "cleaned": True}, True, True),
        )
        for changes, alive, settled in cases:
            with self.subTest(changes=changes, alive=alive):
                self.setUp()
                self.interrupted(**changes)
                if settled:
                    self.check(self.NEW_IMAGE, alive=alive)
                    continue
                with self.assertRaises(ServiceError) as caught:
                    self.check(self.NEW_IMAGE, alive=alive)
                self.assertEqual(caught.exception.code, "verification.operation_previous_unknown")

    def test_deleted_cell_settles_only_the_commands_its_result_declares_lost(self):
        """A command with no result settles only by a confirmed cleanup whose result names it lost."""
        gone = {"results": False, "collected": True, "cleaned": True}
        for changes, settled in (({**gone, "lost": True}, True), (gone, False),
                                 ({"results": False, "collected": True, "lost": True}, False)):
            with self.subTest(changes=changes):
                self.setUp()
                self.interrupted(**changes)
                if settled:
                    self.check(self.NEW_IMAGE)
                    continue
                with self.assertRaises(ServiceError) as caught:
                    self.check(self.NEW_IMAGE)
                self.assertEqual(caught.exception.code, "verification.operation_previous_unknown")

    def test_lost_cell_resumes_into_a_new_dispatch_on_the_same_image(self):
        # Reconnecting to a deleted cell could never finish; the resume verifies afresh.
        old, prior_dispatch = self.interrupted(results=False, collected=True, cleaned=True, lost=True)
        self.check(self.OLD_IMAGE, alive=True)
        self.NEW_IMAGE = self.OLD_IMAGE
        self.assertEqual(self.answer()["state"], "DRAFT_READY")
        self.assertEqual(self.stage_state, "VERIFYING")
        [fresh] = [node for node in self.events(self.DISPATCH) if node.id != prior_dispatch.id]
        self.assertNotEqual(fresh.payload["operation_id"], old)

    def test_reconnectable_operation_needs_no_settlement(self):
        # Same binding and worker image: the resumed pipeline reconnects instead of replacing it.
        self.interrupted(results=False)
        self.check(self.OLD_IMAGE, alive=True)

    def abandoned(self):
        """A dispatched command whose old check cell outlived its interrupted advance."""
        return self.operation(self.manifest(self.row()["workflow_version"], valid=True), results=False,
                              cell=self.root / "cell")

    def sweep(self, rows, **answers):
        """One housekeeping sweep a check-cell lifetime later, against synthetic Machines API answers."""
        from agentos.runner import fly_verify
        from tests.test_fly_verify import SweepApi
        api = SweepApi(rows, **answers)
        with self.worker(self.NEW_IMAGE), mock.patch.dict("os.environ", {fly_verify.APP_ENV: "agentos-check-cell"}):
            report = fly_verify.sweep_orphan_cells(
                self.service, transport=api, now=time.time() + fly_verify.ORPHAN_CELL_AGE_SECONDS + 60)
        return report, api

    def settlement(self):
        return [[node.payload["data"] for node in self.events(kind)]
                for kind in ("verification.operation.result", "verification.operation.cleanup")]

    def test_reclaimed_cell_settles_its_operation_and_resume_dispatches_afresh(self):
        """An open recovery card, or no live advance, lets the sweep reclaim the old cell; only
        its confirmed absence settles the operation, once, and the resume then claims new work."""
        from tests.test_fly_verify import cell
        for card in (True, False):
            with self.subTest(card=card):
                self.setUp()
                if not card:
                    withdrawn = self.graph.put_node("Answer", {"choice": "withdrawn", "approver": "agentos"},
                                                    {"creator": "test"})
                    self.graph.put_edge(withdrawn.id, self.card.id, "answers")
                old, prior_dispatch = self.abandoned()
                if card:
                    self.assertRefused()
                else:
                    self.assertRaises(ServiceError, self.check, self.NEW_IMAGE)
                report, api = self.sweep([cell("cell-1", old)])
                self.assertEqual(api.stops(), ["/machines/cell-1/stop"])
                self.assertEqual([item["interrupted"] for item in report["stopped"]],
                                 ["recovery_card" if card else "no_live_advance"])
                # Stopping is not absence: the operation stays unknown while the cell is listed.
                self.assertEqual((report["settled"], self.settlement()), ([], [[], []]))
                report, api = self.sweep([])
                self.assertEqual([item["action"] for item in report["settled"]], ["verification_cell_lost"])
                self.assertEqual(self.settlement(), [
                    [{"command_keys": [], "machine_id": "cell-1", recovery.LOST_COMMANDS: ["test:0"]}],
                    [{"machine_id": "cell-1", "confirmed_absent": True}]])
                self.assertFalse(any(method in {"POST", "DELETE"} for _, method, _ in api.calls))
                events = self.snapshot()[0]
                report, _ = self.sweep([])
                self.assertEqual((report["settled"], self.snapshot()[0]), ([], events))
                if not card:
                    self.check(self.NEW_IMAGE)
                    continue
                self.assertEqual(self.answer()["state"], "DRAFT_READY")
                self.assertEqual((self.resumed_records(), self.stage_runs), ((1, 1, 1), 1))
                [fresh] = [node for node in self.events(self.DISPATCH) if node.id != prior_dispatch.id]
                self.assertNotEqual(fresh.payload["operation_id"], old)

    def test_live_advance_or_unconfirmed_absence_keeps_the_resume_refused(self):
        from tests.test_fly_verify import cell
        old, _ = self.abandoned()
        with advancing(self.run.id):  # A live advance outranks the open recovery card.
            for rows in ([cell("cell-1", old)], []):
                report, api = self.sweep(rows)
                self.assertEqual((api.stops(), report["settled"]), ([], []))
                self.assertEqual([item["reason"] for item in report["kept"]], ["advance_live"] if rows else [])
        stop_failed, _ = self.sweep([cell("cell-1", old)], stop=RuntimeError("Machines API 500"))
        self.assertTrue(stop_failed["kept"][0]["reason"].startswith("stop_failed"))
        unanswered, _ = self.sweep([], machines={"cell-1": (500, b"")})
        self.assertEqual([item["action"] for item in unanswered["settled"]], ["verification_observation_blocked"])
        self.assertEqual(self.settlement(), [[], []])
        self.assertRefused()


class RedeliveryWorktreeReclaimTest(Fixture):
    """The housekeeping sweep against a real repository and its allocation root."""

    def git(self, cwd, *args):
        import subprocess
        return subprocess.run(["git", "-C", str(cwd), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def setUp(self) -> None:
        super().setUp()
        self.service = self.make_service()
        self.repo = self.root.resolve() / "repo"
        self.repo.mkdir()
        self.git(self.repo, "init", "-q")
        (self.repo / "seed.txt").write_text("seed\n")
        self.git(self.repo, "add", "seed.txt")
        self.git(self.repo, "-c", "user.name=Reclaim Test", "-c", "user.email=reclaim@example.invalid",
                 "commit", "-q", "-m", "seed")
        self.head = self.git(self.repo, "rev-parse", "HEAD")
        self.allocations = (self.root / "worktrees" / "repo").resolve()
        self.allocations.mkdir(parents=True)

    def reserve(self, state, name, *, change=None, record=True, folder=None):
        """A Build in ``state`` whose run retained a redelivery worktree and ref."""
        from agentos.ids import content_digest
        mission = NativeCase.mission(self, name, goal=name)
        run = self.graph.put_node("Run", {
            "engine": "codex", "run_dir": str(self.root / name),
            "allocation": {"run_id": name, "repository_root": str(self.repo), "base_commit": self.head,
                           "branch_name": f"agentos/{name}", "worktree_path": str(self.allocations / name),
                           "created_at": "now"},
        }, {"creator": "test", "mission": mission.id})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        self.drive(mission.id, state, run_id=run.id)
        slot = content_digest({"run": run.id, "reviewed_head": self.head})
        suffix = slot.split(":", 1)[1]
        path = (folder or (lambda name: self.allocations / name))(f"redelivery-{suffix}")
        ref = f"refs/agentos/redelivery/{suffix}"
        self.git(self.repo, "worktree", "add", "-q", "--detach", str(path), self.head)
        self.git(self.repo, "update-ref", ref, self.head)
        binding = {"run": run.id, "slot": slot, "worktree_path": str(path), "retained_ref": ref}
        if record:
            recovery.record_event(self.service, run.id, recovery.REDELIVERY_RESERVED,
                                  {"slot": slot, "binding": change(binding) if change else binding})
        return run, path, ref

    def removals(self, run):
        return self.graph.produced_events(run.id, kind=recovery.REDELIVERY_WORKTREE_REMOVED)

    def sweep(self):
        output = io.StringIO()
        with redirect_stderr(output):
            removed = recovery.reclaim_settled_redelivery_worktrees(self.service)
        return removed, output.getvalue()

    def test_settled_build_loses_its_worktree_and_keeps_its_ref(self):
        builds = [self.reserve(state, state.lower()) for state in ("MERGED", "CANCELLED", "ALREADY_SATISFIED")]
        removed, _ = self.sweep()
        self.assertEqual(sorted(removed), sorted(str(path) for _, path, _ in builds))
        listed = self.git(self.repo, "worktree", "list", "--porcelain")
        for run, path, ref in builds:
            self.assertFalse(path.exists())
            self.assertNotIn(str(path), listed)
            self.assertEqual(self.git(self.repo, "rev-parse", ref), self.head)
            [event] = self.removals(run)
            self.assertEqual({key: event.payload[key] for key in ("worktree_path", "slot", "retained_ref")},
                             {"worktree_path": str(path), "slot": "sha256:" + path.name.split("-", 1)[1],
                              "retained_ref": ref})
        self.assertEqual(self.sweep(), ([], ""))
        self.assertEqual([len(self.removals(run)) for run, _, _ in builds], [1, 1, 1])

    def test_unsettled_build_keeps_its_worktree(self):
        builds = [self.reserve(state, state.lower()) for state in ("DRAFT_READY", "VERIFYING")]
        self.assertEqual(self.sweep(), ([], ""))
        for run, path, ref in builds:
            self.assertTrue(path.is_dir())
            self.assertEqual(self.git(path, "rev-parse", "HEAD"), self.head)
            self.assertEqual(self.removals(run), [])

    def test_unreserved_and_unreadable_bindings_are_left(self):
        builds = [
            self.reserve("MERGED", "unreserved", record=False),
            self.reserve("MERGED", "no-run", change=lambda bound: {k: v for k, v in bound.items() if k != "run"}),
            self.reserve("MERGED", "numeric-run", change=lambda bound: {**bound, "run": 7}),
            self.reserve("MERGED", "no-path",
                         change=lambda bound: {k: v for k, v in bound.items() if k != "worktree_path"}),
            self.reserve("MERGED", "no-slot", change=lambda bound: {k: v for k, v in bound.items() if k != "slot"}),
            self.reserve("MERGED", "not-a-dict", change=lambda bound: "unreadable"),
        ]
        self.assertEqual(self.sweep(), ([], ""))
        for run, path, ref in builds:
            self.assertTrue(path.is_dir())
            self.assertEqual(self.removals(run), [])

    def test_folders_outside_the_slot_name_or_root_are_left(self):
        elsewhere = self.root.resolve() / "elsewhere"
        elsewhere.mkdir()
        builds = [
            self.reserve("MERGED", "outside", folder=lambda name: elsewhere / name),
            self.reserve("MERGED", "prepared", folder=lambda name: self.allocations / "prepared-run"),
            self.reserve("MERGED", "nested", folder=lambda name: self.allocations / "nested" / name),
        ]
        moved = elsewhere / "linked"

        def linked(name):
            link = self.allocations / name
            link.symlink_to(moved, target_is_directory=True)
            return moved

        def through_link(bound):
            return {**bound, "worktree_path": str(self.allocations / f"redelivery-{bound['slot'].split(':', 1)[1]}")}
        builds.append(self.reserve("MERGED", "symlink", folder=linked, change=through_link))
        self.assertTrue((self.allocations / f"redelivery-{Path(builds[-1][2]).name}").is_symlink())
        self.assertEqual(self.sweep(), ([], ""))
        for run, path, _ in builds:
            self.assertTrue(path.is_dir())
            self.assertEqual(self.removals(run), [])

    def test_failed_remove_is_logged_and_the_sweep_continues(self):
        locked = self.reserve("MERGED", "locked")
        later = self.reserve("CANCELLED", "later")
        # A locked worktree refuses a single --force, so git itself fails the removal.
        self.git(self.repo, "worktree", "lock", "--reason", "fixture", str(locked[1]))
        removed, output = self.sweep()
        self.assertEqual(removed, [str(later[1])])
        self.assertTrue(locked[1].is_dir())
        self.assertEqual(self.removals(locked[0]), [])
        self.assertIn(str(locked[1]), output)
        self.assertFalse(later[1].exists())
        self.assertEqual(len(self.removals(later[0])), 1)
        self.assertEqual(self.git(self.repo, "rev-parse", locked[2]), self.head)


if __name__ == "__main__":
    unittest.main()
