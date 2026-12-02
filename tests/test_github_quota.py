"""Focused non-live regression contract for GitHub GraphQL quota waits."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from agentos.attention import build_decision_notification_payload
from agentos.doctor import _github_quota
from agentos.runner.deliver import DeliveryError, GitHubDraftRemote
from tests.factories import NativeGraphCase


def completed(argv, code=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, code, stdout, stderr)


class GitHubQuotaTransportTests(unittest.TestCase):
    def test_zero_graphql_classifies_and_snapshot_is_sanitized(self):
        remote = GitHubDraftRemote(Path("/tmp"))
        snapshot = {"resources": {
            "graphql": {"limit": 5000, "remaining": 0, "reset": 1800000600},
            "core": {"limit": 5000, "remaining": 4999, "reset": 1800000900}}}
        with patch("agentos.runner.deliver.time.time", return_value=1800000000), patch(
            "agentos.runner.deliver.subprocess.run",
            side_effect=[completed([], 1, stderr="token-shaped failure"),
                         completed([], stdout=json.dumps(snapshot))],
        ) as run:
            with self.assertRaises(DeliveryError) as raised:
                remote._gh(["pr", "view", "7"])
        self.assertEqual(raised.exception.code, "github.graphql_quota_exhausted")
        self.assertEqual(raised.exception.detail["reset_epoch"], 1800000600)
        self.assertNotIn("token-shaped", json.dumps(raised.exception.detail))
        self.assertEqual(run.call_count, 2)

    def test_nonquota_observations_preserve_original_failure(self):
        cases = [
            "not json",
            json.dumps({"resources": {"graphql": {"limit": 1, "remaining": 1,
                "reset": 10}, "core": {"limit": 1, "remaining": 0, "reset": 10}}}),
            json.dumps({"resources": {"graphql": {"remaining": 0, "reset": "later"},
                "core": {"limit": 1, "remaining": 1, "reset": 10}}}),
        ]
        for response in cases:
            with self.subTest(response=response), patch(
                "agentos.runner.deliver.subprocess.run",
                side_effect=[completed([], 1, stderr="failure"), completed([], stdout=response)]):
                with self.assertRaises(DeliveryError) as raised:
                    GitHubDraftRemote(Path("/tmp"))._gh(["pr", "view", "7"])
                self.assertEqual(raised.exception.code, "gh.command_failed")


class GitHubQuotaSourceContractTests(unittest.TestCase):
    """Source-level contracts; no store."""

    def test_web_and_driver_parity_contract(self):
        # The iOS SystemView quota surface was retired with the 2026-07
        # redesign (corpus/design/retired/ios-redesign-handoff.md); web and driver keep the contract.
        root = Path(__file__).resolve().parents[1]
        web = (root / "agentos/web/app.js").read_text()
        driver = (root / "agentos/server.py").read_text()
        proof = (root / "tools/verify_github_quota_browser.py").read_text()
        native = (root / "apps/ios/AgentOS/Screens/DecisionCardView.swift").read_text()
        for vocabulary in ("GraphQL", "REST", "paused", "watchdog check"):
            self.assertIn(vocabulary, web)
        self.assertNotIn("next retry", web)
        for vocabulary in ("Resume once", "Keep paused", "Effect:"):
            self.assertIn(vocabulary, native)
        self.assertIn("drive_github_deferrals", driver)
        self.assertIn("(1440, 900), (390, 844)", proof)
        self.assertNotIn("notify", proof)

    def test_mechanical_attempts_count_terminal_receipts_not_quota_starts(self):
        source = (Path(__file__).resolve().parents[1] / "agentos/service.py").read_text()
        window = source[source.index("def _mechanical_redelivery"):source.index(
            "def merge_delivered", source.index("def _mechanical_redelivery"))]
        count_clause = window[:window.index("if len(starts)")]
        self.assertIn('payload.get("effect") == "mechanical_redelivery"', count_clause)
        self.assertNotIn('== "mechanical_redelivery_start"', count_clause)


class GitHubQuotaProjectionNativeTests(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service()

    def delivered(self, label, *, goal, state="DRAFT_READY"):
        """A Build whose Run delivered, through the workflow store."""
        mission = self.mission(label, goal=goal)
        run = self.graph.put_node("Run", {"mission": mission.id}, {"creator": "test", "mission": mission.id})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        last = ("WAITING", "deliver_wait") if state == "WAITING" else ("DRAFT_READY", "delivered")
        self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
                     ("REVIEWING", "review_begin"), last, run_id=run.id)
        return mission, run

    def hold(self, label, stage, *, reset=700):
        """A delivered Build whose GitHub stage hit the GraphQL quota."""
        mission, run = self.delivered(label, goal=label)
        quota = {"graphql": {"limit": 5000, "remaining": 0, "reset": reset},
                 "core": {"limit": 5000, "remaining": 4990, "reset": reset + 100},
                 "observed_at": 100, "exhausted": True}
        exc = DeliveryError("github.graphql_quota_exhausted",
                            {"failed_command": "gh.pr", "quota": quota,
                             "reset_epoch": reset, "original_code": "gh.command_failed"})
        self.service.delivery._defer_github(mission.id, run, exc, stage=stage,
                                            delegated_by="owner")
        return mission, run

    def import_hold(self, mission_id, run_id, stage, not_before):
        """One github_deferrals row as the SQLite import would have retained it."""
        position = self.admin.execute("SELECT max(position) FROM agentos.journal WHERE workspace_id=%s",
                                      (self.scope.workspace,)).fetchone()[0]
        self.admin.execute(
            "INSERT INTO agentos.github_deferrals(workspace_id,project_id,run_id,stage,mission_id,"
            "not_before,delegated_by,source_position) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
            (self.scope.workspace, self.project, run_id, stage, mission_id, not_before, "owner", position))

    def counted(self, now):
        report = _github_quota(self.graph, now)
        return report["deferred_delivery_count"], report["next_retry_at"]

    def test_unknown_then_durable_exact_deferral_and_freshness(self):
        from agentos.storage.delivery_polling import cooldown_window
        report = _github_quota(self.graph, 100)
        self.assertEqual((report["status"], report["deferred_delivery_count"], report["next_retry_at"]),
                         ("unknown", 0, None))
        mission, run = self.hold("quota", "operator_merge")
        report = _github_quota(self.graph, 101)
        # The native report counts open holds and names the earliest retry
        # time; nothing is authorized to retry them.
        self.assertEqual((report["status"], report["freshness"], report["deferrals_status"],
                          report["retry_authorized"]), ("exhausted", "fresh", "deferred", False))
        self.assertEqual((report["deferred_delivery_count"], report["next_retry_at"]), (1, 700))
        self.assertEqual(cooldown_window(self.graph, run.id, "operator_merge"), 700)
        self.assertEqual(self.service.delivery.drive_github_deferrals(now=699), [])
        rebuilt = self.make_service()
        stale = _github_quota(rebuilt.graph, 2000)
        self.assertEqual((stale["freshness"], stale["deferred_delivery_count"], stale["next_retry_at"]),
                         ("stale", 1, 700))

    def test_due_hold_requests_decision_and_only_answer_resumes_once(self):
        mission, run = self.hold("due", "operator_merge")
        self.assertEqual(self.counted(101), (1, 700))
        with patch.object(self.service, "merge_delivered", return_value={"merged": True}) as merge:
            self.assertEqual(self.service.delivery.drive_github_deferrals(now=699), [])
            due, = self.service.delivery.drive_github_deferrals(now=700)
            self.assertEqual((due["run_id"], due["stage"], due["outcome"]),
                             (run.id, "operator_merge", "decision_requested"))
            self.assertTrue(due["decision_id"])
            self.assertEqual(self.service.delivery.drive_github_deferrals(now=700), [])
        merge.assert_not_called()
        # Asking is not answering: the hold stays open until the owner chooses.
        self.assertEqual(self.counted(101), (1, 700))
        decision = self.graph.require(due["decision_id"])
        self.assertEqual([node.id for _, node in self.graph.neighbors(decision.id, edge_type="decides")],
                         [mission.id])
        self.assertEqual(decision.payload["quota_episode"], f"{run.id}:operator_merge:700")
        card = next(item for item in self.service.open_decisions()
                    if item["decision_id"] == due["decision_id"])
        self.assertEqual(card["kind"], "github_quota_recovery")
        self.assertEqual(card["options"], ["resume", "defer"])
        self.assertEqual(card["option_labels"], {"resume": "Merge once", "defer": "Keep open"})
        self.assertEqual(card["default"], "none")
        self.assertIn("exact reviewed head", card["option_effects"]["resume"])
        semantic = build_decision_notification_payload(decision)
        self.assertEqual(list(semantic["controls"]), ["Resume", "Defer"])
        self.assertIn("no GitHub action", semantic["consequence"])
        with patch.object(self.service, "merge_delivered", return_value={"merged": True}) as merge:
            self.service.answer_decision(decision_id=due["decision_id"], choice="resume", approver="owner")
        merge.assert_called_once_with(mission.id, delegated_by="owner", wait=True, automatic=False)
        self.assertEqual(self.counted(101), (0, None))

    def test_automatic_and_legacy_holds_never_resume_without_answer(self):
        mission, run = self.hold("automatic", "automatic_merge")
        with patch.object(self.service, "merge_delivered") as merge:
            outcome, = self.service.delivery.drive_github_deferrals(now=700)
        self.assertEqual(outcome["outcome"], "decision_requested")
        merge.assert_not_called()
        decision = self.graph.require(outcome["decision_id"])
        self.assertEqual(decision.payload["options"], ["resume", "defer"])
        with patch.object(self.service, "merge_delivered") as merge:
            self.service.answer_decision(decision_id=decision.id, choice="defer", approver="owner")
        merge.assert_not_called()
        self.assertIn("no action will run automatically", self.service.show(mission.id)["blocked_reason"])
        self.assertEqual(self.counted(701), (0, None))

        # Holds recorded before automatic/operator provenance was split are
        # ambiguous and therefore never inherit operator authority.
        self.import_hold(mission.id, run.id, "merge", 760)
        self.assertEqual(self.counted(701), (1, 760))
        with patch.object(self.service, "merge_delivered") as merge:
            self.assertEqual(self.service.delivery.drive_github_deferrals(now=759), [])
            legacy, = self.service.delivery.drive_github_deferrals(now=760)
        self.assertEqual(legacy["outcome"], "decision_requested")
        merge.assert_not_called()
        legacy_decision = self.graph.require(legacy["decision_id"])
        self.assertEqual(legacy_decision.payload["options"], ["defer"])
        self.assertEqual(legacy_decision.payload["quota_stage"], "merge")

    def test_resume_dispatches_one_stage_specific_action(self):
        cases = (
            ("delivery", "WAITING", "retry_delivery"),
            ("observation", "DRAFT_READY", "observe_draft_ready"),
            ("mechanical_redelivery", "DRAFT_READY", "observe_draft_ready"),
            ("automatic_redelivery", "DRAFT_READY", "observe_draft_ready"),
        )
        for index, (stage, state, method_name) in enumerate(cases):
            with self.subTest(stage=stage):
                mission, run = self.delivered(f"quota-{index}", goal=stage, state=state)
                decision = self.graph.put_node(
                    "Decision",
                    {
                        "kind": "github_quota_recovery",
                        "run_id": run.id,
                        "quota_stage": stage,
                        "quota_episode": f"{run.id}:{stage}:50",
                        "options": ["resume", "defer"],
                    },
                    {"creator": "test"},
                )
                self.graph.put_edge(decision.id, mission.id, "decides")
                with patch.object(
                        self.service, method_name,
                        return_value={"mission_id": mission.id}) as action:
                    self.service.answer_decision(
                        decision_id=decision.id,
                        choice="resume",
                        approver="owner",
                    )
                action.assert_called_once_with(mission.id)


if __name__ == "__main__":
    unittest.main()
