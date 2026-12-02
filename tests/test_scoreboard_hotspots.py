"""Scoreboard hotspot rewrites keep the exact report of the per-item walks."""

from pathlib import Path
import unittest
from unittest import mock

from agentos import brain_canary, brain_trust, scoreboard
from agentos.brain_canary import latest_summary, start_canary
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

OWNER = "brian"


def _repo(base: Path, name: str, origin: str) -> str:
    root = base / name
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "config").write_text(
        f'[remote "origin"]\n\turl = {origin}\n', encoding="utf-8")
    return str(root)


def _event(graph, payload, creator="agentos"):
    return graph.put_node("Event", payload, {"creator": creator})


def _cohort(graph, root: str):
    ideas = [graph.put_node("Idea", {
        "text": f"Canary {index}", "status": "queued",
        "repository_root": root}, {"creator": "test"}) for index in range(5)]
    goal = graph.put_node("Memory", {
        "kind": "constraint",
        "statement": "Run only: " + " ".join(node.id for node in ideas),
        "scope": {"repo_root": root},
        "tags": ["operator-brain", "standing-intent", "brain-epoch-2"],
    }, {"creator": "operator-brain"})
    start = start_canary(graph, idea_ids=[node.id for node in ideas],
                         repo_root=root, actor=OWNER, goal_id=goal.id)
    return ideas, goal, start


def _plan(graph, goal, idea, mission):
    return _event(graph, {
        "kind": "operator_brain.action", "action": "plan_queued",
        "target": {"idea_id": idea.id, "engine": "claude"},
        "result": {"state": "SPEC_READY", "mission_id": mission.id},
        "status": "success", "authorization_mode": "do_and_report",
        "action_class": brain_trust.CLASS_PLAN_QUEUED,
        "eligibility": {"eligible": True}, "standing_intent_id": goal.id,
    }, "operator-brain")


def _approve(graph, mission, choice="approve"):
    decision = graph.put_node("Decision", {
        "options": ["approve", "reject"], "mission_digest": mission.digest,
        "mission_id": mission.id}, {"creator": "agentos"})
    graph.put_edge(decision.id, mission.id, "decides")
    answer = graph.put_node("Answer", {"choice": choice}, {"creator": OWNER})
    graph.put_edge(answer.id, decision.id, "answers")


def _ask_first_approval(graph, goal, mission):
    decision = graph.put_node("Decision", {
        "kind": brain_trust.AUTHORIZATION_KIND, "action": "approve",
        "options": ["authorize", "reject"], "target": {"mission_id": mission.id},
        "standing_intent_id": goal.id}, {"creator": "operator-brain"})
    answer = graph.put_node("Answer", {"choice": "authorize"}, {"creator": OWNER})
    graph.put_edge(answer.id, decision.id, "answers")
    _event(graph, {
        "kind": "operator_brain.action", "action": "approve",
        "status": "success", "authorization_mode": "ask_first",
        "mission_id": mission.id, "authorization_id": decision.id,
        "standing_intent_id": goal.id}, "operator-brain")


def _mission(graph, idea, root, index, hub):
    conversation = graph.put_node(
        "Conversation", {"status": "complete"}, {"creator": "oracle"})
    graph.put_edge(conversation.id, idea.id, "derived_from")
    if hub is not None:
        graph.put_edge(idea.id, hub.id, "derived_from")
    mission = graph.put_node("Mission", {
        "goal": f"Mission {index}", "work_binding": {"work_id": idea.id},
        "repository": {"root": root},
        "verification_commands": [["python", "-m", "unittest", f"t{index % 7}"]],
    }, {"creator": "test"})
    graph.put_edge(conversation.id, mission.id, "proposes")
    return mission


def _run(graph, mission, index):
    run = graph.put_node("Run", {"engine": "claude"}, {"creator": "agentos"})
    graph.put_edge(mission.id, run.id, "executed_as")
    evidence = graph.put_node("Evidence", {"observations": [{
        "argv": ["python", "-m", "unittest", f"t{index % 7}"],
        "exit_code": index % 3 == 0, "duration_ms": 10 + index}]},
        {"creator": "agentos"})
    graph.put_edge(run.id, evidence.id, "produced")


def _finish(graph, mission, state):
    for step in ("SPEC_READY", "RUNNING", state):
        transition = _event(graph, {
            "kind": "workflow.transition", "mission": mission.id, "state": step})
    graph.put_edge(mission.id, transition.id, "produced")


def build_fixture(graph, base: Path, *, missions: int, noise: int) -> list[dict]:
    """A canary cohort plus scoreboard-shaped missions, lineage hubs, and noise."""
    roots = [_repo(base, f"repo{index}", f"git@github.com:btmerr/r{index}.git")
             for index in range(3)]
    ideas, goal, _ = _cohort(graph, roots[0])
    hub = graph.put_node("Memory", {"kind": "hub"}, {"creator": "test"})
    rows = []
    for idea in ideas:
        mission = _mission(graph, idea, roots[0], len(rows), hub)
        _plan(graph, goal, idea, mission)
        _approve(graph, mission)
        _finish(graph, mission, "MERGED")
        brain_trust.record_mission_grade(
            graph, mission.id, "keep", f"claude, delegated by {OWNER} (grading)",
            "Complete.")
        rows.append({"mission_id": mission.id, "state": "MERGED"})
    for index in range(missions):
        tags = ["synthetic"] if index % 5 == 0 else []
        idea = graph.put_node("Idea", {"text": f"Work {index}", "status": "planned",
                                       "tags": tags}, {"creator": "test"})
        mission = _mission(graph, idea, roots[index % 3], index,
                           None if tags else hub)
        state = ("MERGED", "FAILED", "CANCELLED")[index % 3]
        _finish(graph, mission, state)
        if index % 2:
            _run(graph, mission, index)
        if index % 4 == 0:
            _approve(graph, mission)
        if index % 6 == 0:
            _ask_first_approval(graph, goal, mission)
        _plan(graph, goal, idea, mission)
        rows.append({"mission_id": mission.id, "state": state})
    for index in range(noise):
        _event(graph, {"kind": "noise", "index": index,
                       "result": {"job_id": f"job-{index}"}})
    return rows


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ScoreboardHotspotEquivalenceTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.base = self.root.resolve()
        # The canary reads its alias map from the graph's state root.
        self.graph.state_root = self.base
        self.rows = build_fixture(self.graph, self.base, missions=40, noise=50)

    def _missions(self):
        return [self.graph.require(row["mission_id"]) for row in self.rows]

    def test_synthetic_lineage_matches_graph_lineage(self):
        # A synthetic Idea exactly twelve and thirteen lineage steps away,
        # and a cycle, bound the memoized walk at Graph.lineage's depth.
        for depth in (12, 13):
            idea = self.graph.put_node("Idea", {"tags": ["Synthetic "]},
                                       {"creator": "test"})
            current = idea
            for _ in range(depth - 1):
                step = self.graph.put_node("Memory", {}, {"creator": "test"})
                self.graph.put_edge(step.id, current.id, "supersedes")
                current = step
            mission = self.graph.put_node("Mission", {}, {"creator": "test"})
            self.graph.put_edge(mission.id, current.id, "derived_from")
            self.graph.put_edge(current.id, mission.id, "produced")
            self.rows.append({"mission_id": mission.id, "state": "MERGED"})
        graph = scoreboard._ReportGraph(self.graph)
        synthetic = scoreboard._SyntheticLineage(graph)
        seen = []
        for mission in self._missions():
            bundle = mock.Mock(mission=mission)
            expected = scoreboard._has_synthetic_tag(mission.payload) or any(
                item["node"].type == "Idea"
                and scoreboard._has_synthetic_tag(item["node"].payload)
                for item in self.graph.lineage(mission.id))
            self.assertEqual(synthetic.of(bundle), expected, mission.id)
            seen.append(expected)
        self.assertEqual(seen[-2:], [True, False])
        self.assertIn(True, seen[:-2])
        self.assertIn(False, seen[:-2])

    def test_canary_scans_events_once_and_matches_unshared_reads(self):
        with mock.patch.object(brain_canary, "_reads", lambda graph: graph):
            expected = latest_summary(self.graph)
        scans = []
        original = brain_canary.iter_select

        def counting(graph, node_type, **filters):
            scans.append((node_type, bool(filters)))
            return original(graph, node_type, **filters)

        with mock.patch.object(brain_canary, "iter_select", counting):
            actual = latest_summary(self.graph)
        self.assertEqual(actual, expected)
        self.assertEqual(actual["status"], "failed")
        self.assertGreater(actual["owner_touches"]["approvals"], 0)
        self.assertGreater(actual["owner_touches"]["rescues"], 0)
        full = [node_type for node_type, filtered in scans if not filtered]
        self.assertEqual(sorted(full), ["Answer", "Event"])

    def test_mission_state_index_matches_latest_transition_scan(self):
        for mission in self._missions():
            transitions = [
                node for node in self.graph.iter_type("Event")
                if node.payload.get("kind") == "workflow.transition"
                and node.payload.get("mission") == mission.id]
            latest = max(transitions, key=lambda node: node.id)
            self.assertEqual(brain_canary._mission_state(self.graph, mission.id),
                             latest.payload["state"])

    def test_repository_identity_is_probed_once_per_root_per_report(self):
        # compute_native reads planning-attempt failures from the native job
        # tables and hands them to the walk this way; this fixture has none.
        self.graph._native_planning_failures = []
        original = scoreboard._repository_identity_for_root
        with mock.patch.object(scoreboard, "_repository_identity_for_root",
                               side_effect=original) as probe:
            report = scoreboard._compute(self.graph, self.rows)
        self.assertEqual(sorted(report["repos"]),
                         ["btmerr/r0", "btmerr/r1", "btmerr/r2"])
        self.assertEqual(sum(row["missions"] for row in report["repos"].values()),
                         len(self.rows))
        self.assertEqual(probe.call_count, 3)


if __name__ == "__main__":
    unittest.main()
