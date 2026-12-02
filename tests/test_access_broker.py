"""Hermetic provider boundary proofs for single-use draft delivery grants."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from dataclasses import replace
import inspect
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agentos.access_broker import (
    CREATE_GITHUB_DRAFT, MERGE_GITHUB_PR, AccessBroker, AccessGrant, AccessRequest, Observation,
)
from agentos import effect_gateway
from agentos.ids import content_digest
from agentos.merge_grant import MergeGrantAuthority
from agentos.runner import deliver
from agentos.runner.deliver import (
    PullRequestRecord, PullRequestObservation, PullRequestOutcome,
    brokered_merge_exact_head, brokered_push_delivery_head, brokered_push_gated_main, GitHubDraftRemote,
)
from agentos.service import MissionService
from agentos.storage import node_reads
from tests.factories import NativeGraphCase


NOW = datetime(2026, 8, 28, 12, 0, tzinfo=timezone.utc)


@contextmanager
def receipt_graph():
    """Disposable receipt journal; stub only native transaction/read seams."""
    nodes = []
    graph = Mock(database=None)
    graph.get.return_value = None
    graph.transaction.side_effect = lambda: nullcontext(graph)

    def put_node(kind, payload, provenance):
        node = SimpleNamespace(id=f"receipt-{len(nodes)}", type=kind,
                               payload=dict(payload), provenance=dict(provenance))
        nodes.insert(0, node)
        return node

    def select(unused, kind, *, payload=None, provenance=None, **kwargs):
        return [node for node in nodes if node.type == kind
                and all(node.payload.get(k) == v for k, v in (payload or {}).items())
                and all(node.provenance.get(k) == v for k, v in (provenance or {}).items())]

    graph.put_node.side_effect = put_node
    with patch.object(node_reads, "select", side_effect=select):
        yield graph


class FakeProvider:
    def __init__(self) -> None:
        self.calls = 0
        self.observations = 0
        self.record = None
        self.mode = "success"

    def mutate(self):
        self.calls += 1
        intents = [node for node in node_reads.select(self.graph, "Receipt", limit=20)
                   if node.payload.get("access_status") == "intent"]
        if not intents:
            raise AssertionError("provider reached before durable intent")
        if self.mode == "death_before":
            raise KeyboardInterrupt("process stopped before provider call")
        if self.mode == "failure":
            error = RuntimeError("credential=github_pat_should_never_be_serialized")
            error.code = "github.refused"
            raise error
        self.record = self._record()
        if self.mode == "death_after":
            raise KeyboardInterrupt("process stopped after provider call")
        if self.mode == "timeout":
            raise TimeoutError("ghp_should_never_be_serialized")
        if self.mode == "unsafe_result":
            return {**self.record,
                    "url": "https://github_pat_should_never_be_serialized@github.test/pull/7"}
        return {**self.record, "token": "github_pat_should_never_be_serialized"}

    def observe(self):
        self.observations += 1
        if self.mode == "inconclusive":
            return Observation.INCONCLUSIVE, None
        if self.record is None:
            return Observation.ABSENT, None
        return Observation.FOUND, self.record

    @staticmethod
    def _record():
        return {
            "number": 7, "url": "https://github.test/acme/private/pull/7",
            "repository": "acme/private", "base_branch": "main",
            "head_branch": "agentos/run-1", "head_commit": "b" * 40,
            "is_draft": True,
        }


class AccessBrokerTest(NativeGraphCase):
    def setUp(self) -> None:
        super().setUp()
        self.broker = AccessBroker(self.graph, clock=lambda: NOW)
        self.provider = FakeProvider()
        self.provider.graph = self.graph
        self.grant = self._grant()
        self.request = self._request(self.grant)
        self.approval = None

    def _grant(self, **changes) -> AccessGrant:
        values = {
            "workspace": "/workspace/private", "repository": "acme/private",
            "mission_id": "mission-1", "run_id": "run-1",
            "principal": "agentos", "operation": CREATE_GITHUB_DRAFT,
            "target": {
                "repository": "acme/private", "base_branch": "main",
                "base_commit": "a" * 40, "head_branch": "agentos/run-1",
                "head_commit": "b" * 40, "is_draft": True,
            },
            "reviewed_candidate_digest": "review-digest-1",
            "destination": {
                "provider": "github", "repository": "acme/private",
                "base_branch": "main", "head_branch": "agentos/run-1",
            },
            "expires_at": (NOW + timedelta(minutes=5)).isoformat(),
            "use_limit": 1, "approving_answer_id": "answer-1",
        }
        values.update(changes)
        return AccessGrant.derive(**values)

    @staticmethod
    def _request(grant: AccessGrant, **changes) -> AccessRequest:
        values = {
            "workspace": grant.workspace, "repository": grant.repository,
            "mission_id": grant.mission_id, "run_id": grant.run_id,
            "principal": grant.principal, "operation": grant.operation,
            "target": dict(grant.target),
            "reviewed_candidate_digest": grant.reviewed_candidate_digest,
            "destination": dict(grant.destination),
            "approving_answer_id": grant.approving_answer_id,
        }
        values.update(changes)
        return AccessRequest(**values)

    def _execute(self, *, grant=None, request=None):
        return self.broker.execute(
            grant=grant or self.grant, request=request or self.request,
            approval_check=lambda unused: self.approval,
            mutate=self.provider.mutate, observe=self.provider.observe)

    def _payloads(self):
        return [dict(node.payload) for node in node_reads.select(
            self.graph, "Receipt", limit=100)]

    def test_success_records_intent_first_and_replays_without_provider(self):
        first = self._execute()
        second = self._execute()
        self.assertTrue(first.ok)
        self.assertEqual(second, first)
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(
            [row["access_status"] for row in reversed(self._payloads())],
            ["intent", "success"])

    def test_receipt_reads_narrow_by_the_indexed_run(self):
        # Without the run, both reads decoded every Receipt in the project and
        # timed out inside delivery on the core (2026-11-23).
        self._execute()
        seen = []
        real = node_reads.select

        def spy(graph, node_type, **kwargs):
            seen.append(dict(kwargs.get("payload") or {}))
            return real(graph, node_type, **kwargs)

        with patch.object(node_reads, "select", side_effect=spy):
            receipts = self.broker._receipts(self.grant.id, self.grant.run_id)
            prior = self.broker.prior_grant(self.broker._binding(self.grant))
        self.assertTrue(receipts)
        self.assertEqual(prior, self.grant)
        self.assertEqual([fields.get("run") for fields in seen], ["run-1", "run-1"])
        # The grant id alone still finds the same rows.
        self.assertEqual([n.id for n in self.broker._receipts(self.grant.id)],
                         [n.id for n in receipts])

    def test_known_failure_replays_without_provider(self):
        self.provider.mode = "failure"
        first = self._execute()
        second = self._execute()
        self.assertEqual((first.status, first.code),
                         ("failure", "github.refused"))
        self.assertEqual(second, first)
        self.assertEqual(self.provider.calls, 1)
        self.assertNotIn("github_pat_should_never_be_serialized",
                         json.dumps(self._payloads()))
        self.assertEqual(first.diagnostics["exception_class"], "RuntimeError")

    def test_plain_provider_exception_diagnostics_are_persisted_and_replayed(self):
        secrets = ("ghp_" + "a" * 36, "github_pat_test_private_token",
                   "https://user:password@github.test/path", "https://github.test/?token=secret",
                   "token=private-value", "Authorization: Bearer " + "b" * 36)
        for index, message in enumerate(("provider refused the draft",
                                        "failure " + " ".join(secrets) + " context" * 100,
                                        "x" * 490 + " https://user:password@github.test/path")):
            with self.subTest(message=index):
                grant = self._grant(run_id=f"diagnostic-run-{index}")
                with patch.object(self.provider, "mutate", side_effect=ValueError(message)) as mutate:
                    first = self._execute(grant=grant, request=self._request(grant))
                    self.broker = AccessBroker(self.graph, clock=lambda: NOW)
                    replay = self._execute(grant=grant, request=self._request(grant))
                self.assertEqual((first.status, first.code), ("failure", "access.provider_failure"))
                self.assertEqual(first, replay)
                mutate.assert_called_once()
                self.assertEqual(first.diagnostics["exception_class"], "ValueError")
                clean = first.diagnostics["message"]
                self.assertLessEqual(len(clean), 500)
                if index == 0:
                    self.assertEqual(clean, message)
                else:
                    self.assertEqual(len(clean), 500)
                for secret in (*secrets, "user:password", "https://user", "private-value", "b" * 36):
                    self.assertNotIn(secret, clean)
                persisted = next(row for row in self._payloads()
                                 if row["grant_id"] == grant.id and row["access_status"] == "failure")
                self.assertEqual(persisted["diagnostics"], first.diagnostics)

    def test_process_death_after_call_reconciles_known_target(self):
        self.provider.mode = "death_after"
        with self.assertRaises(KeyboardInterrupt):
            self._execute()
        self.provider.mode = "success"
        replay = self._execute()
        self.assertTrue(replay.ok)
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.provider.observations, 1)

    def test_process_death_before_call_retries_only_after_observed_absence(self):
        self.provider.mode = "death_before"
        with self.assertRaises(KeyboardInterrupt):
            self._execute()
        self.provider.mode = "success"
        replay = self._execute()
        self.assertTrue(replay.ok)
        self.assertEqual(self.provider.calls, 2)
        self.assertEqual(self.provider.observations, 1)

    def test_provider_timeout_is_unresolved_not_candidate_failure(self):
        self.provider.mode = "timeout"
        result = self._execute()
        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.code, "access.provider_timeout_unresolved")
        self.assertEqual(self.provider.calls, 1)
        self.assertNotIn("failure", [row["access_status"]
                                     for row in self._payloads()])

    def test_inconclusive_reconciliation_never_repeats_mutation(self):
        self.provider.mode = "death_before"
        with self.assertRaises(KeyboardInterrupt):
            self._execute()
        self.provider.mode = "inconclusive"
        result = self._execute()
        self.assertEqual((result.status, result.code),
                         ("unresolved", "access.reconciliation_unresolved"))
        self.assertEqual(self.provider.calls, 1)

    def test_revoked_expired_and_exhausted_grants_make_zero_calls(self):
        cases = []
        self.approval = "access.approval_revoked"
        cases.append((self.grant, self.request, "access.approval_revoked"))
        self.approval = None
        expired = self._grant(expires_at=(NOW - timedelta(seconds=1)).isoformat())
        cases.append((expired, self._request(expired), "access.expired"))
        exhausted = self._grant(use_limit=0)
        cases.append((exhausted, self._request(exhausted), "access.use_exhausted"))
        for grant, request, code in cases:
            with self.subTest(code=code):
                self.approval = ("access.approval_revoked"
                                 if code.endswith("revoked") else None)
                self.assertEqual(self._execute(
                    grant=grant, request=request).code, code)
        self.assertEqual(self.provider.calls, 0)

    def _cut_off_then_expire(self, mode):
        """A call a restart cut off (``mode``), retried after its grant expired."""
        self.provider.mode = mode
        with self.assertRaises(KeyboardInterrupt):
            self._execute()
        self.broker = AccessBroker(self.graph, clock=lambda: NOW + timedelta(minutes=30))
        self.renewed = []

        def renew():
            grant = self._grant(expires_at=(NOW + timedelta(minutes=35)).isoformat())
            self.renewed.append(grant)
            return grant
        return renew

    def _execute_renewing(self, renew):
        return self.broker.execute(
            grant=self.grant, request=self.request,
            approval_check=lambda unused: self.approval,
            mutate=self.provider.mutate, observe=self.provider.observe, renew=renew)

    def test_expired_cut_off_call_renews_only_after_observed_absence(self):
        # 2026-10-15: a core release cut FW8Y2H's delivery off after its
        # intent; every later attempt was refused access.expired forever.
        renew = self._cut_off_then_expire("death_before")
        self.provider.mode = "success"
        result = self._execute_renewing(renew)
        self.assertTrue(result.ok)
        self.assertEqual(len(self.renewed), 1)
        self.assertEqual(result.grant_id, self.renewed[0].id)
        self.assertEqual((self.provider.calls, self.provider.observations), (2, 1))
        statuses = {(row["grant_id"], row["access_status"]) for row in self._payloads()}
        self.assertIn((self.grant.id, "lapsed"), statuses)
        self.assertIn((self.renewed[0].id, "intent"), statuses)
        binding = AccessBroker._binding(self.grant)
        newest = self.broker.prior_grant(binding)
        self.assertEqual(newest.id, self.renewed[0].id)
        replay = self.broker.execute(
            grant=newest, request=self.request, approval_check=lambda unused: None,
            mutate=self.provider.mutate, observe=self.provider.observe, renew=renew)
        self.assertEqual(replay, result)
        # The closed grant keeps its one outcome; with renewal allowed it leads
        # to the fresh grant's recorded outcome, never a second provider call.
        self.assertEqual(self._execute().status, "lapsed")
        self.assertEqual(self._execute_renewing(renew), result)
        self.assertEqual(self.provider.calls, 2)

    def test_expired_cut_off_call_records_a_target_it_already_made(self):
        renew = self._cut_off_then_expire("death_after")
        self.provider.mode = "success"
        result = self._execute_renewing(renew)
        self.assertTrue(result.ok)
        self.assertEqual(result.grant_id, self.grant.id)
        self.assertEqual((self.provider.calls, self.renewed), (1, []))

    def test_expired_cut_off_call_never_renews_on_an_inconclusive_observation(self):
        renew = self._cut_off_then_expire("death_before")
        self.provider.mode = "inconclusive"
        result = self._execute_renewing(renew)
        self.assertEqual((result.status, result.code),
                         ("unresolved", "access.reconciliation_unresolved"))
        self.assertEqual((self.provider.calls, self.renewed), (1, []))

    def test_renewal_rechecks_approval_and_stays_refused_without_renew(self):
        renew = self._cut_off_then_expire("death_before")
        self.provider.mode = "success"
        self.assertEqual(self._execute().code, "access.expired")  # no renew: unchanged
        self.approval = "access.approval_revoked"
        result = self._execute_renewing(renew)
        self.assertEqual((result.status, result.code),
                         ("refused", "access.approval_revoked"))
        self.assertEqual(self.provider.calls, 1)

    def test_a_failed_lapse_write_is_retryable_and_calls_no_provider(self):
        # 2026-10-15: under lock contention the lapse write failed, and the
        # journal helper then held it uncertain for the life of the process.
        from unittest.mock import patch
        renew = self._cut_off_then_expire("death_before")
        self.provider.mode = "success"
        real = self.broker._append

        def failing(tx, grant, status, *args, **kwargs):
            if status == "lapsed":
                raise RuntimeError("canceling statement due to lock timeout")
            return real(tx, grant, status, *args, **kwargs)
        with patch.object(self.broker, "_append", side_effect=failing):
            first = self._execute_renewing(renew)
        self.assertEqual((first.status, first.code), ("interrupted", "access.lapse_not_recorded"))
        self.assertEqual((self.provider.calls, self.renewed), (1, []))
        second = self._execute_renewing(renew)
        self.assertTrue(second.ok)
        self.assertEqual(self.provider.calls, 2)

    def test_a_grant_closed_before_its_renewal_started_goes_straight_to_a_fresh_grant(self):
        renew = self._cut_off_then_expire("death_before")
        self.provider.mode = "success"
        with self.graph.transaction() as tx:
            self.broker._append(tx, self.grant, "lapsed", "access.expired_renewed")
        result = self._execute_renewing(renew)
        self.assertTrue(result.ok)
        self.assertEqual(result.grant_id, self.renewed[0].id)
        self.assertEqual(self.provider.calls, 2)
        self.assertEqual(self._execute().status, "lapsed")  # without renew: the recorded outcome

    def test_expired_grant_without_an_intent_is_refused_not_renewed(self):
        expired = self._grant(expires_at=(NOW - timedelta(seconds=1)).isoformat())
        result = self.broker.execute(
            grant=expired, request=self._request(expired),
            approval_check=lambda unused: None, mutate=self.provider.mutate,
            observe=self.provider.observe, renew=lambda: self.fail("renewed"))
        self.assertEqual(result.code, "access.expired")
        self.assertEqual(self.provider.calls, 0)

    def test_revocation_after_intent_is_rechecked_before_provider(self):
        checks = iter((None, "access.approval_revoked"))
        result = self.broker.execute(
            grant=self.grant, request=self.request,
            approval_check=lambda unused: next(checks),
            mutate=self.provider.mutate, observe=self.provider.observe)
        self.assertEqual((result.status, result.code),
                         ("refused", "access.approval_revoked"))
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self._payloads()[0]["access_status"], "intent")

    def test_stale_candidate_changed_target_and_cross_run_reuse_are_refused(self):
        requests = (
            (self._request(self.grant,
                           reviewed_candidate_digest="review-digest-2"),
             "access.reviewed_candidate_stale"),
            (self._request(self.grant, target={
                **dict(self.grant.target), "head_branch": "other"}),
             "access.target_mismatch"),
            (self._request(self.grant, run_id="run-2"),
             "access.run_id_mismatch"),
            (self._request(self.grant, repository="other/private"),
             "access.repository_mismatch"),
        )
        for request, code in requests:
            with self.subTest(code=code):
                self.assertEqual(self._execute(request=request).code, code)
        self.assertEqual(self.provider.calls, 0)

    def test_destination_and_operation_cannot_be_broadened(self):
        changed_destination = self._request(
            self.grant, destination={**dict(self.grant.destination),
                                     "base_branch": "release"})
        changed_operation = self._request(
            self.grant, operation="github.pull_request.merge")
        self.assertEqual(self._execute(request=changed_destination).code,
                         "access.destination_mismatch")
        self.assertEqual(self._execute(request=changed_operation).code,
                         "access.operation_mismatch")
        self.assertEqual(self.provider.calls, 0)

    def test_supported_operations_come_only_from_the_inventory(self):
        operations = [(op.id, op.gateway == effect_gateway.BROKERED)
                      for op in effect_gateway.OPERATIONS] + [("github.unknown", False)]
        for operation, supported in operations:
            with self.subTest(operation=operation):
                grant = self._grant(operation=operation)
                mutate = Mock(return_value=self.provider._record())
                result = self.broker.execute(
                    grant=grant, request=self._request(grant), approval_check=lambda _: None,
                    mutate=mutate, observe=lambda: (Observation.ABSENT, None))
                self.assertEqual(mutate.call_count, int(supported))
                self.assertEqual(result.code == "access.operation_unsupported", not supported)

    def test_inventory_gateway_changes_control_support(self):
        operation = replace(effect_gateway.OPERATIONS[0], id="provider.future.operation")
        grant = self._grant(operation=operation.id)
        for gateway in (effect_gateway.BOUND, effect_gateway.BROKERED):
            with patch.object(effect_gateway, "OPERATIONS", (replace(operation, gateway=gateway),)):
                result = self._execute(grant=grant, request=self._request(grant))
                self.assertEqual(result.code == "access.operation_unsupported",
                                 gateway != effect_gateway.BROKERED)
        self.assertEqual(self.provider.calls, 1)

    def test_receipts_and_grants_are_credential_free_and_sanitized(self):
        result = self._execute()
        serialized = json.dumps({
            "grant": self.grant.to_payload(), "result": result.result,
            "receipts": self._payloads(),
        }, sort_keys=True)
        self.assertNotIn("github_pat_should_never_be_serialized", serialized)
        self.assertNotIn('"token"', serialized)
        self.assertNotIn("credential", serialized)

    def test_credential_bearing_provider_result_is_not_recorded(self):
        self.provider.mode = "unsafe_result"
        result = self._execute()
        serialized = json.dumps(self._payloads(), sort_keys=True)
        self.assertEqual((result.status, result.code),
                         ("failure", "access.provider_target_mismatch"))
        self.assertNotIn("github_pat_should_never_be_serialized", serialized)

    def test_service_keeps_exact_head_reobservation_before_broker(self):
        source = inspect.getsource(MissionService._deliver)
        self.assertLess(source.index("_artifacts_match_review"),
                        source.index("access_broker.execute"))


class AccessBrokerDiagnosticsTest(unittest.TestCase):
    """Contained diagnostics proof with the production broker and serializer."""

    _grant = AccessBrokerTest._grant
    _request = staticmethod(AccessBrokerTest._request)
    _execute = AccessBrokerTest._execute
    _payloads = AccessBrokerTest._payloads
    test_plain_provider_exception_diagnostics_are_persisted_and_replayed = (
        AccessBrokerTest.test_plain_provider_exception_diagnostics_are_persisted_and_replayed)
    test_known_failure_replays_without_provider = AccessBrokerTest.test_known_failure_replays_without_provider

    def setUp(self):
        self.graph = self.enterContext(receipt_graph())
        self.broker = AccessBroker(self.graph, clock=lambda: NOW)
        self.provider = FakeProvider()
        self.provider.graph = self.graph
        self.grant = self._grant()
        self.request = self._request(self.grant)
        self.approval = None

    def test_legacy_receipt_without_diagnostics_replays_without_calling_provider(self):
        node = self.broker._append(self.graph, self.grant, "failure", "github.refused")
        self.assertNotIn("diagnostics", node.payload)
        replay = self._execute()
        self.assertEqual((replay.status, replay.code), ("failure", "github.refused"))
        self.assertIsNone(replay.diagnostics)
        self.assertIsNone(replay.error_detail)
        self.assertEqual(self.provider.calls, 0)

    def test_inconclusive_observation_retains_cause_without_changing_code_or_retrying(self):
        self.provider.mode = "inconclusive"
        with patch.object(self.provider, "mutate", side_effect=OSError("provider unavailable")) as mutate:
            first = self._execute()
            self.assertEqual(self._execute(), first)
        self.assertEqual((first.status, first.code), ("unresolved", "access.reconciliation_unresolved"))
        self.assertEqual(first.error_detail, "OSError: provider unavailable")
        mutate.assert_called_once()

    def test_timeout_retains_sanitized_cause_and_existing_unresolved_semantics(self):
        self.provider.mode = "timeout"
        first = self._execute()
        self.assertEqual((first.status, first.code), ("unresolved", "access.provider_timeout_unresolved"))
        self.assertEqual(first.diagnostics["exception_class"], "TimeoutError")
        self.assertNotIn("ghp_should_never_be_serialized", first.error_detail)
        self.assertEqual(self._execute(), first)
        self.assertEqual(self.provider.calls, 1)


class BrokeredMergeTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.broker = AccessBroker(self.graph, clock=lambda: NOW)
        self.record = PullRequestRecord(7, "https://github.com/acme/private/pull/7",
                                        "acme/private", "main", "agentos/run-1", "b" * 40, True)
        self.merge_grants = MergeGrantAuthority(Path(self.tmp.name) / "state", self.graph)
        self._set_grant(active=True)
        self.remote = SimpleNamespace(repository_root=Path(self.tmp.name),
                                      merge_exact_head=Mock(side_effect=self._merge),
                                      observe_pull_request_completion=Mock(return_value=self._observed()))

    def _set_grant(self, *, active, repos=None, scope="merge"):
        self.merge_grants.set(active=active, scope=scope, granted_by="owner",
                              repos=[self.record.repository] if repos is None else repos)

    def _digest(self):
        return content_digest(self.merge_grants.current())

    def _observed(self, outcome=PullRequestOutcome.MERGED, **changes):
        return replace(PullRequestObservation(
            repository=self.record.repository, number=7, reviewed_head=self.record.head_commit,
            outcome=outcome, state="MERGED" if outcome == PullRequestOutcome.MERGED else "OPEN",
            head_commit=self.record.head_commit, closed_at=None,
            merged_at=NOW.isoformat() if outcome == PullRequestOutcome.MERGED else None,
            mergeable=None, merge_state_status=None, merge_commit="c" * 40, base_branch="main"),
            **changes)

    def _merge(self, record, **options):
        intents = [node for node in self.graph.iter_type("Receipt")
                   if node.payload.get("access_status") == "intent"]
        self.assertEqual(len(intents), 1, "durable intent must precede gh merge")
        self.assertEqual(intents[0].payload["grant"]["approving_answer_id"], self._digest())
        self.assertEqual(options, {"expected_base": "a" * 40})
        return {"merged": True, "reason": "ok", "sha": "c" * 40, "token": "secret"}

    def _execute(self):
        return brokered_merge_exact_head(
            self.remote, self.record, broker=self.broker, mission_id="mission-1", run_id="run-1",
            merge_grants=self.merge_grants, reviewed_candidate_digest="review-1",
            expected_base="a" * 40)

    def _grant(self):
        intent = next(node for node in self.graph.iter_type("Receipt")
                      if node.payload.get("access_status") == "intent")
        return AccessGrant.from_payload(intent.payload["grant"])

    def _after_intent(self, change):
        """Run one merge request with ``change`` applied once its intent is durable."""
        append = self.broker._append
        def write(tx, *args, **kwargs):
            node = append(tx, *args, **kwargs)
            if args[1] == "intent":
                change()
            return node
        with patch.object(self.broker, "_append", side_effect=write):
            return self._execute()

    def test_merge_grant_set_alone_authorizes_one_exact_merge(self):
        self.assertFalse(hasattr(deliver, "_merge_approving_answer"))
        with patch.object(node_reads, "select", wraps=node_reads.select) as reads:
            result = self._execute()
        self.assertNotIn("Answer", [call.args[1] for call in reads.call_args_list])
        self.assertTrue(result.ok)
        self.assertEqual(self._grant().approving_answer_id, self._digest())
        self.assertEqual(self._grant().target, {"number": 7, "head_commit": "b" * 40})
        self.assertEqual(self._grant().destination,
                         {"repository": "acme/private", "base_branch": "main"})
        self.assertEqual(self._execute(), result)
        self.remote.merge_exact_head.assert_called_once()
        self.assertNotIn("secret", json.dumps([dict(n.payload) for n in self.graph.iter_type("Receipt")]))

    def test_merge_grant_revoked_after_the_request_never_dispatches(self):
        result = self._after_intent(lambda: self._set_grant(active=False))
        self.assertEqual((result.status, result.code), ("refused", "access.approval_revoked"))
        self.remote.merge_exact_head.assert_not_called()

    def test_changed_or_narrowed_merge_grant_never_dispatches(self):
        changes = [lambda: self._set_grant(active=True, scope="regranted"),
                   lambda: self._set_grant(active=True, repos=["acme/other"])]
        for change in changes:
            with self.subTest(change=changes.index(change)):
                self.setUp()
                self.assertEqual(self._after_intent(change).code, "access.approval_revoked")
                self.remote.merge_exact_head.assert_not_called()

    def test_regrant_gets_a_new_approving_identity(self):
        first = self._digest()
        with patch("agentos.merge_grant.utc_now", return_value="2026-08-28T12:05:00.000Z"):
            self._set_grant(active=True)
        self.assertNotEqual(self._digest(), first)

    def test_missing_or_inactive_merge_grant_refuses_dispatch(self):
        self._set_grant(active=False)
        self.assertEqual(self._execute().code, "access.approval_revoked")
        (Path(self.tmp.name) / "state" / "merge_delegation.json").unlink()
        self.assertEqual(self._execute().code, "access.approval_revoked")
        self.remote.merge_exact_head.assert_not_called()

    def test_changed_number_head_repository_and_base_never_dispatch(self):
        self.remote.merge_exact_head.side_effect = TimeoutError
        self._execute()
        grant = self._grant()
        cases = [("target", "number", 8, "access.target_mismatch"),
                 ("target", "head_commit", "d" * 40, "access.target_mismatch"),
                 ("destination", "base_branch", "release", "access.destination_mismatch"),
                 ("destination", "repository", "other/repo", "access.destination_mismatch")]
        self.remote.merge_exact_head.reset_mock()
        for field, key, value, code in cases:
            with self.subTest(field=field, key=key):
                request = AccessBrokerTest._request(grant, **{
                    field: {**getattr(grant, field), key: value}})
                result = self.broker.execute(
                    grant=grant, request=request, approval_check=lambda _: None,
                    mutate=self.remote.merge_exact_head, observe=lambda: (Observation.ABSENT, None))
                self.assertEqual((result.status, result.code), ("refused", code))
        self.remote.merge_exact_head.assert_not_called()

    def test_revocation_receipt_refuses_dispatch(self):
        self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
                            "approving_answer_id": self._digest()}, {"creator": "owner"})
        self.assertEqual(self._execute().code, "access.grant_revoked")
        self.remote.merge_exact_head.assert_not_called()

    def test_expired_merge_grant_is_not_renewed(self):
        self.remote.merge_exact_head.side_effect = TimeoutError
        self._execute()
        self.broker.clock = lambda: NOW + timedelta(minutes=6)
        self.remote.merge_exact_head.reset_mock()
        self.assertEqual(self._execute().code, "access.expired")
        self.remote.merge_exact_head.assert_not_called()

    def test_revocation_after_intent_is_checked_before_merge(self):
        result = self._after_intent(lambda: self.graph.put_node("Receipt", {
            "effect": "access_grant_revocation", "approving_answer_id": self._digest()},
            {"creator": "owner"}))
        self.assertEqual(result.code, "access.grant_revoked")
        self.remote.merge_exact_head.assert_not_called()

    def test_timeout_then_merged_observation_settles_without_merging_again(self):
        self.remote.merge_exact_head.side_effect = TimeoutError
        first = self._execute()
        self.assertEqual((first.status, first.code), ("unresolved", "access.provider_timeout_unresolved"))
        settled = self._execute()
        self.assertTrue(settled.ok)
        self.assertEqual(settled.result["sha"], "c" * 40)
        self.assertEqual(self._execute(), settled)
        self.remote.merge_exact_head.assert_called_once()
        self.remote.observe_pull_request_completion.assert_called_once_with(self.record)

    def test_timeout_then_open_allows_one_attempt_and_replays_its_success(self):
        self.remote.merge_exact_head.side_effect = TimeoutError
        self._execute()
        self.remote.observe_pull_request_completion.return_value = self._observed(PullRequestOutcome.OPEN)
        self.remote.merge_exact_head.side_effect = self._merge
        self.assertTrue(self._execute().ok)
        self.assertTrue(self._execute().ok)
        self.assertEqual(self.remote.merge_exact_head.call_count, 2)
        self.remote.observe_pull_request_completion.assert_called_once()

    def test_api_failure_wrong_head_wrong_base_and_closed_stay_unresolved(self):
        self.remote.merge_exact_head.side_effect = TimeoutError
        self._execute()
        observations = [RuntimeError("API unavailable"), self._observed(head_commit="d" * 40),
                        self._observed(base_branch="release"), self._observed(PullRequestOutcome.CLOSED_UNMERGED)]
        for observed in observations:
            self.remote.observe_pull_request_completion.side_effect = (
                observed if isinstance(observed, Exception) else None)
            self.remote.observe_pull_request_completion.return_value = observed
            self.assertEqual(self._execute().status, "unresolved")
        self.remote.merge_exact_head.assert_called_once()

    def test_failed_binding_is_never_merged_again_under_a_fresh_grant(self):
        self.remote.merge_exact_head.side_effect = RuntimeError("merge API unavailable")
        self.remote.observe_pull_request_completion.return_value = self._observed(PullRequestOutcome.OPEN)
        with self.assertRaises(RuntimeError):
            self._execute()
        failed = self._grant()
        self.broker.clock = lambda: NOW + timedelta(minutes=6)
        self.remote.merge_exact_head.side_effect = None
        self.remote.merge_exact_head.return_value = {"merged": True, "reason": "ok", "sha": "c" * 40}
        later = self._execute()
        self.assertEqual((later.status, later.code, later.grant_id),
                         ("refused", "access.binding_failed", failed.id))
        self.remote.merge_exact_head.assert_called_once()
        self.remote.observe_pull_request_completion.assert_not_called()

    def test_raised_merge_error_propagates_even_when_observed_merged(self):
        failure = RuntimeError("merge API unavailable")
        self.remote.merge_exact_head.side_effect = failure
        self.remote.observe_pull_request_completion.return_value = self._observed()
        with self.assertRaises(RuntimeError) as raised:
            self._execute()
        self.assertIs(raised.exception, failure)
        statuses = [node.payload["access_status"] for node in self.graph.iter_type("Receipt")]
        self.assertNotIn("success", statuses)
        self.assertIn("failure", statuses)
        self.remote.merge_exact_head.assert_called_once()

    def test_raised_merge_error_is_journaled_and_reraised_without_replay(self):
        failure = RuntimeError("merge API unavailable")
        self.remote.merge_exact_head.side_effect = failure
        self.remote.observe_pull_request_completion.side_effect = RuntimeError("API unavailable")
        with self.assertRaises(RuntimeError) as raised:
            self._execute()
        self.assertIs(raised.exception, failure)
        grant = self._grant()
        receipts = [node.payload for node in self.graph.iter_type("Receipt")
                    if node.payload.get("grant_id") == grant.id]
        self.assertCountEqual([(p["access_status"], p["code"]) for p in receipts],
                              [("intent", "access.intent_recorded"),
                               ("failure", "access.provider_failure")])
        self.assertNotIn("access.reconciliation_unresolved", [p["code"] for p in receipts])
        later = self.broker.execute(
            grant=grant, request=AccessBrokerTest._request(grant), approval_check=lambda _: None,
            mutate=self.remote.merge_exact_head, observe=lambda: (Observation.ABSENT, None))
        self.assertEqual((later.status, later.code), ("failure", "access.provider_failure"))
        self.remote.merge_exact_head.assert_called_once()

    def _execute_explicit(self, **options):
        return brokered_merge_exact_head(
            self.remote, self.record, broker=self.broker, mission_id="mission-1", run_id="run-1",
            merge_grants=self.merge_grants, reviewed_candidate_digest="review-1",
            expected_base="a" * 40, delegated_by="owner", **options)

    def _without_merge_grant(self):
        (Path(self.tmp.name) / "state" / "merge_delegation.json").unlink()
        self.assertIsNone(self.merge_grants.current())
        self.remote.merge_exact_head.side_effect = None
        self.remote.merge_exact_head.return_value = {"merged": True, "reason": "ok", "sha": "c" * 40}

    def test_explicit_delegated_merge_needs_no_merge_grant_and_merges_once(self):
        self._without_merge_grant()
        result = self._execute_explicit()
        self.assertTrue(result.ok)
        self.assertEqual(self._grant().approving_answer_id, deliver._explicit_merge_identity(
            "owner", "mission-1", self.record.head_commit))
        self.assertEqual(self._grant().target, {"number": 7, "head_commit": "b" * 40})
        self.assertEqual(self._execute_explicit(), result)
        self.remote.merge_exact_head.assert_called_once_with(self.record, expected_base="a" * 40)
        self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
                            "approving_answer_id": self._grant().approving_answer_id},
                            {"creator": "owner"})
        self.record = replace(self.record, number=8)
        self.assertEqual(self._execute_explicit().code, "access.grant_revoked")
        self.remote.merge_exact_head.assert_called_once()

    def test_head_changed_after_an_explicit_request_never_merges(self):
        self._without_merge_grant()
        moved = replace(self.record, head_commit="d" * 40)
        self.remote.observe_pull_request_completion.return_value = self._observed(
            PullRequestOutcome.OPEN, head_commit="d" * 40)
        self.record = moved
        result = self._execute_explicit(reviewed_head="b" * 40)
        self.assertEqual((result.status, result.code), ("refused", "access.target_mismatch"))
        self.remote.merge_exact_head.assert_not_called()

    def _service(self):
        return SimpleNamespace(graph=self.graph, access_broker=self.broker,
                               merge_grants=self.merge_grants, _set_blocked=Mock())

    def test_service_uses_broker_and_records_receipt_outcome(self):
        service = self._service()
        run = self.graph.put_node("Run", {"mission_id": "mission-1"}, {"creator": "agentos"})
        with patch.object(MissionService, "_approved_review_digest", return_value="review-1"):
            result = MissionService._brokered_merge(
                service, self.remote, self.record, run, "mission-1", expected_base="a" * 40)
        self.assertTrue(result["merged"])
        outcome = next(n for n in self.graph.iter_type("Receipt")
                       if n.payload.get("effect") == "merge_access_outcome")
        self.assertEqual(outcome.payload["status"], "success")
        self.assertEqual(outcome.payload["grant_id"], self._grant().id)
        service._set_blocked.assert_not_called()
        source = inspect.getsource(MissionService)
        self.assertNotIn("remote.merge_exact_head(", source)

    def test_service_records_a_broker_refusal_as_the_merge_blocker(self):
        service = self._service()
        self._set_grant(active=False)
        run = self.graph.put_node("Run", {"mission_id": "mission-1"}, {"creator": "agentos"})
        with patch.object(MissionService, "_approved_review_digest", return_value="review-1"):
            result = MissionService._brokered_merge(
                service, self.remote, self.record, run, "mission-1", expected_base="a" * 40)
        self.assertEqual((result["merged"], result["reason"], result["blocker"]),
                         (False, "access.approval_revoked", "access_broker"))
        service._set_blocked.assert_called_once_with(
            "mission-1", "merge blocked: access.approval_revoked")
        self.remote.merge_exact_head.assert_not_called()

    def test_service_explicit_merge_is_not_refused_without_a_merge_grant(self):
        service = self._service()
        self._without_merge_grant()
        run = self.graph.put_node("Run", {"mission_id": "mission-1"}, {"creator": "agentos"})
        with patch.object(MissionService, "_approved_review_digest", return_value="review-1"):
            result = MissionService._brokered_merge(
                service, self.remote, self.record, run, "mission-1", expected_base="a" * 40,
                delegated_by="brian")
        self.assertTrue(result["merged"])
        self.assertNotIn("blocker", result)
        service._set_blocked.assert_not_called()
        self.remote.merge_exact_head.assert_called_once()


class BrokeredDeliveryHeadTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.broker = AccessBroker(self.graph, clock=lambda: NOW)
        self.record = PullRequestRecord(7, "https://github.com/acme/private/pull/7",
            "acme/private", "main", "agentos/run-1", "b" * 40, True)
        self.expected = "c" * 40
        self.merge_grants = MergeGrantAuthority(self.root / "state", self.graph)
        self._set_grant()
        self.remote = GitHubDraftRemote(self.root)
        self.remote._git = Mock(side_effect=self._git)
        self.remote._remote_ref = Mock(return_value=self.expected)
        self.pushes = []
        self.timeout = False

    def _set_grant(self, **changes):
        return self.merge_grants.set(**{
            "active": True, "scope": "merge", "granted_by": "owner",
            "repos": [self.record.repository], **changes})

    def _git(self, *args):
        if args[0] == "rev-parse":
            self.assertEqual(args, ("rev-parse", "--verify", f"{self.expected}^{{commit}}"))
            return self.expected
        self.assertEqual(args, ("push", "origin",
                                f"{self.expected}:refs/heads/{self.record.head_branch}"))
        self.assertTrue(self._intents(), "durable broker intent must precede the push")
        self.pushes.append(args)
        if self.timeout:
            raise TimeoutError("push outcome unknown")
        self.remote._remote_ref.return_value = self.expected
        return ""

    def _execute(self):
        return brokered_push_delivery_head(
            self.remote, self.record, self.expected, broker=self.broker,
            mission_id="mission-1", run_id="run-1", merge_grants=self.merge_grants,
            reviewed_candidate_digest="review-1")

    def _intents(self):
        return [node for node in self.graph.iter_type("Receipt")
                if node.payload.get("access_status") == "intent"]

    def _after_intent(self, change):
        append = self.broker._append
        def write(tx, grant, status, *args):
            node = append(tx, grant, status, *args)
            if status == "intent":
                change()
            return node
        with patch.object(self.broker, "_append", side_effect=write):
            return self._execute()

    def test_exact_commit_branch_repository_and_approval_are_bound_to_one_use(self):
        first = self._execute()
        self.assertTrue(first.ok, first)
        grant = AccessGrant.from_payload(self._intents()[0].payload["grant"])
        self.assertEqual(grant.operation, "git.push.delivery_head")
        self.assertEqual(grant.target, {"head_branch": self.record.head_branch,
                                       "head_commit": self.expected})
        self.assertEqual(grant.destination, {"repository": self.record.repository,
                                             "ref": f"refs/heads/{self.record.head_branch}"})
        self.assertEqual(grant.repository, self.record.repository)
        self.assertEqual((grant.mission_id, grant.run_id), ("mission-1", "run-1"))
        self.assertEqual(grant.use_limit, 1)
        self.assertEqual(grant.approving_answer_id, content_digest(self.merge_grants.current()))
        self.assertEqual(self._execute(), first)
        self.assertEqual(len(self.pushes), 1)
        self.assertEqual(len(self._intents()), 1)

    def test_changed_bindings_are_refused_without_another_push(self):
        self._execute()
        original = AccessGrant.from_payload(self._intents()[0].payload["grant"])
        for field, value, code in (
                ("repository", "other/repo", "access.repository_mismatch"),
                ("target", {**original.target, "head_commit": "d" * 40}, "access.target_mismatch"),
                ("target", {**original.target, "head_branch": "other"}, "access.target_mismatch"),
                ("destination", {**original.destination, "ref": "refs/heads/main"},
                 "access.destination_mismatch")):
            with self.subTest(field=field, value=value), patch.object(
                    self.broker, "prior_grant", return_value=replace(original, **{field: value})):
                self.assertEqual(self._execute().code, code)
        self.assertEqual(len(self.pushes), 1)

    def test_revoked_access_grant_never_pushes(self):
        self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
            "approving_answer_id": content_digest(self.merge_grants.current())}, {"creator": "owner"})
        self.assertEqual(self._execute().code, "access.grant_revoked")
        self.assertFalse(self.pushes)

    def test_access_revocation_after_intent_prevents_push(self):
        receipt = self._after_intent(lambda: self.graph.put_node("Receipt", {
            "effect": "access_grant_revocation",
            "approving_answer_id": content_digest(self.merge_grants.current())}, {"creator": "owner"}))
        self.assertEqual(receipt.code, "access.grant_revoked")
        self.assertFalse(self.pushes)

    def test_missing_inactive_and_noncovering_merge_grants_never_push(self):
        for changes in ({"active": False}, {"repos": ["acme/other"]}):
            with self.subTest(changes=changes):
                self._set_grant(**changes)
                self.assertEqual(self._execute().code, "access.approval_revoked")
        (self.root / "state" / "merge_delegation.json").unlink()
        self.assertEqual(self._execute().code, "access.approval_revoked")
        self.assertFalse(self.pushes)

    def test_revoked_changed_or_narrowed_merge_grant_after_intent_never_pushes(self):
        for index, changes in enumerate(({"active": False}, {"scope": "changed"}, {"repos": ["acme/other"]})):
            with self.subTest(changes=changes):
                self._set_grant(scope=f"initial-{index}")
                receipt = self._after_intent(lambda: self._set_grant(**changes))
                self.assertEqual(receipt.code, "access.approval_revoked")
        self.assertFalse(self.pushes)

    def _timeout(self):
        self.timeout = True
        receipt = self._execute()
        self.assertEqual((receipt.status, receipt.code),
                         ("unresolved", "access.provider_timeout_unresolved"))
        self.remote._remote_ref.assert_not_called()

    def test_timeout_then_expected_remote_head_settles_without_second_push(self):
        self._timeout()
        settled = self._execute()
        self.assertTrue(settled.ok, settled)
        self.remote._remote_ref.assert_called_once_with(
            f"refs/heads/{self.record.head_branch}", required=True)
        self.assertEqual(self._execute(), settled)
        self.assertEqual(len(self.pushes), 1)

    def test_timeout_then_prior_remote_head_allows_one_push_under_a_fresh_grant(self):
        self._timeout()
        self.remote._remote_ref.return_value = self.record.head_commit
        self.timeout = False
        settled = self._execute()
        self.assertTrue(settled.ok, settled)
        self.assertEqual(self._execute(), settled)
        self.assertEqual(len(self.pushes), 2)
        self.assertEqual(len(self._intents()), 2)
        self.assertNotEqual(self._intents()[0].payload["grant_id"],
                            self._intents()[1].payload["grant_id"])

    def test_timeout_then_unrelated_missing_or_unreadable_ref_stays_unresolved(self):
        self._timeout()
        for observed in ("d" * 40, None, RuntimeError("remote unavailable")):
            with self.subTest(observed=observed):
                self.remote._remote_ref.side_effect = observed if isinstance(observed, Exception) else None
                self.remote._remote_ref.return_value = observed
                self.assertEqual(self._execute().status, "unresolved")
        self.assertEqual(len(self.pushes), 1)

    def test_revocation_after_timeout_prevents_any_retry(self):
        self._timeout()
        self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
            "approving_answer_id": content_digest(self.merge_grants.current())}, {"creator": "owner"})
        self.assertEqual(self._execute().code, "access.grant_revoked")
        self.assertEqual(len(self.pushes), 1)
        self.remote._remote_ref.assert_not_called()

    def test_service_reconciliation_records_broker_refusal_without_pushing(self):
        service = object.__new__(MissionService)
        service.graph, service.access_broker = self.graph, self.broker
        service.merge_grants = self.merge_grants
        service._event = Mock()
        mission = self.graph.put_node("Mission", {"repository": {"slug": self.record.repository},
            "verification_commands": [["python3", "-c", "pass"]]}, {"creator": "agentos"})
        run = self.graph.put_node("Run", {}, {"creator": "agentos"})
        pr = self.graph.put_node("PullRequest", {}, {"creator": "agentos"})
        self.remote.resolve_merge_inputs = Mock(return_value={"base": "a" * 40})
        self.remote.prospective_merge_gate = Mock()
        service._redelivery_conflict_gate = Mock(return_value={
            "disposition": "green", "baseline_regeneration": {"regenerated": True},
            "prospective": self.expected})
        self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
            "approving_answer_id": content_digest(self.merge_grants.current())}, {"creator": "owner"})
        with patch.object(self.merge_grants, "automatic", return_value=self.merge_grants.current()):
            result = service._attempt_baselines_conflict_resolution_locked(
                mission.id, run, pr, self.record, self.remote, {"mergeable": "CONFLICTING"})
        self.assertIsNone(result)
        service._event.assert_called_once()
        event = service._event.call_args.args
        self.assertEqual(event[:2], (run.id, "delivery.baselines_conflict_resolution"))
        self.assertEqual((event[2]["outcome"], event[2]["reason"]),
                         ("failed", "access.grant_revoked"))
        self.assertFalse(self.pushes)
        self.assertNotIn("remote.push_delivery_head(", inspect.getsource(MissionService))


class BrokeredGatedMainTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("agentos.merge_grant.policy_mod.get_bool", return_value=True))
        self.broker = AccessBroker(self.graph, clock=lambda: NOW)
        self.record = PullRequestRecord(19, "https://github.com/acme/private/pull/19",
            "acme/private", "main", "agentos/gated", "b" * 40, True)
        self.gate = {"disposition": "green", "base": "a" * 40, "prospective": "c" * 40}
        self.merge_grants = MergeGrantAuthority(self.root / "state", self.graph)
        self.merge_grants.set(active=True, scope="gated-main", granted_by="owner", repos=[self.record.repository])
        self.approval = self.merge_grants.current()
        self.remote = SimpleNamespace(repository_root=self.root,
            push_gated_main=Mock(side_effect=self._push),
            _remote_ref=Mock(return_value=self.gate["prospective"]))

    def _push(self, record, commit, *, expected_base):
        self.assertTrue(self._intents(), "push requires a durable intent")
        self.assertEqual((record, commit, expected_base),
                         (self.record, self.gate["prospective"], self.gate["base"]))
        return {"merged": True, "sha": commit}

    def _execute(self):
        return brokered_push_gated_main(self.remote, self.record, self.gate,
            broker=self.broker, workspace=self.remote.repository_root, mission_id="gated-mission",
            run_id="gated-run", merge_grants=self.merge_grants, merge_grant=self.approval)

    def _intents(self):
        return [node for node in self.graph.iter_type("Receipt")
                if node.payload.get("operation") == "git.push.gated_main"
                and node.payload.get("access_status") == "intent"]

    def _refused(self, code):
        with self.assertRaises(deliver.DeliveryError) as caught:
            self._execute()
        self.assertEqual(caught.exception.code, code)
        self.remote.push_gated_main.assert_not_called()

    def _change_after_intent(self, change):
        append = self.broker._append
        def record(tx, grant, status, *args):
            node = append(tx, grant, status, *args)
            if status == "intent":
                change()
            return node
        return patch.object(self.broker, "_append", side_effect=record)

    def test_gate_grant_commit_base_and_main_are_bound_to_one_use(self):
        receipt, result = self._execute()
        self.assertTrue(receipt.ok, receipt)
        self.assertEqual(result, {"merged": True, "sha": self.gate["prospective"]})
        grant = AccessGrant.from_payload(self._intents()[0].payload["grant"])
        self.assertEqual(grant.target, {"commit": self.gate["prospective"], "base": self.gate["base"]})
        self.assertEqual(grant.destination, {"repository": self.record.repository, "ref": "refs/heads/main"})
        self.assertEqual((grant.workspace, grant.repository, grant.mission_id, grant.run_id, grant.use_limit),
                         (str(self.root.resolve()), self.record.repository, "gated-mission", "gated-run", 1))
        self.assertEqual(grant.approving_answer_id, content_digest(self.approval))
        self.assertEqual(grant.reviewed_candidate_digest, content_digest(self.gate))
        self.assertEqual(receipt.result, {"number": self.record.number, "url": self.record.url})
        self.assertEqual(self._execute(), (receipt, result))
        self.remote.push_gated_main.assert_called_once()
        self.remote._remote_ref.assert_not_called()

    def test_prospective_remote_without_remote_ref_succeeds_once(self):
        self.remote = SimpleNamespace(repository_root=self.root, push_gated_main=Mock(side_effect=self._push))
        receipt, result = self._execute()
        self.assertTrue(receipt.ok, receipt)
        self.assertEqual(result, {"merged": True, "sha": self.gate["prospective"]})
        self.assertEqual(self._execute(), (receipt, result))
        self.remote.push_gated_main.assert_called_once_with(
            self.record, self.gate["prospective"], expected_base=self.gate["base"])

    def test_changed_commit_and_base_never_push(self):
        for field in ("prospective", "base"):
            self.merge_grants.set(active=True, scope=field, granted_by="owner", repos=[self.record.repository])
            self.approval = self.merge_grants.current()
            original = self.gate[field]
            with self.subTest(field=field), self._change_after_intent(
                    lambda: self.gate.update({field: "d" * 40})):
                self._refused("access.target_mismatch")
            self.gate[field] = original

    def test_revoked_access_grant_never_pushes(self):
        with self._change_after_intent(lambda: self.graph.put_node("Receipt", {
                "effect": "access_grant_revocation", "approving_answer_id": content_digest(self.approval)},
                {"creator": "owner"})):
            self._refused("access.grant_revoked")

    def test_merge_grant_no_longer_covering_repository_never_pushes(self):
        with self._change_after_intent(lambda: self.merge_grants.set(
                active=True, scope="narrowed", granted_by="owner", repos=["acme/other"])):
            self._refused("access.approval_revoked")

    def test_automatic_merge_switch_revoked_after_intent_never_pushes(self):
        with self._change_after_intent(lambda: self.enterContext(
                patch("agentos.merge_grant.policy_mod.get_bool", return_value=False))):
            self._refused("access.approval_revoked")

    def test_missing_inactive_and_noncovering_grants_never_push(self):
        for active, repos in ((False, [self.record.repository]), (True, ["acme/other"])):
            self.merge_grants.set(active=active, scope="unavailable", granted_by="owner", repos=repos)
            self.approval = self.merge_grants.current()
            self._refused("access.approval_revoked")
        self.merge_grants._path.unlink()
        self._refused("access.approval_revoked")

    def test_non_green_gate_never_pushes(self):
        self.gate["disposition"] = "verification_failed"
        self._refused("access.gate_not_green")

    def test_gate_turning_red_after_intent_never_pushes(self):
        with self._change_after_intent(lambda: self.gate.update(disposition="verification_failed")):
            self._refused("access.gate_not_green")

    def test_other_gate_content_changing_after_intent_never_pushes(self):
        with self._change_after_intent(lambda: self.gate.update(tree="changed")):
            self._refused("access.reviewed_candidate_stale")

    def _timeout(self):
        self.remote.push_gated_main.side_effect = TimeoutError("response lost")
        with self.assertRaises(TimeoutError) as caught:
            self._execute()
        self.assertEqual(caught.exception.receipt.status, "unresolved")
        self.remote._remote_ref.assert_not_called()

    def test_lost_response_is_settled_by_remote_main_without_push(self):
        self._timeout()
        receipt, result = self._execute()
        self.assertTrue(receipt.ok, receipt)
        self.assertEqual(result, {"merged": True, "sha": self.gate["prospective"]})
        self.remote._remote_ref.assert_called_once_with("refs/heads/main", required=True)
        self.assertEqual(self._execute(), (receipt, result))
        self.remote.push_gated_main.assert_called_once()

    def test_remote_main_at_base_permits_one_fresh_grant_and_push(self):
        self._timeout()
        self.remote._remote_ref.return_value = self.gate["base"]
        self.remote.push_gated_main.side_effect = self._push
        receipt, result = self._execute()
        self.assertTrue(receipt.ok, receipt)
        self.assertEqual(self._execute(), (receipt, result))
        self.assertEqual(self.remote.push_gated_main.call_count, 2)
        self.assertEqual(len({node.payload["grant_id"] for node in self._intents()}), 2)

    def test_other_missing_and_unreadable_remote_heads_stay_unresolved(self):
        self._timeout()
        for value in ("d" * 40, None, OSError("unreadable")):
            with self.subTest(value=value):
                self.remote._remote_ref.side_effect = value if isinstance(value, Exception) else None
                self.remote._remote_ref.return_value = value
                with self.assertRaises(TimeoutError):
                    self._execute()
        self.remote.push_gated_main.assert_called_once()

    def test_preflight_and_delivery_errors_reach_caller_unchanged_after_journaling(self):
        for preflight in (False, True):
            error = deliver.DeliveryError("merge.inputs_changed")
            if preflight:
                error = deliver.DeliveryPreflightRefused(error, record=self.record,
                    prospective=self.gate["prospective"], expected_base=self.gate["base"])
            self.remote.push_gated_main.side_effect = error
            # Use a distinct exact binding for each error's journal.
            self.gate["case"] = str(preflight)
            with self.assertRaises(deliver.DeliveryError) as caught:
                self._execute()
            self.assertIs(caught.exception, error)
            if preflight:
                self.assertTrue(error.gated_main_refusal_safe)
            grant_id = next(node.payload["grant_id"] for node in self._intents()
                            if node.payload["grant"]["reviewed_candidate_digest"] == content_digest(self.gate))
            receipts = [node for node in self.graph.iter_type("Receipt") if node.payload.get("grant_id") == grant_id]
            self.assertTrue(any(node.payload.get("access_status") == "unresolved" for node in receipts))
            self.assertFalse(any(node.payload.get("access_status") == "success" for node in receipts))
        self.assertEqual(self.remote.push_gated_main.call_count, 2)
        self.remote._remote_ref.assert_not_called()

    def test_invalid_provider_results_are_never_broker_successes(self):
        for result in ({"merged": False, "sha": "c" * 40}, {"merged": True, "sha": "d" * 40}):
            self.gate["case"] = str(result)
            self.remote.push_gated_main.side_effect = None
            self.remote.push_gated_main.return_value = result
            with self.assertRaises(TimeoutError):
                self._execute()
        self.assertFalse(any(node.payload.get("access_status") == "success"
                             for node in self.graph.iter_type("Receipt")))

    def test_refusal_after_an_uncertain_push_cannot_clear_the_issued_call(self):
        self._timeout()
        self.remote._remote_ref.return_value = self.gate["base"]
        error = deliver.DeliveryPreflightRefused(deliver.DeliveryError("merge.inputs_changed"),
            record=self.record, prospective=self.gate["prospective"], expected_base=self.gate["base"])
        self.remote.push_gated_main.side_effect = error
        with self.assertRaises(deliver.DeliveryPreflightRefused) as caught:
            self._execute()
        self.assertIs(caught.exception, error)
        self.assertFalse(error.gated_main_refusal_safe)


if __name__ == "__main__":
    unittest.main()
