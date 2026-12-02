"""PR642 WP 4.2: service.py's Review-outcome consumers dispatch on the
explicit GateOutcome/CheckpointOutcome tag instead of inferring cause from
nullable-field combinations (WP 4.1 / PR #684 landed the tag itself on
GateVerdict/CheckpointVerdict; this proves service.py's consumption side).

Covers, per the approved outcome:
  - the five flipped live decision sites (checkpoint-unavailable,
    review-block-text, inspection-failed, mechanical-blocked,
    reviewer-blocked vs transport-unavailable) each dispatch on
    ``verdict.outcome``, exhaustively across every outcome tag that can
    reach them;
  - newly written Review nodes persist the outcome tag;
  - the sole remaining adapter, ``_review_outcome_tag``, reconstructs the
    exact tag for every named legacy nullable-field combination (including
    the two the audit calls invalid) without raising and without ever
    re-deriving cause anywhere else;
  - reviewer-rejection and transport-failure dispatch remain distinct, and
    mechanical-drift is never misrouted into the transport-failure branch
    (the manifest-invalid mechanical_blocked() shape -- empty drift_reasons
    -- is the regression the field-nullability check used to misclassify);
  - this module is registered as its own lane in the committed
    tests/gate_manifest.json.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos import overseer, policy as policy_mod, workflow_profiles
from agentos.oracle.transport import GRADES, ScoreResult
from agentos.overseer import (
    CheckpointOutcome, CheckpointVerdict, GateOutcome, GateVerdict,
)
from agentos.runner.worktrees import WorktreeAllocation
from agentos.service import (
    MissionService, _review_block_text, _summarize,
)
from agentos.mission_queries import _review_outcome_tag
try:
    from support import copy_repository_fixture, wait_until
except ImportError:  # imported as tests.test_review_outcome_compat by some gates
    from tests.support import copy_repository_fixture, wait_until
try:
    from test_service_loop import (
        APPROVE_REVIEW, StubEngine, StubOracle, ledgered, proposal,
    )
except ImportError:
    from tests.test_service_loop import (
        APPROVE_REVIEW, StubEngine, StubOracle, ledgered, proposal,
    )
try:
    from support_scorer import FakeGradeScorer
except ImportError:  # imported as tests.test_review_outcome_compat by some gates
    from tests.support_scorer import FakeGradeScorer
from tests.factories import NativeGraphCase


def _valid_scoring_payload(means: dict) -> dict:
    """A completed scoring payload, self-consistent under validation."""
    diff_info = {
        "diff_excerpt": "diff --git a/x b/x\n+hello\n",
        "observed_diff_chars": 26, "included_diff_chars": 26,
        "max_diff_chars": 180_000, "diff_truncated": False,
    }
    success_criteria = ["criterion one", "criterion two"]
    observations = {}
    criterion_prompts = {}
    for criterion in overseer.REVIEW_CRITERIA:
        value = means[criterion]
        distribution = {g: 0.0 for g in GRADES}
        observations[criterion] = [
            ScoreResult(
                expected_score=value, grade_distribution=distribution,
                observed_grade_mass=1.0, observed_non_grade_mass=0.0,
                omitted_mass=0.0)
            for _ in range(overseer.SCORE_CALLS_PER_CRITERION)
        ]
        criterion_prompts[criterion] = overseer._assemble_criterion_prompt(
            criterion=criterion,
            rubric_text=overseer.CRITERION_RUBRICS[criterion].text,
            diff_info=diff_info, success_criteria=success_criteria)
    return overseer._build_scoring_payload(
        review_scorer=FakeGradeScorer("T"), reviewer_engine="reviewer",
        analysis_prompt_ref={}, diff_info=diff_info,
        success_criteria=success_criteria, observations=observations,
        criterion_prompts=criterion_prompts)


class VerdictModePolicyTest(unittest.TestCase):
    """The owner's Claude-only override: review.verdict_mode=model_authored
    hands the gate review_scorer=None (the model-authored path), because
    Anthropic's API exposes no logprobs. scorer_derived stays the default
    reviewed design."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        env = mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": self._tmp.name})
        env.start()
        self.addCleanup(env.stop)
        policy_mod.reset_store()
        self.addCleanup(policy_mod.reset_store)

    def _override(self, key, value):
        # A policy write needs native graph authority; this unit only reads
        # the effective value, so it writes the override file directly.
        policy_mod.policy_path().write_text(json.dumps({"values": {key: value}}), encoding="utf-8")
        policy_mod.reset_store()

    def _service(self):
        return SimpleNamespace(review_scorer=FakeGradeScorer("T"))

    def test_default_mode_passes_the_configured_scorer(self):
        entry = policy_mod.REGISTRY["review.verdict_mode"]
        self.assertEqual(entry.default, "scorer_derived")
        scorer = MissionService._gate_review_scorer(self._service())
        self.assertIsInstance(scorer, FakeGradeScorer)

    def test_model_authored_mode_hands_the_gate_none(self):
        self._override("review.verdict_mode", "model_authored")
        self.assertIsNone(MissionService._gate_review_scorer(self._service()))

    def test_preferred_engine_auto_maps_to_none_and_named_passes_through(self):
        self.assertIsNone(
            MissionService._preferred_review_engine(SimpleNamespace()))
        self._override("review.preferred_engine", "claude")
        self.assertEqual(
            MissionService._preferred_review_engine(SimpleNamespace()),
            "claude")


# ---------------------------------------------------------------------------
# Lane registration: this module's own presence in the committed gate
# manifest, proven in-mission (PR642 WP 4.2's registration requirement).
# ---------------------------------------------------------------------------

class GateManifestRegistrationTest(unittest.TestCase):
    """A hermetic proof that this module is registered in the committed
    tests/gate_manifest.json's canonical_lanes -- the sole lane registry
    since #683 -- so tools/test_gate.py's discover-vs-map check does not
    flag it as uncalibrated."""

    def test_module_is_registered_in_canonical_lanes(self):
        manifest_path = Path(__file__).resolve().parent / "gate_manifest.json"
        manifest = json.loads(manifest_path.read_text())
        flat = {
            module for lane in manifest["canonical_lanes"] for module in lane
        }
        self.assertIn("test_review_outcome_compat", flat)


# ---------------------------------------------------------------------------
# The adapter: _review_outcome_tag
# ---------------------------------------------------------------------------

class AdapterNewShapePayloadsTest(unittest.TestCase):
    """A payload already carrying ``outcome`` is read back verbatim --
    every GateOutcome/CheckpointOutcome member round-trips unchanged."""

    def test_gate_outcomes_read_verbatim(self):
        for outcome in GateOutcome:
            with self.subTest(outcome=outcome):
                self.assertIs(
                    _review_outcome_tag({"outcome": outcome.value}), outcome)

    def test_checkpoint_outcomes_read_verbatim(self):
        for outcome in CheckpointOutcome:
            with self.subTest(outcome=outcome):
                self.assertIs(_review_outcome_tag(
                    {"checkpoint": True, "outcome": outcome.value}), outcome)


class AdapterLegacyShapePayloadsTest(unittest.TestCase):
    """Payloads written before this change lack ``outcome`` entirely. The
    adapter infers the equivalent tag from the exact nullable-field
    combination every named legacy shape used to be decided by."""

    def test_approved(self):
        payload = {
            "approve": True, "blockers": [], "drift_reasons": [],
            "reviewer_engine": "codex", "inspection_failure": None,
        }
        self.assertIs(_review_outcome_tag(payload), GateOutcome.APPROVED)

    def test_reviewer_blocked(self):
        payload = {
            "approve": False, "blockers": ["not aligned with the mission"],
            "drift_reasons": [], "reviewer_engine": "codex",
            "inspection_failure": None,
        }
        self.assertIs(
            _review_outcome_tag(payload), GateOutcome.REVIEWER_BLOCKED)

    def test_mechanical_blocked(self):
        payload = {
            "approve": False, "blockers": [],
            "drift_reasons": ["writable_paths violated: docs/x.md"],
            "reviewer_engine": None, "inspection_failure": None,
        }
        self.assertIs(
            _review_outcome_tag(payload), GateOutcome.MECHANICAL_BLOCKED)

    def test_inspection_failed(self):
        payload = {
            "approve": False, "blockers": ["diff.command_failed"],
            "drift_reasons": [], "reviewer_engine": None,
            "inspection_failure": {"code": "diff.command_failed"},
        }
        self.assertIs(
            _review_outcome_tag(payload), GateOutcome.INSPECTION_FAILED)

    def test_transport_unavailable(self):
        payload = {
            "approve": False, "blockers": ["no reviewer transport reached"],
            "drift_reasons": [], "reviewer_engine": None,
            "inspection_failure": None,
        }
        self.assertIs(
            _review_outcome_tag(payload), GateOutcome.TRANSPORT_UNAVAILABLE)

    def test_checkpoint_completed(self):
        payload = {
            "checkpoint": True, "reviewer_engine": "codex", "on_track": True,
        }
        self.assertIs(
            _review_outcome_tag(payload), CheckpointOutcome.COMPLETED)

    def test_checkpoint_unavailable(self):
        payload = {
            "checkpoint": True, "reviewer_engine": None, "on_track": True,
        }
        self.assertIs(
            _review_outcome_tag(payload), CheckpointOutcome.UNAVAILABLE)

    def test_approved_with_inspection_failure_never_resolves_to_approved(self):
        # The audit names approved-with-inspection-failure an invalid
        # combination. No legacy payload should have been able to reach
        # this shape, but the adapter must still resolve it deterministically
        # rather than reporting the contradictory "approved" reading.
        payload = {
            "approve": True, "blockers": [], "drift_reasons": [],
            "reviewer_engine": "codex",
            "inspection_failure": {"code": "diff.command_failed"},
        }
        self.assertIs(
            _review_outcome_tag(payload), GateOutcome.INSPECTION_FAILED)

    def test_unavailable_reviewer_with_reviewed_criteria_stays_transport_unavailable(self):
        # The audit's other invalid combination: reviewed_criteria implies a
        # reviewer actually ran, contradicting reviewer_engine=None. The
        # adapter never consults reviewed_criteria, so this resolves the
        # same deterministic way a clean transport_unavailable payload does.
        payload = {
            "approve": False, "blockers": ["no reviewer transport reached"],
            "drift_reasons": [], "reviewer_engine": None,
            "inspection_failure": None,
            "reviewed_criteria": ["a criterion no reviewer could have checked"],
        }
        self.assertIs(
            _review_outcome_tag(payload), GateOutcome.TRANSPORT_UNAVAILABLE)

    def test_every_field_combination_is_deterministic_and_always_a_gate_outcome(self):
        for approve in (True, False):
            for reviewer_engine in ("codex", None):
                for drift in ([], ["writable_paths violated"]):
                    for inspection in (None, {"code": "diff.command_failed"}):
                        payload = {
                            "approve": approve, "blockers": [],
                            "drift_reasons": drift,
                            "reviewer_engine": reviewer_engine,
                            "inspection_failure": inspection,
                        }
                        with self.subTest(payload=payload):
                            first = _review_outcome_tag(payload)
                            second = _review_outcome_tag(payload)
                            self.assertIs(first, second)
                            self.assertIsInstance(first, GateOutcome)


class PersistedPayloadReaderRoutingTest(NativeGraphCase):
    """The two identified persisted-payload readers (_review_story_item's
    binding-review text and _summarize's feed line) route through the
    adapter instead of reading ``approve`` directly."""

    def _review(self, payload):
        return self.graph.put_node("Review", payload, {"creator": "test"})

    def test_review_story_item_reads_new_shape_approved_tag(self):
        from agentos.mission_queries import _review_story_item
        review = self._review({
            "approve": True, "reviewer_engine": "codex",
            "outcome": "approved",
        })
        item = _review_story_item(review, None, {}, None)
        self.assertIn("approved", item["text"])

    def test_review_story_item_infers_legacy_mechanical_blocked_as_blocked(self):
        from agentos.mission_queries import _review_story_item
        review = self._review({
            "approve": False, "reviewer_engine": None,
            "drift_reasons": ["writable_paths violated"],
        })
        item = _review_story_item(review, None, {}, None)
        self.assertIn("blocked", item["text"])

    def test_summarize_reads_new_shape_approved_tag(self):
        review = self._review({
            "approve": True, "reviewer_engine": "codex",
            "outcome": "approved",
        })
        self.assertIn("approved", _summarize(review))

    def test_summarize_infers_legacy_transport_unavailable_as_blocked(self):
        review = self._review({
            "approve": False, "reviewer_engine": None, "drift_reasons": [],
        })
        self.assertIn("blocked", _summarize(review))


# ---------------------------------------------------------------------------
# _review_block_text: dispatches on outcome, not drift_reasons truthiness
# ---------------------------------------------------------------------------

class ReviewBlockTextDispatchTest(unittest.TestCase):
    def test_mechanical_blocked_with_drift_reasons_shows_mechanical_section(self):
        verdict = GateVerdict.mechanical_blocked(
            notes="mechanical drift check failed",
            drift_reasons=["writable_paths violated: docs/x.md"])
        text = _review_block_text(verdict)
        self.assertIn("Mechanical bound violations:", text)
        self.assertIn("writable_paths violated", text)
        self.assertNotIn("Reviewer blockers (verbatim):", text)

    def test_mechanical_blocked_manifest_invalid_shape_omits_empty_header(self):
        # gate()'s manifest-invalid mechanical_blocked() carries its message
        # in blockers with empty drift_reasons; dispatching purely on the
        # outcome tag must not print an empty "Mechanical bound violations:"
        # section for it.
        verdict = GateVerdict.mechanical_blocked(
            blockers=["service-provided manifest is invalid"],
            notes="service-provided manifest is invalid")
        text = _review_block_text(verdict)
        self.assertNotIn("Mechanical bound violations:", text)
        self.assertIn("Reviewer blockers (verbatim):", text)
        self.assertIn("service-provided manifest is invalid", text)

    def test_reviewer_blocked_never_shows_mechanical_section(self):
        verdict = GateVerdict.reviewer_blocked(
            blockers=["not aligned with the mission"], notes="off mission",
            reviewer_engine="reviewer", fallback_from=[])
        text = _review_block_text(verdict)
        self.assertNotIn("Mechanical bound violations:", text)
        self.assertIn("Reviewer blockers (verbatim):", text)
        self.assertIn("not aligned with the mission", text)


# ---------------------------------------------------------------------------
# _checkpoint_review: dispatches on CheckpointOutcome, not reviewer_engine
# ---------------------------------------------------------------------------

class CheckpointOutcomeDispatchTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        root = self.root
        self.run = self.graph.put_node(
            "Run", {"run_dir": str(root / "run")}, {"creator": "test"})
        self.allocation = WorktreeAllocation(
            run_id=self.run.id, repository_root=str(root / "repo"),
            base_commit="a" * 40, branch_name="agentos/test",
            worktree_path=str(root / "repo"), created_at="now",
        )
        self.payload = {"engine": "stub", "limits": {"max_diff_lines": 200}}

    def _service(self):
        return SimpleNamespace(
            graph=self.graph,
            _completed_checkpoints=mock.Mock(return_value=set()),
            _checkpoint_trajectory_score=mock.Mock(),
            _record_inspection_failure=mock.Mock(),
            _event=mock.Mock(),
            _set_blocked=mock.Mock(),
            _open_drift_decision=mock.Mock(return_value=False),
            _review_transports=mock.Mock(return_value=[]),
            _preferred_review_engine=mock.Mock(return_value=None),
            # The review call needs the mission's pinned lane (2026-09-30:
            # an undefined ``lane`` here escaped this fixture because the
            # name was only read with mid-run reviews ON).
            _recorded_lane=mock.Mock(
                return_value=workflow_profiles.lane("fast", source="test")),
            notifier=SimpleNamespace(notify=mock.Mock()),
            # A native graph captures the review prompt; the review call
            # itself is mocked, so the capture is a placeholder.
            _prompt_capture_factory=mock.Mock(return_value=None),
        )

    def _manager(self):
        live_diff = SimpleNamespace(
            diff_text="diff --git a/x b/x", line_delta=200,
            stats=lambda: {
                "files": ["src/x"], "lines_added": 200, "lines_removed": 0},
        )
        return SimpleNamespace(
            observe_head=mock.Mock(return_value=self.allocation.base_commit),
            observe_live_diff=mock.Mock(return_value=live_diff),
        )

    def _reviews(self):
        return [n for _, n in self.graph.neighbors(
            self.run.id, edge_type="reviewed_by", direction="out")]

    def test_unavailable_outcome_writes_no_review_node(self):
        verdict = CheckpointVerdict.unavailable(notes="no reviewer configured")
        service = self._service()
        with mock.patch("agentos.service.overseer_mod.checkpoint_review",
                         return_value=verdict), \
                mock.patch.object(policy_mod, "get_bool", return_value=True):
            MissionService._checkpoint_review(
                service, "mission-1", self.run, self.allocation,
                self._manager(), self.payload)
        self.assertEqual(self._reviews(), [])
        service._event.assert_called_once()
        self.assertEqual(
            service._event.call_args.args[1], "overseer.checkpoint_incomplete")

    def test_completed_outcome_persists_review_node_with_outcome_tag(self):
        verdict = CheckpointVerdict.completed(
            on_track=True, concerns=[], notes="looks fine",
            reviewer_engine="reviewer", fallback_from=[],
            prompt_ref={"template": "checkpoint", "digest": "d" * 8})
        service = self._service()
        with mock.patch("agentos.service.overseer_mod.checkpoint_review",
                         return_value=verdict), \
                mock.patch.object(policy_mod, "get_bool", return_value=True):
            MissionService._checkpoint_review(
                service, "mission-1", self.run, self.allocation,
                self._manager(), self.payload)
        reviews = self._reviews()
        self.assertEqual(1, len(reviews))
        self.assertEqual("completed", reviews[0].payload["outcome"])
        self.assertIs(
            _review_outcome_tag(reviews[0].payload), CheckpointOutcome.COMPLETED)


# ---------------------------------------------------------------------------
# The delivery gate: exhaustive tag-to-branch mapping through the real
# MissionService pipeline, overseer_mod.gate mocked at the seam
# tests/test_mission_envelopes.py's CriteriaCoverageServicePipelineTests
# already uses.
# ---------------------------------------------------------------------------

class GateOutcomeDispatchTests(NativeGraphCase):
    SCRIPT = ledgered(
        "mkdir -p src && echo hello > src/out.txt && git add -A && "
        "git -c user.name=t -c user.email=t@t commit -qm greeting"
    )

    def setUp(self):
        from agentos.engine_health import record_planning_schema_event

        super().setUp()
        self.guarded_lane = mock.patch.object(
            policy_mod, "fast_path_enabled", return_value=False)
        self.guarded_lane.start()
        self.addCleanup(self.guarded_lane.stop)
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link.
        self.repo = self.root.resolve() / "repo"
        copy_repository_fixture(self.repo)
        record_planning_schema_event(self.graph, "stub", passed=True)

    def _service(self):
        planned = proposal(
            writable=("src",),
            verify=[["/usr/bin/grep", "-q", "hello", "src/out.txt"]],
        )
        reviewer = StubOracle("reviewer", [APPROVE_REVIEW])
        service = self.make_service(
            oracle_transports={"stub": StubOracle("stub", [planned]),
                               "reviewer": reviewer},
            engines={"stub": StubEngine(self.SCRIPT)},
        )
        self.identities.bind_checkout(
            self.scope.workspace, service.registry.host, self.repo.as_posix(), self.project)
        service._verification_receipts_valid = mock.Mock(return_value=True)
        return service

    def _wait(self, service, mission_id):
        states = {"WAITING", "FAILED", "RECOVERY_REQUIRED", "DRAFT_READY"}
        last = {}

        def reached():
            last["view"] = service.poll(mission_id=mission_id)
            return last["view"] if last["view"]["state"] in states else None

        return wait_until(
            reached,
            describe=lambda: f"never reached {states}; last={last.get('view')}")

    def _run_with_verdict(self, verdict):
        service = self._service()
        view = service.new_idea(
            idea_text="add greeting", repo_root=self.repo.as_posix(),
            engine="stub")
        service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        observation = mock.Mock(ok=True)
        observation.to_dict.return_value = {
            "argv": ["/usr/bin/grep", "-q", "hello", "src/out.txt"],
            "exit_code": 0, "timed_out": False,
            "stdout_tail": "", "stderr_tail": "",
        }
        observe_spy = mock.Mock(wraps=service._observe)
        service._observe = observe_spy
        with mock.patch("agentos.runner.verify.VerificationRunner") as verifier, \
                mock.patch(
                    "agentos.service.overseer_mod.gate", return_value=verdict):
            verifier.return_value.run.return_value = observation
            service.start_run(mission_id=view["mission_id"])
            final = self._wait(service, view["mission_id"])
        return service, final, observe_spy

    @staticmethod
    def _reviews(service, run_id):
        return [n for _, n in service.graph.neighbors(
            run_id, edge_type="reviewed_by", direction="out")]

    @staticmethod
    def _failed_triggers(observe_spy):
        return [
            call.kwargs.get("trigger") for call in observe_spy.call_args_list
            if len(call.args) > 1 and call.args[1] == "FAILED"
        ]

    def test_approved_persists_outcome_tag_and_proceeds_to_delivery(self):
        verdict = GateVerdict.approved(
            notes="matches mission", reviewer_engine="reviewer",
            fallback_from=[])
        service, final, _ = self._run_with_verdict(verdict)
        self.assertEqual("WAITING", final["state"])
        reviews = self._reviews(service, final["run_id"])
        self.assertEqual(1, len(reviews))
        self.assertEqual("approved", reviews[0].payload["outcome"])
        self.assertIsNone(reviews[0].payload["scoring"])
        self.assertEqual(reviews[0].payload["analysis"], "")
        self.assertEqual(reviews[0].payload["findings"], [])
        # The review-evidence.v1 record rides on every persisted verdict.
        self.assertIn("evidence", reviews[0].payload)

    def test_approved_and_reviewer_blocked_persist_the_complete_scoring_payload(self):
        passing = {c: 0.9 for c in overseer.REVIEW_CRITERIA}
        failing = dict(passing, error_handling=0.1)
        cases = {
            "approved": (GateVerdict.approved(
                notes="matches mission", reviewer_engine="reviewer",
                fallback_from=[], analysis="a thorough writeup",
                findings=["a minor nit"], scoring=_valid_scoring_payload(passing)
            ), "a minor nit"),
            "reviewer_blocked": (GateVerdict.reviewer_blocked(
                blockers=["score_threshold.error_handling"], notes="off mission",
                reviewer_engine="reviewer", fallback_from=[],
                analysis="analysis text", findings=["a real defect"],
                scoring=_valid_scoring_payload(failing)
            ), "a real defect"),
        }
        for outcome, (verdict, finding) in cases.items():
            with self.subTest(outcome=outcome):
                service, final, _ = self._run_with_verdict(verdict)
                reviews = self._reviews(service, final["run_id"])
                self.assertEqual(outcome, reviews[0].payload["outcome"])
                self.assertEqual(reviews[0].payload["scoring"], verdict.scoring)
                self.assertEqual(reviews[0].payload["findings"], [finding])

    def test_mechanical_blocked_persists_no_scoring_payload(self):
        verdict = GateVerdict.mechanical_blocked(
            blockers=["service-provided manifest is invalid"],
            notes="service-provided manifest is invalid")
        service, final, _ = self._run_with_verdict(verdict)
        reviews = self._reviews(service, final["run_id"])
        self.assertIsNone(reviews[0].payload["scoring"])

    def test_reviewer_blocked_fails_via_overseer_blocked_trigger(self):
        verdict = GateVerdict.reviewer_blocked(
            blockers=["not aligned with the mission"], notes="off mission",
            reviewer_engine="reviewer", fallback_from=[])
        service, final, observe_spy = self._run_with_verdict(verdict)
        self.assertEqual("FAILED", final["state"])
        reviews = self._reviews(service, final["run_id"])
        self.assertEqual(1, len(reviews))
        self.assertEqual("reviewer_blocked", reviews[0].payload["outcome"])
        triggers = self._failed_triggers(observe_spy)
        self.assertIn("overseer_blocked", triggers)
        self.assertNotIn("review_infra_fail", triggers)

    def test_mechanical_blocked_fails_via_overseer_blocked_not_infra_fail(self):
        # Regression proof: gate()'s manifest-invalid mechanical_blocked()
        # carries empty drift_reasons. The pre-flip field check
        # (reviewer_engine is None and not drift_reasons) misclassified
        # this exact shape as the infra-unfixable transport-failure branch.
        verdict = GateVerdict.mechanical_blocked(
            blockers=["service-provided manifest is invalid"],
            notes="service-provided manifest is invalid")
        service, final, observe_spy = self._run_with_verdict(verdict)
        self.assertEqual("FAILED", final["state"])
        reviews = self._reviews(service, final["run_id"])
        self.assertEqual(1, len(reviews))
        self.assertEqual("mechanical_blocked", reviews[0].payload["outcome"])
        triggers = self._failed_triggers(observe_spy)
        self.assertIn("overseer_blocked", triggers)
        self.assertNotIn("review_infra_fail", triggers)

    def test_transport_unavailable_fails_via_review_infra_fail_not_overseer_blocked(self):
        verdict = GateVerdict.transport_unavailable(
            blockers=["no reviewer transport reached"], notes="",
            fallback_from=[])
        service, final, observe_spy = self._run_with_verdict(verdict)
        self.assertEqual("FAILED", final["state"])
        reviews = self._reviews(service, final["run_id"])
        self.assertEqual(1, len(reviews))
        self.assertEqual("transport_unavailable", reviews[0].payload["outcome"])
        triggers = self._failed_triggers(observe_spy)
        self.assertIn("review_infra_fail", triggers)
        self.assertNotIn("overseer_blocked", triggers)

    def test_inspection_failed_fails_via_review_infra_fail_and_writes_no_review_node(self):
        verdict = GateVerdict.inspection_failed(
            blockers=["git could not observe the candidate"], notes="",
            inspection_failure={
                "code": "diff.command_failed", "operation": "review.diff",
                "stage": "review_admission", "detail": "boom",
                "remediation": "repair Git",
            })
        service, final, observe_spy = self._run_with_verdict(verdict)
        self.assertEqual("FAILED", final["state"])
        self.assertEqual([], self._reviews(service, final["run_id"]))
        triggers = self._failed_triggers(observe_spy)
        self.assertIn("review_infra_fail", triggers)
        self.assertNotIn("overseer_blocked", triggers)


if __name__ == "__main__":
    unittest.main()
