"""Product-contract tests for the shared Brain dashboard projection."""

import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

from agentos.brain_product import brain_dashboard, brain_status, transport_quota
from agentos.brain_transport_health import record_transport_turn_outcome
from tests.native_case import NativeCase, refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class BrainCommandModeTest(unittest.TestCase):
    def test_commands_are_immediate_and_normal_messages_keep_their_mode(self):
        script = Path(__file__).resolve().parents[1] / "agentos/web/brain.js"
        harness = """
const assert = require('node:assert/strict');
global.window = {};
require(process.argv[1]);
const mode = window.BrainDashboardUI.messageMode;
for (const command of ['/repo btmerr/another-repository', '/repository btmerr/another-repository', '/delegate-approvals', '/autopilot',
  '/goal Do the work', '/intent Do the work', '/pause', '/resume', '/complete',
  '/supersede New goal', '/follow-up Check it', '/followup Check it', '/steer Try this']) {
  assert.equal(mode('operator', command, 'follow_up'), 'message');
  assert.equal(mode('operator', command, 'steer'), 'message');
}
assert.equal(mode('operator', 'Please check /repo usage', 'follow_up'), 'follow_up');
assert.equal(mode('operator', '/repository-path is a path', 'steer'), 'steer');
assert.equal(mode('operator', 'Change the approach', 'steer'), 'steer');
assert.equal(mode('assistant', '/repo btmerr/another-repository', 'follow_up'), 'message');
const receipt = window.BrainDashboardUI.sendReceipt;
assert.equal(receipt('operator', 'message', false), 'Operator received your message.');
assert.equal(receipt('operator', 'message', true), 'Operator received your message.');
assert.equal(receipt('assistant', 'message', false), 'Assistant is thinking…');
assert.equal(receipt('operator', 'follow_up', true), 'Follow-up queued until the current Build finishes.');
assert.equal(receipt('operator', 'steer', false), 'Approach change sent to Operator.');
"""
        subprocess.run(["node", "-e", harness, str(script)], check=True, capture_output=True)

    def test_operator_activity_shows_older_pages_once_loaded(self):
        script = Path(__file__).resolve().parents[1] / "agentos/web/brain.js"
        harness = """
const assert = require('node:assert/strict');
global.window = {};
require(process.argv[1]);
const entries = Array.from({length: 20}, (_, i) => ({id: `e${i}`, summary: `step ${i}`}));
const count = (page) => {
  let turns = 0;
  window.BrainDashboardUI.renderRole({role: 'operator', status: {roles: {operator: {enabled: true}}},
    thread: {roles: {operator: page}}, monitors: {monitors: []}, esc: String, attr: String,
    renderTurn: () => { turns += 1; return ''; }});
  return turns;
};
assert.equal(count({entries}), 12);
assert.equal(count({entries, older_loaded: true}), 20);
"""
        subprocess.run(["node", "-e", harness, str(script)], check=True, capture_output=True)


GOAL = {
    "id": "goal-1", "statement": "Ship a trustworthy Brain.",
    "status": "active", "updated_at": "2026-08-09T12:00:00Z",
}
BUILD = {
    "id": "build-1", "title": "Repair Brain status", "state": "RUNNING",
    "updated_at": "2026-08-09T12:01:00Z",
}


class BrainProductTest(unittest.TestCase):
    def test_merge_and_deployment_are_distinct_from_completion(self):
        draft = brain_dashboard(enabled=True, goal=GOAL, last={'status': 'working'},
            active_builds=[{**BUILD, 'state': 'DRAFT_READY'}])
        self.assertEqual(draft['now']['label'], 'Awaiting merge')
        merged = brain_dashboard(enabled=True, goal=GOAL, last={'status': 'idle',
            'status_brief': {'next_action': {'code': 'verify_deployment'}}})
        self.assertEqual(merged['now']['label'], 'Checking deployment')
        self.assertFalse(merged['now']['requires_action'])

    def test_retrospective_ratification_does_not_hide_running_work(self):
        card = {"decision_id": "ratify", "kind": "operator_brain.trust_ratification",
                "title": "Review planning outcome"}
        dashboard = brain_dashboard(enabled=True, goal=GOAL,
            active_builds=[BUILD], open_decisions=[card])
        self.assertEqual(dashboard['now']['state'], 'watching')
        self.assertFalse(dashboard['now']['requires_action'])
        for kind in ('mission_approval', 'unknown', None):
            with self.subTest(kind=kind):
                required = {"decision_id": "approval", "kind": kind}
                view = brain_dashboard(enabled=True, goal=GOAL,
                    active_builds=[BUILD], open_decisions=[card, required])
                self.assertEqual(view['now']['primary_action']['target_id'], 'approval')

    def test_working_names_the_current_build(self):
        dashboard = brain_dashboard(
            enabled=True, goal=GOAL, last={"status": "working"},
            active_builds=[BUILD],
        )

        self.assertEqual(dashboard["contract_version"], 2)
        self.assertEqual(dashboard["now"]["state"], "working")
        self.assertEqual(dashboard["now"]["headline"],
                         "Checking the latest Build")
        self.assertEqual(dashboard["now"]["target"]["id"], "build-1")
        self.assertFalse(dashboard["now"]["requires_action"])

    def test_unanswered_authorization_takes_priority(self):
        dashboard = brain_dashboard(
            enabled=True, goal=GOAL, last={"status": "working"},
            active_builds=[BUILD], entries=[{
                "id": "decision-1", "role": "brain",
                "kind": "authorization", "answered": False,
                "reason": "The Build is ready to approve.",
                "action_label": "Review Build",
            }],
        )

        now = dashboard["now"]
        self.assertEqual(now["state"], "needs_you")
        self.assertEqual(now["primary_action"], {
            "kind": "review_decision", "label": "Review approval",
            "target_id": "decision-1",
        })
        self.assertEqual(now["target"]["kind"], "decision")

    def test_repository_decision_takes_priority_over_idle_or_paused_goal(self):
        dashboard = brain_dashboard(
            enabled=True, goal={**GOAL, "status": "paused"},
            last={"status": "idle"}, open_decisions=[{
                "decision_id": "decision-2", "idea_id": "idea-1",
                "kind": "queue_groom_retirement",
                "title": "Retire delivered idea?",
                "question": "Origin/main shows it landed. Retire it?",
            }],
        )

        self.assertEqual(dashboard["now"]["state"], "needs_you")
        self.assertEqual(
            dashboard["now"]["primary_action"]["target_id"], "decision-2")
        self.assertEqual(
            dashboard["now"]["primary_action"]["label"], "Review decision")

    def test_current_goal_progress_outranks_an_earlier_pilot_approval(self):
        dashboard = brain_dashboard(
            enabled=True, goal=GOAL, last={"status": "idle"},
            active_builds=[BUILD],
            open_decisions=[{
                "decision_id": "pilot-approval", "mission_id": "pilot-build",
                "title": "Approve the pilot spec?", "current_goal": False,
            }],
            entries=[{
                "id": "pilot-card", "role": "brain", "kind": "authorization",
                "answered": False, "standing_intent_id": "goal-0",
                "reason": "Approve the pilot Build.",
            }],
        )

        now = dashboard["now"]
        self.assertEqual(now["state"], "watching")
        self.assertEqual(now["target"]["id"], "build-1")
        self.assertFalse(now["requires_action"])
        earlier = [item for item in dashboard["next"]
                   if item["id"] == "earlier-decisions"]
        self.assertEqual(earlier, [{
            "id": "earlier-decisions", "kind": "earlier_decisions",
            "title": "Open from earlier work",
            "detail": "Approve the pilot spec?", "trailing": "1", "count": 1,
        }])

    def test_current_goal_approval_still_comes_first(self):
        earlier = {"decision_id": "pilot-approval", "mission_id": "pilot-build",
                   "title": "Approve the pilot spec?", "current_goal": False}
        current = {"decision_id": "goal-approval", "mission_id": "build-1",
                   "title": "Approve this Build?", "current_goal": True}
        dashboard = brain_dashboard(
            enabled=True, goal=GOAL, last={"status": "idle"},
            active_builds=[BUILD], open_decisions=[earlier, current])
        self.assertEqual(dashboard["now"]["state"], "needs_you")
        self.assertEqual(
            dashboard["now"]["primary_action"]["target_id"], "goal-approval")

        card = brain_dashboard(
            enabled=True, goal=GOAL, last={"status": "idle"},
            active_builds=[BUILD], entries=[{
                "id": "goal-card", "role": "brain", "kind": "authorization",
                "answered": False, "standing_intent_id": "goal-1",
                "reason": "Approve this Build.",
            }])
        self.assertEqual(card["now"]["state"], "needs_you")
        self.assertEqual(card["now"]["primary_action"]["target_id"], "goal-card")

    def test_status_names_the_current_goal_decision_first(self):
        brain = mock.Mock(
            repo_root="/repo", role="operator", transport_name="codex",
            model=None, effort="medium")
        brain.standing_intent.return_value = GOAL
        brain.active_builds.return_value = [BUILD]
        brain.queued_instruction_counts.return_value = {
            "follow_up": 0, "steer": 0}
        brain.active_branch.return_value = None
        brain.active_transport_name.return_value = "codex"
        brain.open_decisions.return_value = [
            {"decision_id": "a-pilot", "title": "Old", "current_goal": False},
            {"decision_id": "b-goal", "title": "New", "current_goal": True},
        ]

        with mock.patch("agentos.brain_product.brain_autopilot.status",
                        return_value={}):
            status = brain_status(brain=brain, graph=None)

        self.assertEqual(status["first_open_decision"]["decision_id"], "b-goal")
        self.assertEqual(
            status["dashboard"]["now"]["primary_action"]["target_id"], "b-goal")

    def test_quota_outage_owns_the_now_card_and_rides_along_when_paused(self):
        quota = {"transport": "codex", "error_class": "usage_exhausted",
                 "reset_at": 1_788_754_457.0, "observed_at": 1_788_740_000.0}
        active = brain_dashboard(
            enabled=True, goal=GOAL, last={"status": "failed", "code": "x"},
            quota=quota)
        self.assertEqual(active["now"]["state"], "quota")
        self.assertEqual(active["now"]["label"], "Out of quota")
        self.assertIn("codex has hit its usage limit", active["now"]["headline"])
        self.assertEqual(active["now"]["quota"], quota)
        self.assertFalse(active["now"]["requires_action"])
        paused = brain_dashboard(
            enabled=True, goal={**GOAL, "status": "paused"},
            last={"status": "idle"}, quota=quota)
        self.assertEqual(paused["now"]["state"], "paused",
                         "Resume stays the primary action while paused")
        self.assertEqual(paused["now"]["quota"], quota)
        decided = brain_dashboard(
            enabled=True, goal=GOAL, last={"status": "idle"}, quota=quota,
            open_decisions=[{"decision_id": "d1", "title": "Answer me"}])
        self.assertEqual(decided["now"]["state"], "needs_you",
                         "a card for the owner still wins")
        self.assertNotIn("quota", brain_dashboard(
            enabled=True, goal=GOAL, last={"status": "idle"})["now"])

    def test_waiting_explains_queued_work(self):
        dashboard = brain_dashboard(
            enabled=True, goal=GOAL, last={"status": "idle"},
            active_builds=[BUILD], queued_follow_up_count=1,
            queued_steer_count=2,
        )

        self.assertEqual(dashboard["now"]["state"], "waiting")
        self.assertIn("3 queued instructions", dashboard["now"]["summary"])
        self.assertEqual(dashboard["next"][0]["count"], 3)
        self.assertEqual(dashboard["next"][1]["kind"], "goal")

    def test_caught_up_includes_recent_brain_updates_only(self):
        dashboard = brain_dashboard(
            enabled=True, goal=GOAL, last={"status": "idle"}, entries=[
                {"id": "owner", "role": "owner", "kind": "chat",
                 "text": "Are you working?"},
                {"id": "done", "role": "brain", "kind": "action",
                 "summary": "Build approved", "state_label": "Completed",
                 "created_at": "2026-08-09T12:02:00Z"},
            ],
        )

        self.assertEqual(dashboard["now"]["state"], "caught_up")
        self.assertEqual([item["id"] for item in dashboard["recent"]],
                         ["done"])

    def test_reported_state_surfaces_latest_check_without_claiming_no_action(self):
        dashboard = brain_dashboard(
            enabled=True, goal=GOAL,
            last={"status": "reported", "report": "Run the owner pilot next."},
        )

        self.assertEqual(dashboard["now"]["state"], "reported")
        self.assertEqual(dashboard["now"]["summary"],
                         "Run the owner pilot next.")
        self.assertNotIn("Nothing needs attention", dashboard["now"]["headline"])

    def test_transport_projection_failure_keeps_status_available(self):
        brain = mock.Mock(
            repo_root="/repo", role="operator", transport_name="codex",
            model=None, effort="medium")
        brain.standing_intent.return_value = None
        brain.active_builds.return_value = []
        brain.queued_instruction_counts.return_value = {
            "follow_up": 0, "steer": 0,
        }
        brain.active_branch.return_value = None
        brain.active_transport_name.side_effect = RuntimeError(
            "graph temporarily unreadable")

        status = brain_status(brain=brain, graph=None)

        self.assertTrue(status["enabled"])
        self.assertEqual(status["transport"], "codex")
        self.assertIn("temporarily unreadable", status["error"])

    def test_off_and_paused_states_expose_only_relevant_action(self):
        off = brain_dashboard(enabled=False)
        paused = brain_dashboard(
            enabled=True, goal={**GOAL, "status": "paused"},
            last={"status": "idle"},
        )

        self.assertEqual(off["now"]["state"], "off")
        self.assertEqual(off["now"]["primary_action"]["kind"],
                         "open_settings")
        self.assertEqual(paused["now"]["state"], "paused")
        self.assertEqual(paused["now"]["primary_action"]["kind"],
                         "resume_goal")


class TransportQuotaTest(NativeCase):
    def test_transport_quota_reads_the_newest_recorded_turn(self):
        graph = self.graph
        now = 1_000_000.0
        self.assertIsNone(transport_quota(graph, "codex", "/r", now=now))
        record_transport_turn_outcome(
            graph, "codex", repo_root="/r", passed=False,
            error_class="usage_exhausted", reset_at=now + 3600,
            observed_at=now)
        quota = transport_quota(graph, "codex", "/r", now=now)
        self.assertEqual((quota["transport"], quota["reset_at"]),
                         ("codex", now + 3600))
        self.assertIsNone(transport_quota(
            graph, "codex", "/r", now=now + 3601), "reset passed")
        self.assertIsNone(transport_quota(graph, "claude", "/r", now=now))
        record_transport_turn_outcome(
            graph, "codex", repo_root="/r", passed=False,
            error_class="cooldown_hint", observed_at=now + 10)
        self.assertIsNone(transport_quota(
            graph, "codex", "/r", now=now)["reset_at"],
            "no stated reset is still an outage while fresh")
        self.assertIsNone(transport_quota(
            graph, "codex", "/r", now=now + 2 * 86400),
            "a day-old unstated outage is stale")
        record_transport_turn_outcome(
            graph, "codex", repo_root="/r", passed=False,
            error_class="transport", observed_at=now + 20)
        self.assertIsNone(transport_quota(graph, "codex", "/r", now=now))
        record_transport_turn_outcome(
            graph, "codex", repo_root="/r", passed=True,
            observed_at=now + 30)
        self.assertIsNone(transport_quota(graph, "codex", "/r", now=now))
        self.assertIsNone(transport_quota(None, "codex", "/r"))
        self.assertIsNone(transport_quota(object(), "codex", "/r"))


if __name__ == "__main__":
    unittest.main()
