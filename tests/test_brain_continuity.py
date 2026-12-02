"""Provider-neutral durability proof for the two-role Brain."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agentos.brain import OperatorBrain
from agentos.brain_continuity import (
    BrainContinuityError, assert_snapshot_preserved, graph_snapshot,
)
from agentos.storage.project_graph import ProjectGraph
from agentos.oracle.transport import OracleTurn
from tests.native_case import NativeCase, refuse_sqlite_graph
from tools.brain_continuity_drill import (
    APIError, _assert_seed_preflight, _authorization_is_derived_from,
    _continuity_authorization, cleanup,
)


def _response(message: str) -> dict:
    return {
        "action": "report_only", "target": {"message": message},
        "rationale": "continuity proof", "ask_first": False,
        "message": message,
    }


class Transport:
    def __init__(self, engine_id: str, *messages: str) -> None:
        self.engine_id = engine_id
        self.messages = list(messages)
        self.calls: list[dict] = []

    def run_turn(self, **kwargs):
        on_launch = kwargs.pop("on_launch", None)
        if callable(on_launch):
            on_launch()
        self.calls.append(kwargs)
        message = self.messages.pop(0)
        return OracleTurn(
            self.engine_id, f"{self.engine_id}-disposable-session",
            json.dumps(_response(message)), 1, "",
        )


class Service:
    def __init__(self, graph, transports) -> None:
        self.graph, self.transports = graph, transports
        self.notifier = None

    def record_memory(self, **kwargs):
        supersedes = kwargs.pop("supersedes", None)
        node = self.graph.put_node("Memory", {
            "scope": {"repo_root": kwargs["repo_root"], "slug": None},
            "kind": kwargs["kind"], "statement": kwargs["statement"],
            "detail": kwargs["detail"], "tags": kwargs["tags"],
            "source": {"node_id": "", "node_type": "manual",
                       "mission_id": None},
        }, {"creator": kwargs["actor"]})
        if supersedes:
            self.graph.put_edge(node.id, supersedes, "supersedes")
        return {"id": node.id, "payload": dict(node.payload)}

    def list_missions(self, **_kwargs):
        return []

    def show(self, mission_id):
        raise KeyError(mission_id)

    def open_decisions(self):
        return []

    def operator_board(self, **_kwargs):
        return {"missions": [], "decisions": [], "backlog": [],
                "engine_health": []}


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class BrainContinuityTest(NativeCase):
    def setUp(self):
        super().setUp()
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT")))
        self.root = Path(directory)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state_root = self.root / "state"
        self.graph.state_root = self.state_root

    def _open_graph(self):
        graph = ProjectGraph(self.database, self.scope, self.project)
        # Match MissionService's native state-root wiring on every reopen.
        graph.state_root = self.state_root
        self.addCleanup(graph.close)
        return graph

    def test_provider_and_model_switch_preserves_graph_and_drops_sessions(self):
        codex = Transport("codex", "assistant on sol", "operator on sol")
        service = Service(self.graph, {"codex": codex})
        operator = OperatorBrain(
            service, self.repo, transport="codex", model="gpt-5.6-sol")
        assistant = OperatorBrain(
            service, self.repo, transport="codex", model="gpt-5.6-sol",
            role="assistant")
        goal = operator.nudge("Continuity assignment marker")
        assistant_turn = assistant.conversational_intent(
            "Assistant continuity marker")
        assistant_reply = assistant.step()
        follow_up = operator.conversational_intent(
            "Operator continuity marker", mode="follow_up")
        progress_reply = operator.step()
        steer = self.graph.put_node("Event", {
            "kind": "operator_brain.owner_steer", "brain_epoch": 2,
            "agent_role": "operator", "repo_root": str(self.repo),
            "standing_intent_id": goal["id"], "message": "branch marker",
            "branch_origin_id": goal["id"],
        }, {"creator": "operator-brain"})
        self.graph.put_edge(steer.id, goal["id"], "derived_from")
        activation = self.graph.put_node("Event", {
            "kind": "operator_brain.branch_activated", "brain_epoch": 2,
            "agent_role": "operator", "repo_root": str(self.repo),
            "standing_intent_id": goal["id"], "branch_id": steer.id,
            "branch_origin_id": goal["id"], "proposal_digest": "sha256:p",
            "state_digest": "sha256:s",
        }, {"creator": "operator-brain"})
        self.graph.put_edge(activation.id, steer.id, "derived_from")
        authorization = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization", "brain_epoch": 2,
            "agent_role": "operator", "repo_root": str(self.repo),
            "standing_intent_id": goal["id"], "branch_id": steer.id,
            "question": "Allow marker proposal?", "action": "submit_idea",
            "target": {"text": "marker", "engine": "codex"},
            "ask_first": True, "proposal_digest": "sha256:p",
            "options": ["authorize", "reject"],
        }, {"creator": "operator-brain"})
        self.graph.put_edge(authorization.id, activation.id, "decides")
        memory = service.record_memory(
            statement="Durable memory marker", repo_root=str(self.repo),
            kind="constraint", detail="continuity", tags=["continuity"],
            actor="test")
        seed_ids = {
            "memory_id": memory["id"], "standing_intent_id": goal["id"],
            "assistant_turn_id": assistant_turn["turn_id"],
            "assistant_reply_id": assistant_reply["event_id"],
            "operator_follow_up_id": follow_up["turn_id"],
            "operator_progress_reply_id": progress_reply["event_id"],
            "operator_steer_id": steer.id,
            "branch_activation_id": activation.id,
            "authorization_id": authorization.id,
        }
        before = graph_snapshot(
            self.graph, self.repo, memory_id=memory["id"], seed_ids=seed_ids)
        self.assertEqual(before["standing_intent_id"], goal["id"])
        self.assertEqual(before["active_branch_id"], steer.id)
        self.assertEqual(before["authorization"]["target"]["text"], "marker")
        self.assertTrue(before["authorization"]["ask_first"])
        self.assertEqual(
            before["branch_activation"]["proposal_digest"], "sha256:p")
        self.assertEqual(
            before["branch_activation"]["state_digest"], "sha256:s")
        self.assertTrue(assistant._session_threads)
        self.assertTrue(operator._session_threads)

        operator.retire_generation()
        assistant.retire_generation()
        self.assertEqual(operator._session_threads, {})
        self.assertEqual(assistant._session_threads, {})
        self.graph.close()

        # A service restart re-opens only the graph. A different provider gets
        # a fresh process-local session map and the complete graph-side tail.
        self.graph = self._open_graph()
        muse = Transport("muse", "assistant on muse", "operator on muse")
        restarted = Service(self.graph, {"muse": muse})
        assistant2 = OperatorBrain(
            restarted, self.repo, transport="muse", model="muse-spark-1.2",
            role="assistant")
        operator2 = OperatorBrain(
            restarted, self.repo, transport="muse", model="muse-spark-1.2")
        self.assertEqual(assistant2._session_threads, {})
        self.assertEqual(operator2._session_threads, {})
        after = graph_snapshot(
            self.graph, self.repo, memory_id=memory["id"], seed_ids=seed_ids)
        assert_snapshot_preserved(before, after)
        self.assertEqual(operator2.standing_intent()["id"], goal["id"])
        operator2.conversational_intent(
            "Muse continuity probe", mode="follow_up")
        operator2.step()
        self.assertIn("Operator continuity marker", muse.calls[0]["prompt"])

    def test_missing_identity_fails_closed(self):
        with self.assertRaisesRegex(BrainContinuityError, "memory missing"):
            graph_snapshot(self.graph, self.repo, memory_id="01AAAAAAAAAAAAAAAAAAAAAAAA")

    def test_changed_authority_node_fails_closed(self):
        original = {
            "repo_root": str(self.repo), "brain_epoch": 2, "memory_id": "m",
            "standing_intent_id": "g", "active_branch_id": "b",
            "authorization": {"id": "a", "ask_first": True},
            "branch_activation": {"proposal_digest": "sha256:p"},
            "nodes": {"a": {"id": "a", "payload": {"target": "before"}}},
            "edges": [{"id": 1, "src": "a", "dst": "b", "type": "decides"}],
        }
        changed = {
            **original,
            "nodes": {"a": {"id": "a", "payload": {"target": "after"}}},
        }
        with self.assertRaisesRegex(BrainContinuityError, "node changed a"):
            assert_snapshot_preserved(original, changed)

    def test_changed_authorization_binding_fails_closed(self):
        original = {
            "repo_root": str(self.repo), "brain_epoch": 2, "memory_id": "m",
            "standing_intent_id": "g", "active_branch_id": "b",
            "authorization": {"id": "a", "ask_first": True,
                              "target": {"text": "marker"}},
            "branch_activation": {"proposal_digest": "sha256:p",
                                  "state_digest": "sha256:s"},
            "nodes": {}, "edges": [],
        }
        changed = {**original, "authorization": {
            "id": "a", "ask_first": False, "target": {"text": "marker"}}}
        with self.assertRaisesRegex(BrainContinuityError, "authorization"):
            assert_snapshot_preserved(original, changed)

        changed_edge = {**original, "edges": [{
            "id": 1, "src": "a", "dst": "wrong", "type": "decides"}]}
        with self.assertRaisesRegex(BrainContinuityError, "edge changed 1"):
            assert_snapshot_preserved(
                {**original, "edges": [{
                    "id": 1, "src": "a", "dst": "b", "type": "decides"}]},
                changed_edge)

    def test_seed_preflight_refuses_active_assignment_and_needs_you(self):
        active = {
            "enabled": True, "roles": {
                "assistant": {"error": None},
                "operator": {
                    "error": None, "goal": {"id": "real-goal", "status": "active"},
                    "active_build_count": 0, "queued_follow_up_count": 0,
                    "queued_steer_count": 0,
                },
            },
        }
        with self.assertRaisesRegex(APIError, "refuses to replace"):
            _assert_seed_preflight(active, [])
        idle = {**active, "roles": {
            **active["roles"], "operator": {
                **active["roles"]["operator"], "goal": None}}}
        with self.assertRaisesRegex(APIError, "empty Needs You"):
            _assert_seed_preflight(idle, [{"decision_id": "real-decision"}])

    def test_marker_authorization_uses_real_projection_and_graph_binding(self):
        marker = "marker-7"
        projected = [{
            "id": "authorization", "kind": "authorization",
            "answered": False, "action": "submit_idea",
            "text": (
                "Proposes: submit idea CONTINUITY-PROPOSAL " + marker),
            # Production projections carry neither target nor branch_id.
        }]
        self.assertEqual(
            _continuity_authorization(projected, marker), projected[0])
        self.assertIsNone(
            _continuity_authorization(projected, "different-marker"))

        steer = self.graph.put_node("Event", {"kind": "owner_steer"},
                                    {"creator": "test"})
        other = self.graph.put_node("Event", {"kind": "other_steer"},
                                    {"creator": "test"})
        decision_event = self.graph.put_node(
            "Event", {"kind": "operator_brain.decision"},
            {"creator": "test"})
        authorization = self.graph.put_node("Decision", {
            "kind": "operator_brain.authorization",
            "decision_event_id": decision_event.id,
            "action": "submit_idea",
            "target": {"text": f"CONTINUITY-PROPOSAL {marker}"},
        }, {"creator": "test"})
        self.graph.put_edge(decision_event.id, steer.id, "derived_from")
        self.assertTrue(_authorization_is_derived_from(
            self.graph, authorization.id, steer.id, marker))
        self.assertFalse(_authorization_is_derived_from(
            self.graph, authorization.id, other.id, marker))
        self.assertFalse(_authorization_is_derived_from(
            self.graph, authorization.id, steer.id, "wrong-marker"))

    def test_cleanup_rejects_only_drill_authorization_and_retires_markers(self):
        state = self.state_root
        graph = self._open_graph()
        goal = graph.put_node("Memory", {
            "scope": {"repo_root": str(self.repo), "slug": None},
            "kind": "constraint", "statement": "drill goal", "detail": "",
            "tags": ["operator-brain", "standing-intent", "brain-epoch-2"],
            "source": {"node_id": "", "node_type": "manual",
                       "mission_id": None},
        }, {"creator": "operator-brain"})
        marker = graph.put_node("Memory", {
            "scope": {"repo_root": str(self.repo), "slug": None},
            "kind": "constraint", "statement": "marker", "detail": "",
            "tags": ["provider-continuity-drill"],
            "source": {"node_id": "", "node_type": "manual",
                       "mission_id": None},
        }, {"creator": "test"})
        decision = graph.put_node("Decision", {
            "kind": "operator_brain.authorization", "options": ["authorize", "reject"],
        }, {"creator": "operator-brain"})
        graph.close()
        manifest_path = self.root / "continuity.json"
        manifest_path.write_text(json.dumps({
            "version": 2, "phase": "seeded", "marker": "marker",
            "repo_root": str(self.repo), "snapshot": {}, "cleanup": {},
            "seed_ids": {
                "standing_intent_id": goal.id, "memory_id": marker.id,
                "authorization_id": decision.id,
            },
        }), encoding="utf-8")

        class FakeAPI:
            completed = False

            def request(inner, path, *, body=None, idempotency_key=None):
                del idempotency_key
                if path == "/brain/status":
                    return {"enabled": True, "roles": {"operator": {
                        "goal": {"id": goal.id, "status": (
                            "completed" if inner.completed else "active")},
                        "active_branch": None if inner.completed else {"branch_id": "b"},
                    }}}
                if path == "/decisions":
                    check = self._open_graph()
                    try:
                        answered = bool(check.neighbors(
                            decision.id, edge_type="answers", direction="in"))
                    finally:
                        check.close()
                    return [] if answered else [{"decision_id": decision.id}]
                if path.endswith("/answer"):
                    self.assertEqual(body, {"choice": "reject"})
                    append = self._open_graph()
                    try:
                        answer = append.put_node(
                            "Answer", {"choice": "reject"}, {"creator": "test"})
                        append.put_edge(answer.id, decision.id, "answers")
                    finally:
                        append.close()
                    return {"choice": "reject"}
                if path == "/brain/message":
                    self.assertTrue(str(body["message"]).startswith("/complete"))
                    inner.completed = True
                    return {"status": "accepted"}
                if path == "/memories":
                    self.assertEqual(body["supersedes"], marker.id)
                    append = self._open_graph()
                    try:
                        retired = append.put_node("Memory", {
                            "scope": {"repo_root": body["repo_root"], "slug": None},
                            "kind": body["kind"], "statement": body["statement"],
                            "detail": body["detail"], "tags": body["tags"],
                            "source": {"node_id": "", "node_type": "manual",
                                       "mission_id": None},
                        }, {"creator": "test"})
                        append.put_edge(retired.id, marker.id, "supersedes")
                        return {"id": retired.id}
                    finally:
                        append.close()
                raise AssertionError(path)

        args = type("Args", (), {
            "state_root": str(state), "manifest": str(manifest_path),
            "api": "http://unused",
        })()
        fake = FakeAPI()
        with mock.patch(
                "tools.brain_continuity_drill.AgentAPI", return_value=fake), \
                mock.patch("tools.brain_continuity_drill._token", return_value="token"), \
                mock.patch("tools.brain_continuity_drill._open_graph", side_effect=lambda _root: self._open_graph()):
            self.assertEqual(cleanup(args), 0)
        cleaned = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(cleaned["phase"], "cleaned")
        self.assertEqual(cleaned["cleanup"]["authorization_choice"], "reject")
        self.assertEqual(cleaned["cleanup"]["needs_you_count"], 0)

    def test_cleanup_refuses_when_assignment_authority_moved(self):
        manifest_path = self.root / "moved.json"
        manifest_path.write_text(json.dumps({
            "version": 2, "phase": "seeded", "marker": "marker",
            "repo_root": str(self.repo), "snapshot": {}, "cleanup": {},
            "seed_ids": {"standing_intent_id": "drill-goal"},
        }), encoding="utf-8")

        class FakeAPI:
            calls = []

            def request(inner, path, **_kwargs):
                inner.calls.append(path)
                return {"enabled": True, "roles": {"operator": {
                    "goal": {"id": "real-goal", "status": "active"}}}}

        args = type("Args", (), {
            "state_root": str(self.root), "manifest": str(manifest_path),
            "api": "http://unused",
        })()
        fake = FakeAPI()
        with mock.patch(
                "tools.brain_continuity_drill.AgentAPI", return_value=fake), \
                mock.patch("tools.brain_continuity_drill._token", return_value="token"):
            with self.assertRaisesRegex(APIError, "refuses to touch"):
                cleanup(args)
        self.assertEqual(fake.calls, ["/brain/status"])


if __name__ == "__main__":
    unittest.main()
