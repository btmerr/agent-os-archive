"""Bounded recurring deslop-idea emitter: rate limit, dedupe, the
enforcement-layer warning variant, and the churn-window anchor.

Hermetic — no runner.process, no test_service_loop helpers. The slopcheck
measurement seam (agentos.service._load_slopcheck) is monkeypatched with a
fake that reuses tools/slopcheck.py's real (pure, deterministic)
rank_hotspots and fakes only the I/O-touching calls, so no real git corpus
of high-CC functions is needed. The graph and mission rows live on a
disposable PostgreSQL project (tests/native_case.py).
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

from agentos import deslop
from agentos import policy as policy_mod
from agentos import service as service_mod
from agentos.ids import ulid
from agentos.service import MissionService
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

TOOLS = Path(__file__).resolve().parents[1] / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
import slopcheck  # noqa: E402  (real, pure ranking logic reused by the fake)

PROV = {"creator": "test"}

WIDGETS = {"path": "agentos/widgets.py", "name": "handle", "cc": 15,
           "sloc": 40, "mass": 94.9, "line": 10}
GADGETS = {"path": "agentos/gadgets.py", "name": "process", "cc": 12,
           "sloc": 30, "mass": 65.7, "line": 5}
SERVICE = {"path": "agentos/service.py", "name": "dispatch", "cc": 20,
           "sloc": 50, "mass": 141.4, "line": 100}
FUNCS = [WIDGETS, GADGETS, SERVICE]
CHURN = {"agentos/widgets.py": 5, "agentos/gadgets.py": 3,
         "agentos/service.py": 2}
# hotspot = mass * commits: widgets 474.5, service 282.8, gadgets 197.1


class _FakeSlop:
    """Deterministic stand-in for tools/slopcheck.py's public surface."""

    def __init__(self, functions=FUNCS, churn=CHURN):
        self.functions = functions
        self.churn = churn
        self.since_calls: list[str] = []

    def load_worktree(self, root, targets, excludes):
        return []

    def analyze(self, corpus):
        return {"worst_functions": list(self.functions)}

    def file_churn(self, root, since):
        self.since_calls.append(since)
        return dict(self.churn)

    rank_hotspots = staticmethod(slopcheck.rank_hotspots)


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class DeslopTestCase(NativeGraphCase):
    def setUp(self) -> None:
        super().setUp()
        self.service = MissionService.__new__(MissionService)
        self.service.graph = self.graph
        # Policy writes record their audit in the state root's graph: point
        # that state root at this disposable PostgreSQL project.
        self.configure_native_state(self.root / "state")
        policy_mod.reset_store()
        self.addCleanup(policy_mod.reset_store)

    def _enable(self, *, max_open_ideas: int | None = None) -> None:
        policy_mod.set_value("deslop.emit_enabled", True, "test")
        if max_open_ideas is not None:
            policy_mod.set_value(
                "deslop.max_open_ideas", max_open_ideas, "test")

    def _run(self, fake: "_FakeSlop | None" = None):
        fake = fake or _FakeSlop()
        with mock.patch.object(
                service_mod, "_load_slopcheck", return_value=fake):
            created = deslop.run_cycle(self.service)
        return created, fake

    def _existing_idea(self, target: dict, *, status: str = "queued"):
        return self.graph.put_node("Idea", {
            "text": "pre-existing", "repository_root": "/repo",
            "tags": [deslop.TAG], "status": status,
            "deslop_target": target,
        }, PROV)

    def _mission(self, state: str, writable_paths: list[str]) -> None:
        mission = self.mission(ulid(), payload={"writable_paths": writable_paths})
        self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"))
        if state == "MERGED":
            self.advance(mission.id, ("FAILED", "provider_failed"),
                         ("DRAFT_READY", "delivered"), ("MERGED", "merge_finalized"))
        self.assertEqual(self.graph.mission_rows(mission_id=mission.id, limit=1)[0]["state"], state)

    def _idea_nodes(self) -> list:
        return self.graph.nodes_of_type("Idea", limit=1000)


class DisabledByDefaultTest(DeslopTestCase):
    def test_disabled_emits_nothing_and_never_measures(self):
        exploding = mock.Mock(
            side_effect=AssertionError("slopcheck must not run when disabled"))
        with mock.patch.object(
                service_mod, "_load_slopcheck", exploding):
            created = deslop.run_cycle(self.service)
        self.assertEqual(created, [])
        self.assertEqual(self._idea_nodes(), [])
        self.assertEqual(self.graph.nodes_of_type("Receipt", limit=100), [])


class RateLimitTest(DeslopTestCase):
    def test_appends_at_most_max_open_ideas_ranked_by_hotspot(self):
        self._enable(max_open_ideas=2)
        created, fake = self._run()
        self.assertEqual(len(created), 2)
        paths = {node.payload["deslop_target"]["path"] for node in created}
        # widgets (474.5) and service (282.8) beat gadgets (197.1).
        self.assertEqual(paths, {"agentos/widgets.py", "agentos/service.py"})
        for node in created:
            self.assertEqual(node.payload["tags"], [deslop.TAG])
            self.assertEqual(node.payload["status"], "queued")

    def test_existing_queued_idea_consumes_a_slot(self):
        self._existing_idea(
            {"path": "agentos/other.py", "line": 1, "name": "unrelated"})
        self._enable(max_open_ideas=2)
        created, _ = self._run()
        self.assertEqual(len(created), 1)
        self.assertEqual(
            created[0].payload["deslop_target"]["path"], "agentos/widgets.py")

    def test_zero_free_slots_skips_measurement_entirely(self):
        for i in range(3):
            self._existing_idea(
                {"path": f"agentos/other{i}.py", "line": i, "name": "x"})
        self._enable(max_open_ideas=3)
        exploding = mock.Mock(
            side_effect=AssertionError("slopcheck must not run at zero slots"))
        with mock.patch.object(service_mod, "_load_slopcheck", exploding):
            created = deslop.run_cycle(self.service)
        self.assertEqual(created, [])


class TextGenerationTest(DeslopTestCase):
    def test_refactor_text_is_measurement_derived(self):
        self._enable(max_open_ideas=1)
        created, _ = self._run()
        [node] = created
        text = node.payload["text"]
        self.assertIn("agentos/widgets.py:10", text)
        self.assertIn("CC 15", text)
        self.assertIn("mass 94.9", text)
        self.assertIn("churned 5x", text)
        self.assertIn("handle", text)
        self.assertIn("suite", text.lower())
        self.assertIn("erosion delta", text.lower())
        self.assertIn("verbosity", text.lower())
        self.assertIn("below CC 10", text)
        self.assertIn("writable_paths=[agentos/widgets.py]", text)

    def test_enforcement_layer_target_gets_warning_not_refactor_instruction(self):
        fake = _FakeSlop(functions=[SERVICE], churn=CHURN)
        self._enable(max_open_ideas=1)
        created, _ = self._run(fake)
        [node] = created
        self.assertEqual(node.payload["deslop_target"]["path"], "agentos/service.py")
        text = node.payload["text"]
        self.assertIn("needs-strong-tests", text)
        self.assertIn("enforcement layer", text)
        self.assertIn("characterization tests", text)
        self.assertNotIn("Acceptance bar", text)


class DedupeTest(DeslopTestCase):
    def test_open_idea_for_target_is_never_duplicated(self):
        self._existing_idea(
            {"path": "agentos/widgets.py", "line": 10, "name": "handle"})
        self._enable(max_open_ideas=3)
        created, _ = self._run()
        paths = {node.payload["deslop_target"]["path"] for node in created}
        self.assertNotIn("agentos/widgets.py", paths)
        self.assertEqual(paths, {"agentos/gadgets.py", "agentos/service.py"})

    def test_retired_idea_target_never_resurrects(self):
        target = {"path": "agentos/gadgets.py", "line": 5, "name": "process"}
        original = self._existing_idea(target, status="queued")
        retired = self.graph.put_node("Idea", {
            **dict(original.payload), "status": "retired",
            "retirement_reason": "not worth it",
        }, PROV)
        self.graph.put_edge(retired.id, original.id, "supersedes")
        self._enable(max_open_ideas=3)
        created, _ = self._run()
        paths = {node.payload["deslop_target"]["path"] for node in created}
        self.assertNotIn("agentos/gadgets.py", paths)
        self.assertEqual(paths, {"agentos/widgets.py", "agentos/service.py"})
        # Retired heads never occupy a rate-limit slot.
        self.assertEqual(len(created), 2)

    def test_active_mission_touching_the_file_blocks_the_target(self):
        self._mission("RUNNING", ["agentos/widgets.py"])
        # A closed-out mission on a different file must not dedupe anything.
        self._mission("MERGED", ["agentos/gadgets.py"])
        self._enable(max_open_ideas=3)
        created, _ = self._run()
        paths = {node.payload["deslop_target"]["path"] for node in created}
        self.assertNotIn("agentos/widgets.py", paths)
        self.assertIn("agentos/gadgets.py", paths)
        self.assertEqual(paths, {"agentos/gadgets.py", "agentos/service.py"})


class ChurnWindowAnchorTest(DeslopTestCase):
    def test_first_cycle_uses_the_bounded_default_window(self):
        self._enable(max_open_ideas=5)
        _, fake = self._run(_FakeSlop(functions=[WIDGETS], churn=CHURN))
        self.assertEqual(fake.since_calls, [deslop.DEFAULT_CHURN_WINDOW])
        receipts = self.graph.nodes_of_type("Receipt", limit=100)
        anchors = [r for r in receipts
                   if r.payload.get("kind") == deslop.EMIT_CYCLE_KIND]
        self.assertEqual(len(anchors), 1)
        self.assertEqual(anchors[0].payload["since"], deslop.DEFAULT_CHURN_WINDOW)
        self.assertTrue(anchors[0].payload["head_commit"])

    def test_second_cycle_anchors_to_the_prior_run_not_the_default_window(self):
        self._enable(max_open_ideas=5)
        self._run(_FakeSlop(functions=[WIDGETS], churn=CHURN))
        _, second_fake = self._run(_FakeSlop(functions=[WIDGETS], churn=CHURN))
        self.assertEqual(len(second_fake.since_calls), 1)
        self.assertNotEqual(second_fake.since_calls[0], deslop.DEFAULT_CHURN_WINDOW)


if __name__ == "__main__":
    unittest.main()
