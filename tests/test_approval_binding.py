"""Action-bound approval cards: every consumption site revalidates its binding.

Each site keeps the binding it already had; this suite proves the envelope
around it (digest, expiry, policy version, answering authority) is checked
at the moment the answer drives an action, and that each refusal carries its
named code.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import approval_binding, brain_delegation, brain_trust, governance_config
from agentos.ids import content_digest
from agentos import policy as policy_mod
from agentos.errors import ServiceError
from agentos.graph import GraphError
from agentos.mission import mission_digest
from agentos.service import MissionService, RecoveryEligibility
from agentos.storage import delivery_execution
from agentos.storage.database import StorageError
from agentos.storage.delivery_recovery_cards import stale
from agentos.delivery_cards import recovery_action_digest

from tests.factories import NativeGraphCase
from tests.test_brain_delegation import GrantFixture

NOW = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
BASE = "a" * 40


class IsolatedPolicy(NativeGraphCase):
    """A disposable state root for the process-default policy store."""

    def setUp(self):
        super().setUp()
        self._prev = os.environ.get("AGENTOS_STATE_ROOT")
        os.environ["AGENTOS_STATE_ROOT"] = str(self.root)
        policy_mod.reset_store()
        self.addCleanup(self._restore)

    def _restore(self):
        if self._prev is None:
            os.environ.pop("AGENTOS_STATE_ROOT", None)
        else:
            os.environ["AGENTOS_STATE_ROOT"] = self._prev
        policy_mod.reset_store()

    def move_policy(self, key="workflow.mode", value="high_assurance"):
        policy_mod.set_value(key, value, "test", graph=self.graph)


class BindingHelperTest(IsolatedPolicy):
    def test_governance_changes_only_compare_recorded_components(self):
        recorded = {"components": {"same": "a", "moved": "b", "missing": "c"}}
        current = {"components": {"same": "a", "moved": "d", "new": "e"}}
        self.assertEqual(governance_config.changed(recorded, current), ["missing", "moved"])
        self.assertEqual(governance_config.changed({}, current), [])

    def test_issue_records_digest_window_and_policy_version(self):
        binding = approval_binding.issue("sha256:x", now=NOW)
        self.assertEqual(binding["action_digest"], "sha256:x")
        self.assertEqual(binding["issued_at"], "2026-10-12T12:00:00.000Z")
        self.assertEqual(binding["expires_at"], "2026-10-15T12:00:00.000Z")
        self.assertEqual(binding["policy_digest"], policy_mod.version()["digest"])
        self.assertEqual(approval_binding.revalidate(binding, digest="sha256:x", now=NOW), binding)

    def test_an_authorizing_change_names_the_open_cards_it_would_void(self):
        live = SimpleNamespace(id="card-live", payload={"approval_binding": approval_binding.issue("sha256:x")})
        stale = SimpleNamespace(id="card-stale", payload={"approval_binding": {
            **approval_binding.issue("sha256:y"), "policy_digest": "sha256:older"}})
        unbound = SimpleNamespace(id="card-unbound", payload={})
        cards = [live, stale, unbound]
        self.assertEqual(approval_binding.voided_by_policy_change(cards, "workflow.mode"), ["card-live"])
        self.assertEqual(approval_binding.voided_by_policy_change(cards, "jobs.history_retention_days"), [],
                         "a non-authorizing key voids nothing")

    def test_ttl_policy_bounds_the_window(self):
        policy_mod.set_value(approval_binding.TTL_POLICY_KEY, 1, "test", graph=self.graph)
        binding = approval_binding.issue("sha256:x", now=NOW)
        self.assertEqual(binding["expires_at"], "2026-10-12T13:00:00.000Z")
        policy_mod.set_value(approval_binding.TTL_POLICY_KEY, 9999, "test", graph=self.graph)
        self.assertEqual(policy_mod.get_int(approval_binding.TTL_POLICY_KEY), 720)

    def test_missing_binding_is_refused(self):
        with self.assertRaises(approval_binding.ApprovalBindingError) as caught:
            approval_binding.revalidate(None, digest="sha256:x", now=NOW)
        self.assertEqual(caught.exception.code, "approval.binding_missing")
        self.assertTrue(approval_binding.expired(None))

    def test_digest_mismatch_is_refused(self):
        binding = approval_binding.issue("sha256:x", now=NOW)
        with self.assertRaises(approval_binding.ApprovalBindingError) as caught:
            approval_binding.revalidate(binding, digest="sha256:y", now=NOW)
        self.assertEqual(caught.exception.code, "approval.digest_mismatch")

    def test_expiry_is_refused_at_consumption_and_for_a_late_answer(self):
        binding = approval_binding.issue("sha256:x", now=NOW)
        late = NOW + timedelta(hours=72, seconds=1)
        with self.assertRaises(approval_binding.ApprovalBindingError) as caught:
            approval_binding.revalidate(binding, digest="sha256:x", now=late)
        self.assertEqual(caught.exception.code, "approval.expired")
        with self.assertRaises(approval_binding.ApprovalBindingError) as caught:
            approval_binding.revalidate(binding, digest="sha256:x", now=NOW,
                                        answered_at=approval_binding._stamp(late))
        self.assertEqual(caught.exception.code, "approval.expired")
        self.assertTrue(approval_binding.expired(binding, now=late))
        self.assertFalse(approval_binding.expired(binding, now=NOW))

    def test_authorizing_policy_change_refuses_and_cosmetic_change_does_not(self):
        binding = approval_binding.issue("sha256:x", now=NOW)
        self.move_policy("brain.enabled", False)
        approval_binding.revalidate(binding, digest="sha256:x", now=NOW)
        self.move_policy()
        with self.assertRaises(approval_binding.ApprovalBindingError) as caught:
            approval_binding.revalidate(binding, digest="sha256:x", now=NOW)
        self.assertEqual(caught.exception.code, "approval.policy_moved")
        self.assertEqual(caught.exception.detail["issued_under"], binding["policy_event_id"])
        # Restoring the value restores the version: the digest covers values, not events.
        self.move_policy("workflow.mode", "guarded")
        approval_binding.revalidate(binding, digest="sha256:x", now=NOW)
        self.assertTrue(policy_mod.authorizing_key("approval.card_ttl_hours"))
        self.assertFalse(policy_mod.authorizing_key("brain.enabled"))

    def test_a_new_authorizing_key_at_its_default_keeps_the_version(self):
        """2026-11-14: a release added an authorizing key at its default and
        every open approval card failed as approval.policy_moved."""
        import dataclasses
        binding = approval_binding.issue("sha256:x", now=NOW)
        entry = policy_mod.REGISTRY["admission.max_concurrent_per_repo"]
        added = dataclasses.replace(entry, key="admission.fixture_new_key")
        with mock.patch.dict(policy_mod.REGISTRY, {"admission.fixture_new_key": added}):
            self.assertTrue(policy_mod.authorizing_key("admission.fixture_new_key"))
            approval_binding.revalidate(binding, digest="sha256:x", now=NOW)

    def test_revoked_answering_authority_is_refused(self):
        binding = approval_binding.issue("sha256:x", now=NOW)
        answer = self.graph.put_node("Answer", {"choice": "approve"}, {"creator": "brian"})
        approval_binding.revalidate(binding, digest="sha256:x", now=NOW,
                                    graph=self.graph, answer_id=answer.id)
        self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
                                        "approving_answer_id": answer.id}, {"creator": "agentos"})
        with self.assertRaises(approval_binding.ApprovalBindingError) as caught:
            approval_binding.revalidate(binding, digest="sha256:x", now=NOW,
                                        graph=self.graph, answer_id=answer.id)
        self.assertEqual(caught.exception.code, "approval.authority_revoked")

    def test_legacy_answer_window_starts_at_its_creation(self):
        answer = self.graph.put_node("Answer", {"choice": "approve"}, {"creator": "brian"})
        binding = approval_binding.legacy_binding(answer, digest="sha256:x")
        created = approval_binding.parse_time(answer.created_at)
        self.assertEqual(approval_binding.parse_time(binding["expires_at"]),
                         created + timedelta(hours=72))
        self.assertEqual(binding["policy_digest"], "")
        approval_binding.revalidate(binding, digest="sha256:x", now=created)
        with self.assertRaises(approval_binding.ApprovalBindingError) as caught:
            approval_binding.revalidate(binding, digest="sha256:x",
                                        now=created + timedelta(hours=73))
        self.assertEqual(caught.exception.code, "approval.expired")


class MissionDecisionTest(IsolatedPolicy):
    def setUp(self):
        super().setUp()
        self.payload = {"goal": "bounded change", "repository": {"base_commit": BASE}}
        self.mission = self.graph.put_node("Mission", self.payload, {"creator": "fixture"})

    def card(self, *, target=None, edge_kind="asserted", **changes):
        digest = mission_digest(self.payload)
        card = self.graph.put_node("Decision", {"options": ["approve", "revise", "discard"],
            "mission_digest": digest, "base_commit": BASE,
            approval_binding.BINDING_FIELD: approval_binding.issue(digest), **changes}, {"creator": "fixture"})
        self.graph.put_edge(card.id, target or self.mission.id, "decides", kind=edge_kind,
                            **({"method": "fixture"} if edge_kind == "derived" else {}))
        return card

    def check(self, card):
        return approval_binding.require_mission_decision(
            self.graph, self.mission.id, self.payload, card.id if card else None)

    def test_exact_current_asserted_card_is_required(self):
        self.assertEqual(self.check(self.card()).type, "Decision")
        with self.assertRaises(ServiceError) as caught:
            self.check(None)
        self.assertEqual(caught.exception.code, "approve.decision_missing")

    def test_wrong_or_derived_target_cannot_approve(self):
        other = self.graph.put_node("Mission", self.payload, {"creator": "fixture"})
        for card in (self.card(target=other.id), self.card(edge_kind="derived")):
            with self.assertRaises(ServiceError) as caught:
                self.check(card)
            self.assertEqual(caught.exception.code, "approve.decision_target_mismatch")

    def test_wrong_kind_or_superseded_card_cannot_approve(self):
        old = self.card()
        new = self.card()
        self.graph.put_edge(new.id, old.id, "supersedes")
        for card in (old, self.card(kind="engine_reroute"),
                     self.card(options=["authorize"])):
            with self.assertRaises(ServiceError) as caught:
                self.check(card)
            self.assertEqual(caught.exception.code, "approve.decision_invalid")

    def test_card_digest_base_and_binding_must_match(self):
        for changes, code in (({"mission_digest": "sha256:other"}, "approval.digest_mismatch"),
                              ({"base_commit": "b" * 40}, "approval.base_commit_mismatch"),
                              ({approval_binding.BINDING_FIELD: approval_binding.issue("sha256:other")},
                               "approval.digest_mismatch")):
            with self.subTest(changes=changes), self.assertRaises(ServiceError) as caught:
                self.check(self.card(**changes))
            self.assertEqual(caught.exception.code, code)

    def test_settled_card_never_accepts_a_second_approval(self):
        card = self.card()
        answer = self.graph.put_node("Answer", {"choice": "discard"}, {"creator": "fixture"})
        self.graph.put_edge(answer.id, card.id, "answers")
        with self.assertRaises(ServiceError) as caught:
            self.check(card)
        self.assertEqual(caught.exception.code, "decision.already_answered")


class AnswerTimeTest(IsolatedPolicy):
    """Answering a bound card (service.answer_decision, brain_trust) is refused outside its window."""

    def _card(self, **binding_overrides):
        binding = {**approval_binding.issue("sha256:x", now=NOW), **binding_overrides}
        return self.graph.put_node("Decision", {
            "kind": "brain_action_ratification", "options": ["ratify", "reverse"],
            approval_binding.BINDING_FIELD: binding}, {"creator": "agentos"})

    def test_unbound_or_live_card_is_answerable(self):
        plain = self.graph.put_node("Decision", {"options": ["approve"]}, {"creator": "agentos"})
        approval_binding.require_answerable(plain)
        approval_binding.require_answerable(self._card(), now=NOW)

    def test_expired_card_cannot_be_answered(self):
        card = self._card(expires_at="2026-10-12T11:59:59.000Z")
        with self.assertRaises(approval_binding.ApprovalBindingError) as caught:
            approval_binding.require_answerable(card, now=NOW)
        self.assertEqual(caught.exception.code, "approval.expired")
        with self.assertRaises(approval_binding.ApprovalBindingError) as caught:
            brain_trust.record_decision_answer(self.graph, card, "ratify", "brian", "browser")
        self.assertEqual(caught.exception.code, "approval.expired")
        self.assertEqual(self.graph.neighbors(card.id, edge_type="answers", direction="in"), [])

    def test_already_answered_is_refused_before_the_binding(self):
        card = self._card(expires_at="2026-10-12T11:59:59.000Z")
        with self.assertRaises(ServiceError) as caught:
            approval_binding.require_answerable(card, now=NOW, closed=True)
        self.assertEqual(caught.exception.code, "decision.already_answered")
        self.assertEqual(caught.exception.detail, card.id)

    def test_policy_moved_card_cannot_be_answered(self):
        card = self._card()
        self.move_policy()
        with self.assertRaises(approval_binding.ApprovalBindingError) as caught:
            approval_binding.require_answerable(card, now=NOW)
        self.assertEqual(caught.exception.code, "approval.policy_moved")


class MissionLaunchTest(IsolatedPolicy):
    """_start_run_admitted consumes the approval Answer through _launch_approval."""

    def setUp(self):
        super().setUp()
        self.payload = {"goal": "do the thing", "engine": "codex",
                        "repository": {"root": "/repo", "base_branch": "main",
                                       "base_commit": BASE}}
        self.mission = self.graph.put_node("Mission", self.payload, {"creator": "test"})
        self.digest = mission_digest(self.payload)
        self.card = self.graph.put_node("Decision", {
            "kind": "mission_approval", "mission_digest": self.digest, "base_commit": BASE,
            approval_binding.BINDING_FIELD: approval_binding.issue(self.digest, now=NOW),
        }, {"creator": "agentos"})
        self.graph.put_edge(self.card.id, self.mission.id, "decides")
        self.service = SimpleNamespace(graph=self.graph)

    def _answer(self, **extra):
        answer = self.graph.put_node("Answer", {
            "choice": "approve", "approver": "brian", "digest": self.digest,
            "base_commit": BASE, **extra}, {"creator": "brian"})
        self.graph.put_edge(answer.id, self.card.id, "answers")
        return answer

    def _launch(self, payload=None):
        return approval_binding.require_launch(
            self.graph, self.mission.id, dict(payload or self.payload),
            find=lambda mission_id, payload: MissionService._delivery_approval(
                self.service, mission_id, payload))

    def _stranded(self, key="workflow.mode", *, run_id=None):
        self.service._delivery_approval = lambda mission_id, payload: MissionService._delivery_approval(
            self.service, mission_id, payload)
        with mock.patch("agentos.projections.canonical_mission_rows", return_value=[{
                "mission_id": self.mission.id, "state": "APPROVED", "run_id": run_id}]) as rows:
            result = approval_binding.stranded_by_policy_change(self.service, key)
        if policy_mod.authorizing_key(key):
            rows.assert_called_once_with(self.graph, states=("APPROVED",))
        else:
            rows.assert_not_called()
        return result

    def test_policy_change_strands_current_approved_unstarted_mission(self):
        self._answer(**{approval_binding.BINDING_FIELD: approval_binding.issue(self.digest)})
        self.assertEqual(self._stranded(), [self.mission.id])

    def test_non_authorizing_change_does_not_strand_approved_mission(self):
        self._answer(**{approval_binding.BINDING_FIELD: approval_binding.issue(self.digest)})
        self.assertEqual(self._stranded("jobs.history_retention_days"), [])

    def test_policy_change_does_not_strand_already_started_mission(self):
        self._answer(**{approval_binding.BINDING_FIELD: approval_binding.issue(self.digest)})
        run = self.graph.put_node("Run", {}, {"creator": "test"})
        self.assertEqual(self._stranded(run_id=run.id), [])

    def test_policy_change_does_not_strand_different_policy_approval(self):
        self._answer(**{approval_binding.BINDING_FIELD: {
            **approval_binding.issue(self.digest), "policy_digest": "sha256:older"}})
        self.assertEqual(self._stranded(), [])

    def test_policy_change_does_not_strand_expired_or_unbound_approval(self):
        for binding in (None, approval_binding.issue(self.digest, now=NOW - timedelta(hours=73))):
            with self.subTest(binding=binding):
                self._answer(**{approval_binding.BINDING_FIELD: binding})
                self.assertEqual(self._stranded(), [])

    def test_policy_change_checks_newest_approval_only(self):
        self._answer(**{approval_binding.BINDING_FIELD: approval_binding.issue(self.digest)})
        self._answer(**{approval_binding.BINDING_FIELD: {
            **approval_binding.issue(self.digest), "policy_digest": "sha256:older"}})
        self.assertEqual(self._stranded(), [])

    def test_bound_answer_launches_the_exact_mission(self):
        answer = self._answer(
            **{approval_binding.BINDING_FIELD: approval_binding.issue(self.digest)})
        self.assertEqual(self._launch().id, answer.id)

    def test_changed_mission_has_no_binding_answer(self):
        self._answer(**{approval_binding.BINDING_FIELD: approval_binding.issue(self.digest)})
        with self.assertRaises(ServiceError) as caught:
            self._launch({**self.payload, "goal": "do another thing"})
        self.assertEqual(caught.exception.code, "approval.digest_mismatch")

    def test_expired_answer_is_refused(self):
        self._answer(**{approval_binding.BINDING_FIELD: approval_binding.issue(
            self.digest, now=NOW - timedelta(hours=73))})
        with self.assertRaises(ServiceError) as caught:
            self._launch()
        self.assertEqual(caught.exception.code, "approval.expired")

    def test_policy_moved_since_answer_is_refused(self):
        self._answer(**{approval_binding.BINDING_FIELD: approval_binding.issue(self.digest)})
        self.move_policy()
        with self.assertRaises(ServiceError) as caught:
            self._launch()
        self.assertEqual(caught.exception.code, "approval.policy_moved")

    def test_a_changed_governed_configuration_cannot_inherit_the_approval(self):
        # Roadmap E07: an altered tool schema or role preset needs a fresh approval.
        binding = approval_binding.issue(self.digest)
        self.assertEqual(set(binding["governance"]["components"]),
                         {"role_presets", "mcp_tools", "routing_policy", "model_adapters"})
        self._answer(**{approval_binding.BINDING_FIELD: binding})
        moved = {"components": {**binding["governance"]["components"], "mcp_tools": "f" * 64},
                 "digest": "sha256:moved"}
        with mock.patch("agentos.governance_config.snapshot", return_value=moved):
            with self.assertRaises(ServiceError) as caught:
                self._launch()
            # Other consumers of the same binding (delivery cards) are not re-asked.
            approval_binding.revalidate(binding, digest=self.digest)
        self.assertEqual(caught.exception.code, "approval.governance_changed")
        self.assertEqual(caught.exception.detail, {"changed": ["mcp_tools"]})
        self.assertEqual(self._launch().payload["approver"], "brian")

    def test_every_adapter_change_blocks_launch_until_approved_bytes_are_restored(self):
        with tempfile.TemporaryDirectory(dir=self.root) as temporary:
            root = Path(temporary)
            (root / "runner").mkdir()
            names = ("adapter.py", "claude.py", "codex.py", "grok.py", "hermes.py",
                     "kimi.py", "muse.py", "opencode.py")
            for name in ("role_presets.json", "routing_policy.json"):
                shutil.copyfile(governance_config.ROOT / name, root / name)
            for name in names:
                shutil.copyfile(governance_config.ROOT / "runner" / name, root / "runner" / name)
            with mock.patch.object(governance_config, "ROOT", root):
                binding = approval_binding.issue(self.digest)
                approved = binding["governance"]
                expected = hashlib.sha256(b"".join(
                    (root / "runner" / name).read_bytes() for name in sorted(names))).hexdigest()
                self.assertEqual(approved["components"]["model_adapters"], expected)
                answer = self._answer(**{approval_binding.BINDING_FIELD: binding})
                for name in names:
                    with self.subTest(adapter=name):
                        path = root / "runner" / name
                        original = path.read_bytes()
                        path.write_bytes(original + b"\n# changed after approval\n")
                        self.assertNotEqual(governance_config.snapshot()["digest"], approved["digest"])
                        with self.assertRaises(ServiceError) as caught:
                            self._launch()
                        self.assertEqual(caught.exception.code, "approval.governance_changed")
                        self.assertEqual(caught.exception.detail, {"changed": ["model_adapters"]})
                        path.write_bytes(original)
                        self.assertEqual(governance_config.snapshot(), approved)
                        self.assertEqual(self._launch().id, answer.id)
                path.unlink()
                with self.assertRaises(ServiceError) as caught:
                    self._launch()
                self.assertEqual(caught.exception.detail, {"changed": ["model_adapters"]})

    def test_approval_without_model_adapters_still_launches(self):
        binding = approval_binding.issue(self.digest)
        recorded = binding["governance"]["components"]
        recorded.pop("model_adapters")
        binding["governance"]["digest"] = content_digest(recorded)
        answer = self._answer(**{approval_binding.BINDING_FIELD: binding})
        self.assertEqual(self._launch().id, answer.id)

    def test_a_binding_recorded_before_governance_still_launches(self):
        binding = dict(approval_binding.issue(self.digest))
        binding.pop("governance")
        self._answer(**{approval_binding.BINDING_FIELD: binding})
        with mock.patch("agentos.governance_config.snapshot",
                        return_value={"components": {"mcp_tools": "x"}, "digest": "y"}):
            self.assertEqual(self._launch().payload["approver"], "brian")

    def test_revoked_answering_authority_is_refused(self):
        answer = self._answer(
            **{approval_binding.BINDING_FIELD: approval_binding.issue(self.digest)})
        self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
                                        "approving_answer_id": answer.id}, {"creator": "agentos"})
        with self.assertRaises(ServiceError) as caught:
            self._launch()
        self.assertEqual(caught.exception.code, "approval.authority_revoked")

    def test_legacy_answer_launches_inside_one_ttl_of_its_creation_only(self):
        answer = self._answer()
        self.assertEqual(self._launch().id, answer.id)
        later = approval_binding.parse_time(answer.created_at) + timedelta(hours=73)
        with mock.patch.object(approval_binding, "_now", return_value=later):
            with self.assertRaises(ServiceError) as caught:
                self._launch()
        self.assertEqual(caught.exception.code, "approval.expired")

    def _recovery_hint(self, payload=None):
        service = SimpleNamespace(graph=self.graph,
            _delivery_approval=lambda mission_id, body: MissionService._delivery_approval(
                self.service, mission_id, body), _verification_receipts_valid=None,
            _recovery_eligibility=lambda *a, **kw: RecoveryEligibility(None, "No recovery needed."))
        if payload is not None:
            service.graph = SimpleNamespace(require=lambda _: SimpleNamespace(payload=payload))
        return MissionService.recovery_hint(service, self.mission.id,
                                            row={"state": "APPROVED", "run_id": None})

    def test_valid_approval_still_has_no_recovery_action(self):
        self._answer(**{approval_binding.BINDING_FIELD: approval_binding.issue(self.digest)})
        self.assertEqual(self._recovery_hint(), {"recommended_action": None, "reason": "No recovery needed."})

    def test_stale_approval_exposes_supported_replacement_without_refreshing_authority(self):
        answer = self._answer(**{approval_binding.BINDING_FIELD: approval_binding.issue(self.digest)})
        self.move_policy()
        before = [node.id for node in self.graph.recent(limit=100)]
        hint = self._recovery_hint()
        self.assertEqual(hint["recovery_code"], "approval.policy_moved")
        self.assertIsNone(hint["recommended_action"])
        self.assertIn("submit the unchanged complete spec", hint["reason"])
        self.assertEqual([node.id for node in self.graph.recent(limit=100)], before)
        self.assertEqual(approval_binding.binding_of(answer)["policy_digest"],
                         answer.payload[approval_binding.BINDING_FIELD]["policy_digest"])
        with self.assertRaises(ServiceError) as caught:
            self._launch()
        self.assertEqual(caught.exception.code, "approval.policy_moved")

    def test_revoked_approval_is_not_replaceable_when_policy_also_moved(self):
        answer = self._answer(**{approval_binding.BINDING_FIELD: approval_binding.issue(self.digest)})
        self.move_policy()
        self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
            "approving_answer_id": answer.id}, {"creator": "agentos"})
        hint = self._recovery_hint()
        self.assertEqual(hint["recovery_code"], "approval.authority_revoked")
        self.assertNotIn("submit the unchanged complete spec", hint["reason"])

    def test_expired_approval_exposes_replacement_but_revocation_does_not_renew(self):
        self._answer(**{approval_binding.BINDING_FIELD: approval_binding.issue(
            self.digest, now=NOW - timedelta(hours=73))})
        self.assertEqual(self._recovery_hint()["recovery_code"], "approval.expired")
        answer = self._answer(**{approval_binding.BINDING_FIELD: approval_binding.issue(self.digest)})
        self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
            "approving_answer_id": answer.id}, {"creator": "agentos"})
        hint = self._recovery_hint()
        self.assertEqual(hint["recovery_code"], "approval.authority_revoked")
        self.assertNotIn("submit the unchanged complete spec", hint["reason"])
        self.assertIsNone(hint["recommended_action"])

    def test_changed_contract_cannot_use_stale_approval_replacement_advice(self):
        self._answer(**{approval_binding.BINDING_FIELD: approval_binding.issue(self.digest)})
        for change in ({"goal": "another task"}, {"repository": {
                **self.payload["repository"], "base_commit": "b" * 40}}):
            with self.subTest(change=change):
                hint = self._recovery_hint({**self.payload, **change})
                self.assertEqual(hint["recovery_code"], "approval.digest_mismatch")
                self.assertNotIn("submit the unchanged complete spec", hint["reason"])


class DeliveryCardTest(IsolatedPolicy):
    """resume() and the recovery-card answer consume a card bound to one attempt."""

    PR = {"head_commit": "b" * 40, "repository": "btmerr/example", "number": 7,
          "url": "https://github.com/btmerr/example/pull/7"}

    def _decision(self, digest=None, **binding_overrides):
        digest = digest or recovery_action_digest("run-1", self.PR, mode="merge")
        return SimpleNamespace(payload={
            "delivery_mode": "merge",
            approval_binding.BINDING_FIELD: {
                **approval_binding.issue(digest), **binding_overrides}})

    def _resume(self, decision):
        delivery = SimpleNamespace(run=SimpleNamespace(id="run-1"),
                                   pr=SimpleNamespace(payload=dict(self.PR)),
                                   retry_gate_id="gate-1")
        with mock.patch.object(delivery_execution, "prepare", return_value=delivery):
            return delivery_execution.resume(
                SimpleNamespace(), decision, "mission-1", approver="brian", automatic=True)

    def test_bound_card_reaches_the_attempt(self):
        # Past the binding, the automatic path meets the explicit-retry gate:
        # that named refusal proves the binding check passed.
        with self.assertRaises(StorageError) as caught:
            self._resume(self._decision())
        self.assertEqual(str(caught.exception), "storage.delivery_explicit_retry_required")

    def test_card_for_another_head_is_refused(self):
        other = recovery_action_digest("run-1", {**self.PR, "head_commit": "c" * 40}, mode="merge")
        with self.assertRaises(ServiceError) as caught:
            self._resume(self._decision(other))
        self.assertEqual(caught.exception.code, "approval.digest_mismatch")

    def test_expired_card_is_refused_and_reoffered(self):
        card = self._decision(expires_at="2000-01-01T00:00:00.000Z")
        with self.assertRaises(ServiceError) as caught:
            self._resume(card)
        self.assertEqual(caught.exception.code, "approval.expired")
        self.assertTrue(stale(card))
        self.assertFalse(stale(self._decision()))
        self.assertTrue(stale(SimpleNamespace(payload={})))

    def test_policy_moved_card_is_refused(self):
        card = self._decision()
        self.move_policy()
        with self.assertRaises(ServiceError) as caught:
            self._resume(card)
        self.assertEqual(caught.exception.code, "approval.policy_moved")


class AmendmentCardTest(IsolatedPolicy):
    """_answer_envelope_amendment acts only on the amendment its card bound."""

    def _answer(self, decision, mission_id="mission-1"):
        run = SimpleNamespace(id="run-1")
        allocation = SimpleNamespace(base_commit=BASE)
        guard = mock.Mock(return_value=({}, run, allocation, None, "h" * 40, {"files": 1}))
        service = SimpleNamespace(graph=self.graph, _guard_amendment_candidate=guard,
                                  _cursor_for=mock.Mock(return_value=None))
        return MissionService._answer_envelope_amendment(
            service, decision=decision, mission_id=mission_id,
            choice="approve_amendment", approver="brian")

    def _decision(self, **overrides):
        payload = {"kind": "envelope_amendment", "mission_id": "mission-1", "run_id": "run-1",
                   "original_digest": "sha256:o", "effective_digest": "sha256:e",
                   "base_commit": BASE, "head_commit": "h" * 40, "stats": {"files": 1}}
        payload[approval_binding.BINDING_FIELD] = approval_binding.issue(
            approval_binding.amendment_action_digest(payload))
        payload.update(overrides)
        return self.graph.put_node("Decision", payload, {"creator": "agentos"})

    def test_bound_card_proceeds_to_the_mission_checks(self):
        with self.assertRaises(ServiceError) as caught:
            self._answer(self._decision(), mission_id="mission-2")
        self.assertEqual(caught.exception.code, "approval.digest_mismatch")
        # Past the binding, the next check is the mission node the card names.
        with self.assertRaises(GraphError) as caught:
            self._answer(self._decision())
        self.assertEqual(caught.exception.code, "graph.node_not_found")

    def test_tampered_effective_digest_is_refused_before_any_answer(self):
        card = self._decision(effective_digest="sha256:other")
        with self.assertRaises(ServiceError) as caught:
            self._answer(card)
        self.assertEqual(caught.exception.code, "approval.digest_mismatch")
        self.assertEqual(self.graph.neighbors(card.id, edge_type="answers", direction="in"), [])

    def test_expired_card_is_refused(self):
        live = self._decision()
        card = self._decision(**{approval_binding.BINDING_FIELD: {
            **approval_binding.binding_of(live), "expires_at": "2000-01-01T00:00:00.000Z"}})
        with self.assertRaises(ServiceError) as caught:
            self._answer(card)
        self.assertEqual(caught.exception.code, "approval.expired")


class NativeGrantFixture(GrantFixture, NativeGraphCase):
    """GrantFixture's builders on the native graph instead of its SQLite one."""

    def setUp(self):
        NativeGraphCase.setUp(self)

    def tearDown(self):
        NativeGraphCase.tearDown(self)


class BrainGrantTest(NativeGrantFixture):
    """A delegation grant is a card whose answer had to land inside its window."""

    def setUp(self):
        super().setUp()
        self._prev = os.environ.get("AGENTOS_STATE_ROOT")
        os.environ["AGENTOS_STATE_ROOT"] = self.tmp.name
        policy_mod.reset_store()

    def tearDown(self):
        if self._prev is None:
            os.environ.pop("AGENTOS_STATE_ROOT", None)
        else:
            os.environ["AGENTOS_STATE_ROOT"] = self._prev
        policy_mod.reset_store()
        super().tearDown()

    def _grant_issued(self, attribute="_stamp", replacement=None):
        goal = self._goal()
        replacement = replacement or getattr(approval_binding, attribute)
        with mock.patch.object(approval_binding, attribute, replacement):
            decision = self._grant(goal, answered=False,
                                   scope_kind=brain_delegation.SCOPE_GOAL_BOUND)
        return decision, self._authorize(decision)

    def _require(self, decision, answer):
        import hashlib
        candidate = brain_delegation.SubmitIdeaGrantBinding(
            **brain_delegation._grant_head(decision, answer, self.IDENTITY),
            text_digest=hashlib.sha256(b"Build the tool").hexdigest(), engine="codex",
        ).as_dict()
        return brain_delegation.require_submit_idea(
            self.graph, delegation=candidate, text="Build the tool", engine="codex",
            repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR)

    def test_card_carries_binding_and_a_live_answer_is_honored(self):
        decision, answer = self._grant_issued()
        binding = approval_binding.binding_of(decision)
        self.assertEqual(binding["action_digest"], approval_binding.action_digest({
            key: value for key, value in decision.payload.items()
            if key not in ("title", "question", "options", "option_labels",
                           approval_binding.BINDING_FIELD)}))
        self.assertEqual(self._require(decision, answer)["decision_id"], decision.id)
        self.assertEqual(brain_delegation.active_submit_idea_grant(
            self.graph, text="Build the tool", engine="codex",
            repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR,
        )["decision_id"], decision.id)

    def test_answer_after_the_window_is_refused(self):
        decision, answer = self._grant_issued(
            "_now", mock.Mock(return_value=NOW - timedelta(hours=100)))
        with self.assertRaises(brain_delegation.DelegationError) as caught:
            self._require(decision, answer)
        self.assertEqual(caught.exception.code, "approval.expired")
        self.assertIsNone(brain_delegation.active_submit_idea_grant(
            self.graph, text="Build the tool", engine="codex",
            repository_identity=self.IDENTITY, brain_epoch=2, actor=self.ACTOR))

    def test_binding_for_another_contract_is_refused(self):
        decision, answer = self._grant_issued(
            "action_digest", mock.Mock(return_value="sha256:other"))
        with self.assertRaises(brain_delegation.DelegationError) as caught:
            self._require(decision, answer)
        self.assertEqual(caught.exception.code, "approval.digest_mismatch")


if __name__ == "__main__":
    unittest.main()
