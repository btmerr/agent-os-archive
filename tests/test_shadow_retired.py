"""Proves the shadow reviewer's live audition/creation machinery is retired.

No code path can ever produce a new shadow-flagged Review or a
shadow-reviewer-promotion Decision again. Already-recorded shadow=true
Review nodes and their overseer.shadow_reviewed Events (written before the
retirement) must still render exactly as before wherever history is read:
evidence.py's evidence pack, its tool_result.py compact projection, and
build_product.py's timeline. Neither agentos/bundles.py, agentos/tool_result.py,
nor agentos/calibration.py may keep any coupling to the retired live-audition
machinery.
"""

import inspect
import unittest

from unittest.mock import patch

from agentos import bundles as bundles_mod
from agentos import calibration as calibration_mod
from agentos import overseer as overseer_mod
from agentos import policy as policy_mod
from agentos import tool_result as tool_result_mod
from agentos.build_product import project_build_detail
from agentos.evidence import evidence_pack, render_markdown
from agentos.flight_recorder import close_recorders
from agentos.routing_ledger import load_routing_policy
from agentos.service import MissionService
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support import copy_repository_fixture, install_thread_leak_check, wait_until
from tests.test_auto_merge import InstantVerificationRunner
from tests.test_service_loop import (
    APPROVE_REVIEW, GOOD_SCRIPT, StubEngine, StubOracle, proposal,
)


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class NoLiveShadowMachineryTest(unittest.TestCase):
    """Static proof: the retired symbols/keys are gone, not just unused."""

    def test_overseer_has_no_shadow_turn_subsystem(self):
        removed = (
            "shadow_candidate", "_resolve_shadow_binary",
            "_kill_shadow_process_group", "_shadow_transport_child",
            "_isolated_shadow_turn", "_inprocess_shadow_turn",
            "bounded_shadow_turn", "shadow_review", "ShadowAttemptResult",
            "_SHADOW_FALLBACK", "_SHADOW_TIMEOUT_SECONDS",
            "_SHADOW_LIVENESS_SECONDS", "_SHADOW_POLL_SECONDS",
            "_SHADOW_SAFE_PATH", "_POLICY_PATH",
        )
        for name in removed:
            self.assertFalse(
                hasattr(overseer_mod, name),
                f"agentos.overseer still defines {name}")

    def test_service_has_no_shadow_review_call_site(self):
        for name in (
            "_shadow_review", "_maybe_raise_shadow_promotion",
            "_shadow_promotion_settled",
        ):
            self.assertFalse(
                hasattr(MissionService, name),
                f"MissionService still defines {name}")

    def test_policy_does_not_register_shadow_enabled(self):
        self.assertNotIn("review.shadow_enabled", policy_mod.REGISTRY)

    def test_routing_policy_retires_shadow_candidate_and_names_gpt_5_6_luna(self):
        review = load_routing_policy().get("review") or {}
        self.assertNotIn("shadow_candidate", review)
        retired = review.get("retired_shadow_candidates") or []
        models = [entry.get("model") for entry in retired]
        self.assertIn("gpt-5.6-luna", models)
        # The terminal entry closes out the in-flight audition.
        self.assertEqual(retired[-1].get("model"), "gpt-5.6-luna")
        self.assertEqual(set(review), {"retired_shadow_candidates"})

    def test_bundles_is_binding_review_no_longer_calls_is_shadow_review(self):
        source = inspect.getsource(bundles_mod.is_binding_review)
        self.assertNotIn("is_shadow_review(", source)
        # is_shadow_review itself stays exported for historical reads.
        self.assertTrue(hasattr(bundles_mod, "is_shadow_review"))
        self.assertTrue(bundles_mod.is_shadow_review({"shadow": True}))
        self.assertFalse(bundles_mod.is_binding_review({"shadow": True}))
        self.assertTrue(bundles_mod.is_binding_review({"shadow": False}))
        self.assertTrue(bundles_mod.is_binding_review({}))

    def test_calibration_no_longer_imports_is_shadow_review(self):
        source = inspect.getsource(calibration_mod)
        self.assertNotIn("is_shadow_review", source)

    def test_tool_result_shadow_serialization_has_no_machinery_coupling(self):
        source = inspect.getsource(tool_result_mod)
        for symbol in ("shadow_candidate", "bounded_shadow_turn",
                       "ShadowAttemptResult", "is_shadow_review"):
            self.assertNotIn(symbol, source)


class NoNewShadowArtifactTest(NativeGraphCase):
    """A completed mission run produces no shadow Review or promotion
    Decision — the machinery that used to create them is retired."""

    def setUp(self):
        install_thread_leak_check(self)
        super().setUp()
        # A Build records its checkout by resolved path; a macOS temporary
        # directory sits behind the /var link.
        self.repo = self.root.resolve() / "repo"
        copy_repository_fixture(self.repo)

    def tearDown(self):
        close_recorders()
        super().tearDown()

    def test_completed_mission_records_no_shadow_review_or_promotion(self):
        # Guarded lane: the old shadow call site only ever fired here, so
        # this is the strongest lane to prove it fires nowhere anymore.
        guarded = patch("agentos.policy.fast_path_enabled", return_value=False)
        guarded.start()
        self.addCleanup(guarded.stop)
        # Explicit verification seam (mirrors tests/test_auto_merge.py): this
        # test exercises review authority and delivery outcomes, not real
        # sandboxed command execution.
        verification = patch(
            "agentos.runner.verify.VerificationRunner", InstantVerificationRunner,
        )
        verification.start()
        self.addCleanup(verification.stop)
        receipt_validation = patch.object(
            MissionService, "_verification_receipts_valid", return_value=True,
        )
        receipt_validation.start()
        self.addCleanup(receipt_validation.stop)
        service = self.make_service(
            oracle_transports={
                "stub": StubOracle("stub", [proposal()]),
                "reviewer": StubOracle("reviewer", [APPROVE_REVIEW]),
            },
            engines={"stub": StubEngine(GOOD_SCRIPT)},
        )
        # The native run recorder keeps a writer thread of its own until closed.
        self.addCleanup(service._native_reconcile.__self__.artifact_recorder.close)
        # Native capacity admission launches only in a checkout bound to the project.
        self.identities.bind_checkout(
            self.scope.workspace, service.registry.host, self.repo.as_posix(), self.project)
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub")
        mission_id = view["mission_id"]
        service.approve(
            mission_id=mission_id, digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        service.start_run(mission_id=mission_id)

        last = {}

        def reached():
            last["view"] = service.poll(mission_id=mission_id)
            return last["view"] if last["view"]["state"] in {
                "WAITING", "FAILED", "DRAFT_READY"} else None

        wait_until(
            reached,
            describe=lambda: (
                f"never settled; last: {last['view']['state']} "
                f"({last['view']['blocked_reason']})"))

        reviews = list(self.graph.nodes_of_type("Review", limit=1000))
        self.assertTrue(reviews, "mission produced no review at all")
        self.assertFalse(
            any(node.payload.get("shadow") for node in reviews),
            "a shadow Review was recorded though the machinery is retired")

        promotions = [
            node for node in self.graph.nodes_of_type("Decision", limit=1000)
            if node.payload.get("kind") == "shadow_reviewer_promotion"
        ]
        self.assertEqual(promotions, [])

        event_kinds = [
            node.payload.get("kind")
            for node in self.graph.nodes_of_type("Event", limit=1000)
        ]
        self.assertFalse(
            any(str(kind or "").startswith("overseer.shadow_")
                for kind in event_kinds),
            "a shadow-review Event was recorded though the call site is retired")


def _seed_historical_shadow_mission(case):
    """A pre-retirement mission: one binding Review, one shadow=true
    Review, and the overseer.shadow_reviewed Event the old call site used
    to record. Constructed directly on the graph — no live shadow call
    path exists to produce this shape anymore."""
    graph = case.graph
    mission = case.mission(
        "historical-mission", goal="historical mission",
        payload={"engine": "claude", "writable_paths": ["docs/x.md"],
                 "limits": {"max_files": 1, "max_diff_lines": 10},
                 "repository": {"slug": "btmerr/agent-os-v1"}})
    run = graph.put_node("Run", {"engine": "claude"}, {"creator": "agentos"})
    graph.put_edge(mission.id, run.id, "executed_as")
    binding = graph.put_node(
        "Review",
        {"approve": True, "blockers": [], "notes": "", "drift_reasons": [],
         "reviewer_engine": "claude", "fallback_from": None,
         "head_commit": "h" * 40},
        {"creator": "overseer"})
    graph.put_edge(run.id, binding.id, "reviewed_by")
    shadow = graph.put_node(
        "Review",
        {"shadow": True, "binding": False, "approve": False,
         "blockers": ["docs/x.md: out of scope"], "notes": "would block",
         "drift_reasons": [], "reviewer_engine": "codex",
         "reviewer_model": "gpt-5.6-luna", "head_commit": "h" * 40,
         "binding_review_id": binding.id, "binding_approve": True},
        {"creator": "overseer", "mission": mission.id})
    graph.put_edge(run.id, shadow.id, "reviewed_by")
    event = graph.put_node(
        "Event",
        {"kind": "overseer.shadow_reviewed", "approve": False,
         "reviewer_engine": "codex", "reviewer_model": "gpt-5.6-luna",
         "binding_review": binding.id, "binding_approve": True},
        {"creator": "agentos"})
    graph.put_edge(run.id, event.id, "produced")
    return mission, run, binding, shadow, event


class HistoricalShadowRenderingTest(NativeGraphCase):
    """Already-recorded shadow=true data still renders correctly wherever
    history is read, even though the machinery that created it is gone."""


    def test_evidence_pack_renders_historical_shadow_review_as_non_binding(self):
        mission, *_ = _seed_historical_shadow_mission(self)
        pack = evidence_pack(self.graph, mission.id)
        markdown = render_markdown(pack)
        self.assertIn(
            "Shadow review (NON-BINDING, decided nothing): "
            "BLOCKED by gpt-5.6-luna",
            markdown)
        self.assertIn("non-binding concern: docs/x.md: out of scope", markdown)
        # a different line from the binding delivery verdict
        self.assertIn("- Review approved:", markdown)
        self.assertNotIn("- Review BLOCKED:", markdown)

    def test_compact_evidence_pack_still_marks_the_historical_shadow_verdict(self):
        from agentos.tool_result import compact_evidence_pack

        mission, *_ = _seed_historical_shadow_mission(self)
        pack = evidence_pack(self.graph, mission.id)
        compact = compact_evidence_pack(pack)
        verdicts = compact["runs"]["items"][0]["verdicts"]
        self.assertEqual(len(verdicts), 2)
        self.assertEqual({v["shadow"] for v in verdicts}, {True, False})

    def test_build_product_timeline_labels_historical_shadow_reviewed_event(self):
        detail = {
            "mission_id": "M-1",
            "mission_ref": {"label": "Historical mission"},
            "state": "DRAFT_READY",
            "displayed_state": "DRAFT_READY",
            "repository": {"slug": "acme/app", "root": "/repos/app"},
            "updated_at": "2026-08-17T00:00:00Z",
            "events": [
                {"kind": "overseer.shadow_reviewed"},
                {"kind": "delivery.draft_pr"},
            ],
        }
        rendered = project_build_detail(detail)
        labels = [row["label"] for row in rendered["chronology"]]
        self.assertIn("Review recorded", labels)


if __name__ == "__main__":
    unittest.main()
