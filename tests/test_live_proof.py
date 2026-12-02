"""Disposable graph/Git and fake HTTP responses; no live trials."""

import copy
import json
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agentos import live_proof as proof
from agentos.attention import Notifier
from agentos.bundles import collect_mission_bundle
from agentos.storage.runtime import open_graph
from agentos.ids import content_digest, ulid
from agentos.mission import compile_mission_obligations, mission_digest
from agentos.outcome import completion_certificate
from tests.factories import NativeGraphCase
from tests.support import copy_repository_fixture, git
from tests.test_mission_contract import current_payload


PROBE = {"kind": "http", "method": "GET", "path": "/api/v1/fixture",
         "expect": {"status": 200, "json_path": {"feature": True}}}


class LiveProofTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.graph.state_root = self.configure_native_state()
        self.repo = self.root / "repo"
        copy_repository_fixture(self.repo)
        self.commit = git(self.repo, "rev-parse", "HEAD")
        self.obligation = {"criterion": "feature works", "required_proof_type": "live",
                           "required": True, "probe": PROBE}
        self.mission = NativeGraphCase.mission(self, ulid(), payload={
            "repository": {"root": str(self.repo)}, "success_criteria": ["feature works"],
            "criterion_obligations": [self.obligation]})
        self.run = self.graph.put_node("Run", {}, {"creator": "test"})
        self.graph.put_edge(self.mission.id, self.run.id, "executed_as")
        with mock.patch("agentos.storage.graph.utc_now", return_value="2026-01-01T11:50:00Z"):
            self.merge_receipt = self.graph.put_node(
                "Receipt", {"effect": "merge", "run": self.run.id, "sha": self.commit},
                {"creator": "agentos"})
        self.merge_mission(self.mission.id, self.run.id)
        self.feature = True

    def merge_mission(self, mission_id, run_id=None):
        current = self.workflow.get(self.scope, self.project, mission_id)
        if current["state"] == "SPEC_READY":
            self.advance(mission_id, ("APPROVED", "approve"))
        self.advance(mission_id, ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
                     ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"),
                     ("MERGED", "merge_finalized"), run_id=run_id)

    def fetch(self, path):
        document = ({"status": "ready", "build": {"exact": True, "commit": self.commit}}
                    if path.endswith("readiness") else {"feature": self.feature})
        return 200, {proof.COMMIT_HEADER: self.commit}, json.dumps(document)

    def certificate(self):
        return completion_certificate(self.graph, collect_mission_bundle(self.graph, self.mission.id),
                                      mission_snapshot=("MERGED", self.run.id))

    def test_live_proof_is_post_merge_not_a_pre_merge_deadlock(self):
        before = self.certificate()
        self.assertTrue(before["candidate_ready"])
        self.assertFalse(before["complete"])
        result = proof.check_registered(self.graph, fetcher=self.fetch, repository_root=self.repo)
        self.assertEqual(result["results"][0]["signal"], "passed")
        self.assertTrue(self.certificate()["complete"])
        again = proof.check_registered(self.graph, fetcher=self.fetch, repository_root=self.repo)
        self.assertEqual(result, again)
        self.feature = False
        proof.check_registered(self.graph, fetcher=self.fetch, repository_root=self.repo)
        self.assertFalse(self.certificate()["complete"])
        self.assertEqual(self.certificate()["criteria"][0]["classification"], "violated")

    def test_changed_deployment_invalidates_recorded_pass(self):
        proof.check_registered(self.graph, fetcher=self.fetch)
        self.assertIsNone(self.report()["live_outcomes"]["oldest_unobserved_age_seconds"])
        proof._changed_event(self.graph, "live.deployment", {"deployed_commit": "b" * 40})
        self.assertEqual(self.certificate()["criteria"][0]["classification"], "invalidated")
        outcomes = self.report()["live_outcomes"]
        self.assertEqual(outcomes["merged_unobserved_live"], 1)
        self.assertEqual(outcomes["oldest_unobserved_age_seconds"], 600)

    def test_missing_merge_ancestry_does_not_probe_feature(self):
        self.commit = "b" * 40
        fetcher = mock.Mock(side_effect=self.fetch)
        result = proof.check_registered(self.graph, fetcher=fetcher)
        self.assertEqual(result["results"][0]["reason"], "merge_not_proven_deployed")
        fetcher.assert_called_once_with("/api/v1/readiness")

    def test_unproven_merge_receipt_does_not_register_a_probe(self):
        fetcher = mock.Mock()
        with mock.patch("agentos.goal_acceptance._binding", side_effect=ValueError("missing receipt")):
            self.assertEqual(proof.check_registered(self.graph, fetcher=fetcher)["checked"], 0)
        fetcher.assert_not_called()

    def test_unbound_response_and_transport_failure_are_not_success(self):
        for response in [(200, {}, '{"feature":true}'),
                         (200, {proof.COMMIT_HEADER: "b" * 40}, '{"feature":true}')]:
            self.assertEqual(proof.observe(PROBE, self.commit, fetcher=lambda _: response)["signal"],
                             "unavailable")
        result = proof.observe(PROBE, self.commit, fetcher=mock.Mock(side_effect=OSError("secret")))
        self.assertEqual(result, {"signal": "unavailable", "reason": "OSError"})

    def test_rejects_commands_foreign_paths_and_readiness_only_proof(self):
        invalid = [{**PROBE, "method": "POST"}, {**PROBE, "argv": ["sh"]},
                   {**PROBE, "expect": {"status": 200}}]
        invalid += [{**PROBE, "path": path} for path in ["https://example.com/api/x",
                    "//example.com/api/x", "/api/../x", "/api/%2e%2e/x", "/api/v1/readiness",
                    "/api/x\r\nX-Test: injected"]]
        for probe in invalid:
            with self.subTest(probe=probe):
                self.assertTrue(proof.validate_live_probe(probe))
                fetcher = mock.Mock()
                self.assertEqual(proof.observe(probe, self.commit, fetcher=fetcher)["signal"], "unavailable")
                fetcher.assert_not_called()
        self.assertIsNone(proof._NoRedirect().redirect_request(None, None, None, None, None, None))

    def test_missing_graph_does_not_create_state(self):
        missing = self.root / "missing"
        self.assertEqual(proof.check_state(missing, self.repo)["reason"], "graph_missing")
        self.assertFalse(missing.exists())

    def test_preflight_validates_only_opted_in_probes(self):
        self.assertEqual(proof.preflight({}), [])
        self.assertEqual(proof.preflight({"criterion_obligations": [self.obligation]}), [])
        self.assertEqual(proof.preflight({"criterion_obligations": [
            {**self.obligation, "probe": {**PROBE, "method": "POST"}}]})[0]["severity"], "blocking")

    def report(self):
        from agentos.projections import canonical_mission_rows
        from agentos.scoreboard import compute
        changes = self.graph.project_mutation_token()
        with ExitStack() as stack:
            clock = stack.enter_context(mock.patch(
                "agentos.scoreboard.utc_now", return_value="2026-01-01T12:00:00Z"))
            effects = [stack.enter_context(mock.patch(target)) for target in (
                "agentos.storage.project_graph.ProjectGraph.put_node",
                "agentos.storage.project_graph.ProjectGraph.put_edge",
                "agentos.storage.project_graph.ProjectGraph.transaction",
                "agentos.live_proof.check_registered", "agentos.live_proof.observe",
                "agentos.attention.Notifier.notify", "agentos.attention.Notifier.notify_state",
                "urllib.request.OpenerDirector.open")]
            result = compute(self.graph, canonical_mission_rows(self.graph))
        clock.assert_called_once_with()
        for effect in effects:
            effect.assert_not_called()
        self.assertEqual(self.graph.project_mutation_token(), changes)
        return result

    def test_scoreboard_names_unobserved_and_failed_live_work(self):
        before = self.report()
        self.assertEqual(before["totals"]["merged"], 0)
        self.assertEqual(before["live_outcomes"]["merged_unobserved_live"], 1)
        self.assertEqual(before["live_outcomes"]["oldest_unobserved_age_seconds"], 600)
        for feature, merged in ((True, 1), (False, 0)):
            self.feature = feature
            proof.check_registered(self.graph, fetcher=self.fetch)
            observed = self.report()
            self.assertEqual(observed["totals"]["merged"], merged)
            self.assertEqual(observed["live_outcomes"]["verified_rate"], float(merged))
            self.assertEqual(observed["live_outcomes"]["merged_live_failed"], 1 - merged)
            self.assertIsNone(observed["live_outcomes"]["oldest_unobserved_age_seconds"])
            self.assertEqual(observed["live_outcomes"]["basis"],
                             "latest recorded commit-bound observations, not continuous uptime")
        self.assertIsNone(proof.summarize([])["verified_rate"])


class LiveProofWithoutPostgresTest(unittest.TestCase):
    """The watchdog reads only the configured PostgreSQL graph."""

    def test_sqlite_graph_file_is_not_opened_without_postgres_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            retired = root / "graph.sqlite3"
            retired.write_bytes(b"retired sqlite graph")
            before = (sorted(path.name for path in root.iterdir()),
                      retired.read_bytes(), retired.stat().st_mtime_ns)
            environment = {key: value for key, value in os.environ.items()
                           if key != "AGENTOS_POSTGRES_CONFIG"}
            refused = AssertionError("SQLite graph opened")
            with mock.patch.dict(os.environ, environment, clear=True), \
                    mock.patch("agentos.graph.Graph.__init__", side_effect=refused), \
                    mock.patch("sqlite3.connect", side_effect=refused), \
                    mock.patch("agentos.storage.maintenance.check_live_probes",
                               side_effect=refused):
                result = proof.check_state(root, root)
            self.assertEqual(result, {"checked": 0, "reason": "graph_missing"})
            self.assertEqual((sorted(path.name for path in root.iterdir()),
                              retired.read_bytes(), retired.stat().st_mtime_ns), before)


class _FakeNotificationChannel:
    """Disposable transport: records deliveries, makes no network call."""

    channel_id = "fake"

    def __init__(self):
        self.deliveries = []

    def deliver_notification(self, notification):
        self.deliveries.append(notification)
        return {"ok": True}


class LiveRetirementTest(LiveProofTest):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()
        self.notifier = Notifier(self.graph, channels=[_FakeNotificationChannel()])
        self.service.notifier = self.notifier
        self.entry = {"mission_id": self.mission.id, "criterion": "feature works",
                      "probe_digest": content_digest(PROBE), "reason": "Endpoint superseded"}

    def retirer(self, *, entries=None, approve=True, merged=True, repository=None):
        payload = current_payload()
        payload.update(goal="Retire obsolete probe",
                       verification_commands=[["/usr/bin/grep", "-q", "hi", "README.md"]],
                       retires_live_probes=copy.deepcopy(entries if entries is not None else [self.entry]))
        payload["repository"] = {"root": str(repository or self.repo),
                                 "base_branch": "main", "base_commit": self.commit}
        payload.pop("obligation_contract")
        payload.pop("authority_envelope")
        compile_mission_obligations(payload)
        mission_id = ulid()
        decision = self.graph.put_node("Decision", {
            "options": ["approve", "revise", "discard"],
            "mission_digest": mission_digest(payload), "base_commit": self.commit,
        }, {"creator": "agentos"})
        self.workflow.create(self.scope, self.project, mission_id=mission_id,
                             goal=payload["goal"], key=mission_id,
                             mission_payload=payload, decision_id=decision.id)
        mission = self.graph.require(mission_id)
        if approve:
            with mock.patch.object(self.service, "_fast_path_for", return_value=False):
                self.service.approve(mission_id=mission.id, digest=mission_digest(payload),
                                     base_commit=self.commit)
        if merged:
            run = self.graph.put_node("Run", {}, {"creator": "test"})
            self.graph.put_edge(mission.id, run.id, "executed_as")
            self.graph.put_node("Receipt", {"effect": "merge", "run": run.id, "sha": self.commit},
                                {"creator": "agentos"})
            self.merge_mission(mission.id, run.id)
        return mission, decision

    def check_retirement(self, graph=None, *, tick=0, repository=None):
        fetcher = mock.Mock(side_effect=self.fetch)
        result = proof.check_registered(graph or self.graph, fetcher=fetcher,
                                        repository_root=repository or self.repo,
                                        tick=tick, notifier=self.notifier)
        return result, fetcher

    def applications(self):
        return self.graph.events_with_kind_prefix(kind_prefix="live.retirement")

    def test_owner_approval_retires_exact_probe_and_survives_restart(self):
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        self.feature = False
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        before = self.certificate()
        history = self.graph.neighbors(self.mission.id, edge_type="produced")
        receipts = self.graph.nodes_of_type("Receipt")
        retiring, decision = self.retirer()
        parsed = proof.parse_mission_payload(dict(retiring.payload))
        self.assertEqual(parsed.tag, "parsed", getattr(parsed, "problems", ()))
        result, fetcher = self.check_retirement()
        self.assertEqual(result["checked"], 0)
        fetcher.assert_called_once_with("/api/v1/readiness")
        events = self.applications()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.payload["retiring_mission_id"], retiring.id)
        self.assertEqual(event.payload["retiring_mission_digest"], mission_digest(dict(retiring.payload)))
        self.assertEqual(event.payload["approval_decision_id"], decision.id)
        self.assertEqual(event.payload["approved_base_commit"], self.commit)
        self.assertEqual(event.payload["application_serving_commit"], self.commit)
        self.assertEqual(event.payload["repository_identity"], proof.resolve_repository_identity(self.repo))
        after = self.certificate()
        criterion = after["criteria"][0]
        self.assertEqual(criterion.pop("retirement"), {"event_id": event.id, "reason": self.entry["reason"]})
        self.assertEqual(criterion, before["criteria"][0])
        self.assertFalse(after["complete"])
        for edge, node in history:
            self.assertIn((edge, node), self.graph.neighbors(self.mission.id, edge_type="produced"))
        for receipt in receipts:
            self.assertEqual(self.graph.require(receipt.id), receipt)
        self.check_retirement()
        reopened = open_graph(self.root)
        try:
            _, repeated = self.check_retirement(reopened)
            repeated.assert_called_once_with("/api/v1/readiness")
        finally:
            reopened.close()
        self.assertEqual([node.id for node in self.applications()], [event.id])

    def test_retirement_cannot_complete_unobserved_mission_or_improve_score(self):
        proof._changed_event(self.graph, "live.deployment", {"deployed_commit": self.commit})
        self.retirer()
        before = self.certificate()
        outcomes = self.report()["live_outcomes"]
        self.check_retirement()
        after = self.certificate()
        self.assertIn("retirement", after["criteria"][0])
        after["criteria"][0].pop("retirement")
        self.assertEqual(before, after)
        self.assertFalse(after["complete"])
        self.assertEqual(self.report()["live_outcomes"], outcomes)

    def test_missing_approval_and_fabricated_event_leave_probe_active(self):
        mission, decision = self.retirer(approve=False)
        fabricated = self.graph.put_node("Event", {
            "kind": "live.retirement", **self.entry, "retiring_mission_id": mission.id,
            "retiring_mission_digest": mission_digest(dict(mission.payload)),
            "approval_decision_id": decision.id, "approval_answer_id": "invented",
            "approved_base_commit": self.commit, "application_serving_commit": self.commit,
            "repository_identity": proof.resolve_repository_identity(self.repo),
        }, {"creator": proof.ACTOR})
        for source in (mission.id, self.mission.id):
            self.graph.put_edge(source, fabricated.id, "produced")
        result, fetcher = self.check_retirement()
        self.assertEqual(result["checked"], 1)
        self.assertIn(mock.call(PROBE["path"]), fetcher.call_args_list)
        self.assertNotIn("retirement", self.certificate()["criteria"][0])

    def test_latest_answer_must_be_guarded_owner_approval(self):
        mission, decision = self.retirer()
        original = self.graph.require(proof._retirement_approval(self.graph, mission)["approval_answer_id"])
        cases = [({"choice": choice}, {}) for choice in ("discard", "withdrawn", "reject")]
        cases += [({"approver": "operator-brain"}, {"creator": "operator-brain"}),
                  ({"workflow_mode": "fast"}, {}), ({"goal_delegation": {}}, {}),
                  ({}, {"creator": "model"}), ({}, {"harness_version": None}),
                  ({"digest": "sha256:" + "0" * 64}, {}), ({"base_commit": "b" * 40}, {})]
        for changes, provenance in cases:
            with self.subTest(changes=changes, provenance=provenance):
                answer = self.graph.put_node("Answer", {**original.payload, **changes},
                                             {**original.provenance, **provenance})
                self.graph.put_edge(answer.id, decision.id, "answers")
                self.assertEqual(self.check_retirement()[0]["checked"], 1)
                self.assertEqual(self.applications(), [])

    def test_whole_declaration_rejects_unknown_malformed_and_mismatched_targets(self):
        invalid = [{**self.entry, "mission_id": "missing"}, {**self.entry, "criterion": "missing"},
                   {**self.entry, "probe_digest": "sha256:" + "0" * 64},
                   {**self.entry, "reason": " "}, {**self.entry, "repository": str(self.repo)}]
        for entry in invalid:
            with self.subTest(entry=entry):
                self.retirer(entries=[self.entry, entry])
                self.assertEqual(self.check_retirement()[0]["checked"], 1)
                self.assertEqual(self.applications(), [])
        self.retirer(entries=[self.entry, self.entry])
        self.assertEqual(self.check_retirement()[0]["checked"], 1)
        self.assertEqual(self.applications(), [])

    def test_not_merged_or_not_deployed_cannot_retire(self):
        self.retirer(merged=False)
        self.assertEqual(self.check_retirement()[0]["checked"], 1)
        self.assertEqual(self.applications(), [])
        self.retirer()
        self.commit = "b" * 40
        self.assertEqual(self.check_retirement()[0]["checked"], 1)
        self.assertEqual(self.applications(), [])

    def test_repository_authority_cannot_cross_checkouts(self):
        foreign = self.root / "foreign"
        copy_repository_fixture(foreign)
        self.retirer(repository=foreign)
        self.assertEqual(self.check_retirement()[0]["checked"], 1)
        self.assertEqual(self.applications(), [])
        self.retirer()
        self.assertEqual(self.check_retirement(repository=foreign)[0]["checked"], 0)
        self.assertEqual(self.applications(), [])
        self.assertNotIn("retirement", self.certificate()["criteria"][0])

    def target_mission(self, obligations):
        payload = {"repository": {"root": str(self.repo)},
                   "success_criteria": [item["criterion"] for item in obligations],
                   "criterion_obligations": obligations}
        mission = NativeGraphCase.mission(self, ulid(), payload=payload)
        # These probes share the already merged fixture candidate.
        self.graph.put_edge(mission.id, self.run.id, "executed_as")
        self.merge_mission(mission.id, self.run.id)
        return mission

    def test_retired_probes_do_not_consume_pagination_or_other_feature_requests(self):
        obligations = [{**self.obligation, "criterion": f"feature {index}",
                        "probe": {**PROBE, "path": f"/api/v1/feature{index}"}}
                       for index in range(9)]
        target = self.target_mission(obligations)
        entries = [{"mission_id": target.id, "criterion": item["criterion"],
                    "probe_digest": content_digest(item["probe"]), "reason": "Superseded"}
                   for item in obligations[:8]]
        self.retirer(entries=[self.entry, *entries])
        for tick in (0, 1, 2, 17):
            result, fetcher = self.check_retirement(tick=tick)
            self.assertEqual(result["checked"], 1)
            self.assertEqual(result["results"][0]["criterion"], "feature 8")
            self.assertEqual(fetcher.call_args_list, [mock.call("/api/v1/readiness"),
                                                     mock.call("/api/v1/feature8")])
        self.assertEqual(len(self.applications()), 9)

    def test_ambiguous_and_malformed_live_criteria_reject_the_entire_declaration(self):
        bad_obligations = [[self.obligation, self.obligation],
                           [{**self.obligation, "probe": {**PROBE, "method": "POST"}}],
                           [{**self.obligation, "required_proof_type": "code"}],
                           [{**self.obligation, "required": "yes"}]]
        for obligations in bad_obligations:
            target = self.target_mission(obligations)
            entry = {**self.entry, "mission_id": target.id,
                     "probe_digest": content_digest(obligations[0]["probe"])}
            self.retirer(entries=[self.entry, entry])
            self.check_retirement()
            self.assertEqual(self.applications(), [])

    def test_decision_and_answer_bindings_cannot_authorize_another_mission(self):
        mission, decision = self.retirer()
        other, _ = self.retirer(approve=False)
        self.graph.put_edge(decision.id, other.id, "decides")
        self.assertEqual(self.check_retirement()[0]["checked"], 1)
        self.assertEqual(self.applications(), [])
        # Even a correctly linked Answer cannot override its Decision's digest/base.
        for field, value in (("mission_digest", "sha256:" + "0" * 64),
                             ("base_commit", "b" * 40)):
            retiring, gate = self.retirer()
            answer = self.graph.require(proof._retirement_approval(
                self.graph, retiring)["approval_answer_id"])
            bad_gate = self.graph.put_node("Decision", {**gate.payload, field: value}, gate.provenance)
            self.graph.put_edge(bad_gate.id, retiring.id, "decides")
            replacement = self.graph.put_node("Answer", answer.payload, answer.provenance)
            self.graph.put_edge(replacement.id, bad_gate.id, "answers")
            self.assertEqual(self.check_retirement()[0]["checked"], 1)
            self.assertEqual(self.applications(), [])

    def test_answer_with_multiple_decision_links_is_not_retirement_authority(self):
        mission, _ = self.retirer()
        _, other = self.retirer(approve=False)
        answer_id = proof._retirement_approval(self.graph, mission)["approval_answer_id"]
        self.graph.put_edge(answer_id, other.id, "answers")
        self.assertEqual(self.check_retirement()[0]["checked"], 1)
        self.assertEqual(self.applications(), [])

    def test_missing_and_ambiguous_merge_evidence_leave_probes_active(self):
        mission, _ = self.retirer()
        run = self.graph.neighbors(mission.id, edge_type="executed_as")[0][1]
        self.graph.put_node("Receipt", {"effect": "merge", "run": run.id, "sha": "b" * 40},
                            {"creator": "agentos"})
        self.assertEqual(self.check_retirement()[0]["checked"], 1)
        self.assertEqual(self.applications(), [])
        missing, _ = self.retirer(merged=False)
        self.merge_mission(missing.id)
        self.assertEqual(self.check_retirement()[0]["checked"], 1)
        self.assertEqual(self.applications(), [])

    def test_application_evidence_revalidates_consent_and_every_binding(self):
        mission, decision = self.retirer()
        self.check_retirement()
        event = self.applications()[0]
        self.assertTrue(proof._valid_retirement(self.graph, event, self.repo))
        for field in ("mission_id", "criterion", "probe_digest", "reason", "repository_identity",
                      "retiring_mission_id", "retiring_mission_digest", "approval_decision_id",
                      "approval_answer_id", "approved_base_commit", "application_serving_commit", "kind"):
            forged = self.graph.put_node("Event", {**event.payload, field: "wrong"}, event.provenance)
            for source in (mission.id, self.mission.id):
                self.graph.put_edge(source, forged.id, "produced")
            self.assertFalse(proof._valid_retirement(self.graph, forged, self.repo), field)
        withdrawn = self.graph.put_node("Answer", {"choice": "withdrawn"}, {"creator": "brian"})
        self.graph.put_edge(withdrawn.id, decision.id, "answers")
        self.assertFalse(proof._valid_retirement(self.graph, event, self.repo))
        self.assertEqual(self.check_retirement()[0]["checked"], 1)
        self.assertNotIn("retirement", self.certificate()["criteria"][0])


class LiveProofRegressionNotificationTest(LiveProofTest):
    """Covers the production observation-to-attention seam in check_registered."""

    def setUp(self):
        super().setUp()
        self.channel = _FakeNotificationChannel()
        self.clock = 1000.0
        self.notifier = Notifier(self.graph, channels=[self.channel], now=lambda: self.clock)

    def _regression_receipts(self):
        return [node for node in self.graph.nodes_of_type("Receipt", limit=1000, newest_first=False)
                if node.payload.get("effect") == "state_notification"
                and node.payload.get("event_class") == "live_regression"]

    def _redeploy(self):
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-m", "redeploy")
        self.commit = git(self.repo, "rev-parse", "HEAD")

    def _flush(self):
        self.notifier.flush_due_digests(now=self.clock + 700)

    def test_pass_to_fail_sends_one_actionable_notification(self):
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        self.assertEqual(self._regression_receipts(), [])
        self.feature = False
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        receipts = self._regression_receipts()
        self.assertEqual(len(receipts), 1)
        payload = receipts[0].payload
        self.assertEqual(payload["mission"], self.mission.id)
        self.assertIn(self.commit, payload["body"])
        self.assertIn("feature works", payload["body"])
        semantic = payload["notification_payload"]
        self.assertEqual(semantic["mission"], self.mission.id)
        self.assertIn("feature works", semantic["reason"])
        self._flush()
        self.assertEqual(len(self.channel.deliveries), 1)

    def test_repeated_failures_stay_quiet_across_diagnostics_commit_and_restart(self):
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        self.feature = False
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        self.assertEqual(len(self._regression_receipts()), 1)
        # Same failure observed again: no new receipt.
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        self.assertEqual(len(self._regression_receipts()), 1)
        # A redeploy changes the observed commit; the failure continues.
        self._redeploy()
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        self.assertEqual(len(self._regression_receipts()), 1)
        # A fresh observer reopening the same durable graph stays quiet too.
        reopened = open_graph(self.root)
        try:
            fresh_notifier = Notifier(reopened, channels=[self.channel], now=lambda: self.clock)
            proof.check_registered(reopened, fetcher=self.fetch, notifier=fresh_notifier)
        finally:
            reopened.close()
        self.assertEqual(len(self._regression_receipts()), 1)
        self._flush()
        self.assertEqual(len(self.channel.deliveries), 1)

    def test_unavailable_neither_notifies_nor_resets_the_episode(self):
        down = mock.Mock(side_effect=OSError("transport down"))
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        proof.check_registered(self.graph, fetcher=down, notifier=self.notifier)
        self.assertEqual(self._regression_receipts(), [])
        self.feature = False
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        self.assertEqual(len(self._regression_receipts()), 1)
        proof.check_registered(self.graph, fetcher=down, notifier=self.notifier)
        self.assertEqual(len(self._regression_receipts()), 1)
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        self.assertEqual(len(self._regression_receipts()), 1)

    def test_initial_failure_without_a_recorded_pass_sends_nothing(self):
        self.feature = False
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        self.assertEqual(self._regression_receipts(), [])

    def test_auth_unavailability_neither_notifies_nor_resets_the_episode(self):
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)

        def unavailable(path):
            if path.endswith("readiness"):
                return self.fetch(path)
            return status, {proof.COMMIT_HEADER: self.commit}, json.dumps({"error": "access denied"})

        for status in (401, 403):
            with self.subTest(status=status):
                proof.check_registered(self.graph, fetcher=unavailable, notifier=self.notifier)
                self.assertEqual(self._regression_receipts(), [])
        self.feature = False
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        self._flush()
        self.assertEqual(len(self._regression_receipts()), 1)
        self.assertEqual(len(self.channel.deliveries), 1)
        for status in (401, 403):
            with self.subTest(continued_episode_status=status):
                proof.check_registered(self.graph, fetcher=unavailable, notifier=self.notifier)
                proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
                self._flush()
                self.assertEqual(len(self._regression_receipts()), 1)
                self.assertEqual(len(self.channel.deliveries), 1)

    def test_recovery_then_new_failure_opens_a_distinct_episode(self):
        self.feature = False
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        self.assertEqual(self._regression_receipts(), [])
        self.feature = True
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        self.feature = False
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        first = self._regression_receipts()
        self.assertEqual(len(first), 1)
        self._flush()
        self.feature = True
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        self.feature = False
        self.clock += 1000
        proof.check_registered(self.graph, fetcher=self.fetch, notifier=self.notifier)
        second = self._regression_receipts()
        self.assertEqual(len(second), 2)
        self.assertNotEqual(first[0].payload["transition"], second[1].payload["transition"])
        self._flush()
        self.assertEqual(len(self.channel.deliveries), 2)

    def test_separate_criteria_on_one_mission_have_independent_episodes(self):
        probe_a = {**PROBE, "path": "/api/v1/mission2a"}
        probe_b = {**PROBE, "path": "/api/v1/mission2b"}
        obligation_a = {"criterion": "feature a", "required_proof_type": "live",
                        "required": True, "probe": probe_a}
        obligation_b = {"criterion": "feature b", "required_proof_type": "live",
                        "required": True, "probe": probe_b}
        mission2 = NativeGraphCase.mission(self, ulid(), payload={
            "repository": {"root": str(self.repo)}, "success_criteria": ["feature a", "feature b"],
            "criterion_obligations": [obligation_a, obligation_b]})
        run = self.graph.put_node("Run", {}, {"creator": "test"})
        self.graph.put_edge(mission2.id, run.id, "executed_as")
        self.graph.put_node(
            "Receipt", {"effect": "merge", "run": run.id, "sha": self.commit}, {"creator": "agentos"})
        self.merge_mission(mission2.id, run.id)
        self.feature_a = True
        self.feature_b = True

        def fetch(path):
            if path.endswith("readiness"):
                document = {"status": "ready", "build": {"exact": True, "commit": self.commit}}
            elif path.endswith("mission2b"):
                document = {"feature": self.feature_b}
            elif path.endswith("mission2a"):
                document = {"feature": self.feature_a}
            else:
                document = {"feature": self.feature}
            return 200, {proof.COMMIT_HEADER: self.commit}, json.dumps(document)

        proof.check_registered(self.graph, fetcher=fetch, notifier=self.notifier)
        self.feature_a = False
        proof.check_registered(self.graph, fetcher=fetch, notifier=self.notifier)
        receipts = self._regression_receipts()
        self.assertEqual(len(receipts), 1)
        self.assertIn("feature a", receipts[0].payload["body"])
        self.feature_b = False
        proof.check_registered(self.graph, fetcher=fetch, notifier=self.notifier)
        receipts = self._regression_receipts()
        self.assertEqual(len(receipts), 2)
        transitions = {r.payload["transition"] for r in receipts}
        self.assertEqual(len(transitions), 2)
        missions = {r.payload["mission"] for r in receipts}
        self.assertEqual(missions, {mission2.id})
