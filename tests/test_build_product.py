import json
import pathlib
import re
import subprocess
import unittest
from unittest import mock

from agentos import policy as policy_mod
from agentos.build_product import (
    BUILDING,
    COULD_NOT_FINISH,
    FINISHED,
    NEEDS_YOU,
    PRODUCT_STATES,
    READY_TO_REVIEW,
    STOPPED,
    _fast_path_skip_metadata,
    fold_build_lineage,
    product_state,
    project_build_detail,
    project_build_summary,
)
from agentos.product_copy import build_message
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support import copy_repository_fixture, wait_until
from tests.test_service_loop import (
    APPROVE_REVIEW, GOOD_SCRIPT, StubEngine, StubOracle, proposal,
)


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def mission(state, **extra):
    return {
        "mission_id": "M-1",
        "mission_ref": {"label": "Ship the Work product"},
        "state": state,
        "displayed_state": state,
        "repository": {"slug": "acme/app", "root": "/repos/app"},
        "updated_at": "2026-07-26T12:00:00Z",
        **extra,
    }


class BuildProductProjectionTest(unittest.TestCase):
    def test_approval_card_names_complete_binding_specification(self):
        source = (
            pathlib.Path(__file__).parents[1]
            / "agentos" / "web" / "work-builds.js"
        ).read_text()
        labels = (
            "Outcome",
            "Included scope",
            "Excluded scope",
            "Success criteria",
            "Writable paths",
            "Checks that must pass",
            "Network access",
            "Expected duration",
            "Maximum files",
            "Maximum diff lines",
            "Mission digest",
            "Approval digest",
            "Planned base commit",
        )
        positions = [source.index(label) for label in labels]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("watchdog only in Fast and Guarded", source)
        self.assertIn("hard deadline in High Assurance v2", source)

    def test_mapping_is_total_for_canonical_states(self):
        expected = {
            "SPEC_READY": BUILDING,
            "APPROVED": BUILDING,
            "RUNNING": BUILDING,
            "VERIFYING": BUILDING,
            "REVIEWING": BUILDING,
            "WAITING": BUILDING,
            "DRAFT_READY": READY_TO_REVIEW,
            "FAILED": COULD_NOT_FINISH,
            "RECOVERY_REQUIRED": COULD_NOT_FINISH,
            "CANCELLED": STOPPED,
        }
        self.assertEqual(
            {state: product_state(mission(state)) for state in expected},
            expected,
        )
        self.assertEqual(set(expected.values()) | {NEEDS_YOU, FINISHED},
                         set(PRODUCT_STATES))

    def test_open_decision_is_the_only_needs_you_signal(self):
        decision = {"decision_id": "D-1", "mission_id": "M-1"}
        self.assertEqual(
            product_state(mission("WAITING"), open_decision=decision),
            NEEDS_YOU,
        )
        self.assertEqual(product_state(mission("WAITING")), BUILDING)

    def test_completion_receipts_outrank_raw_cancelled_state(self):
        self.assertEqual(
            product_state(mission(
                "CANCELLED", displayed_state="MERGED", merged=True)),
            FINISHED,
        )
        self.assertEqual(
            product_state(mission(
                "CANCELLED", displayed_state="SUPERSEDED")),
            STOPPED,
        )

    def test_summary_uses_product_language(self):
        summary = project_build_summary(mission(
            "DRAFT_READY", blocked_reason="raw implementation detail"))
        self.assertEqual(summary["id"], "M-1")
        self.assertEqual(summary["title"], "Ship the Work product")
        self.assertEqual(summary["state"], READY_TO_REVIEW)
        self.assertNotIn("DRAFT_READY", str(summary))
        closed = project_build_summary(mission(
            "CANCELLED", closed_without_merge=True))
        self.assertEqual(
            closed["state_detail"],
            "The delivered pull request was closed without merging.",
        )

    def test_already_satisfied_finished_copy_does_not_claim_a_merge(self):
        summary = project_build_summary(mission(
            "ALREADY_SATISFIED", displayed_state="MERGED"))
        self.assertEqual(summary["state"], FINISHED)
        self.assertEqual(
            summary["state_detail"],
            "Agent OS verified that the requested outcome already held.",
        )

    def test_detail_keeps_proof_and_discloses_operator_state(self):
        detail = project_build_detail({
            **mission("VERIFYING"),
            "mission": {"goal": "Ship the Work product", "engine": "codex"},
            "mission_digest": "sha256:abc",
            "candidate_head": "abc123",
            "events": [{"kind": "workflow.transition"}],
            "evidence": {"passed": True},
            "review": {"verdict": "approved"},
            "pull_request_url": "https://example.test/pr/1",
        })
        self.assertEqual(detail["state"], BUILDING)
        self.assertEqual(detail["proof"]["candidate_revision"], "abc123")
        self.assertEqual(detail["proof"]["verification"], {"passed": True})
        self.assertEqual(detail["operator"]["raw_state"], "VERIFYING")

    def test_execution_controls_are_projected_for_every_consumer(self):
        detail = project_build_detail({
            **mission("RUNNING"),
            "mission": {"goal": "Ship safely", "engine": "codex"},
            "execution_admission": {
                "enforced": True,
                "controls": [
                    {"key": "write_containment", "label": "Write containment",
                     "status": "passed", "required": True,
                     "reason": "Seatbelt profile inspected."},
                    {"key": "read_containment", "label": "Read containment",
                     "status": "unavailable", "required": False,
                     "reason": "Reads remain ambient."},
                    {"key": "credential_isolation",
                     "label": "Credential isolation",
                     "status": "unavailable", "required": False,
                     "reason": "Pipe transport is protected; provider exposure remains."},
                ],
            },
        })
        stage = next(item for item in detail["proof_spine"]
                     if item["key"] == "execution_controls")
        self.assertEqual(stage["status"], "confirmed")
        self.assertEqual(
            stage["summary"],
            "1 of 1 required launch controls passed. Write containment: "
            "passed; Read containment: unavailable; Credential isolation: "
            "unavailable",
        )
        self.assertEqual(
            [item["status"] for item in stage["controls"]],
            ["passed", "unavailable", "unavailable"],
        )

    def test_merged_detail_does_not_leak_cancelled_recovery_or_duplicate_gaps(self):
        detail = project_build_detail({
            **mission("CANCELLED", displayed_state="MERGED", merged=True),
            "mission": {"goal": "Ship the Work product", "engine": "codex"},
            "evidence": {"passed": True},
            "review": {"approve": True, "reviewer_engine": "claude"},
            "pull_request_url": "https://example.test/pr/1",
            "blocked_reason": "stale internal cancellation detail",
            "recovery_hint": {
                "recommended_action": "retry_pipeline",
                "reason": "Cancelled missions are final; corrections require "
                          "a superseding mission.",
            },
            "outcome_receipt": {
                "claims": {
                    "verified": {"status": "confirmed"},
                    "independently_reviewed": {"status": "confirmed"},
                    "pull_request": {"status": "confirmed"},
                    "merged": {"status": "confirmed"},
                    "deployed": {"status": "not_recorded"},
                },
                "residual_risk": ["deployed"],
                "unresolved_work": [],
            },
        })
        stages = {stage["key"]: stage for stage in detail["proof_spine"]}
        self.assertEqual(detail["state"], FINISHED)
        self.assertEqual(
            detail["state_detail"], "The result is recorded as merged.")
        self.assertEqual(stages["verification"]["status"], "confirmed")
        self.assertEqual(stages["deploy"]["status"], "not_recorded")
        self.assertEqual(stages["unresolved_risk"]["status"], "not_recorded")
        self.assertEqual(stages["unresolved_risk"]["residual_risk"], [])
        self.assertEqual(
            stages["unresolved_risk"]["missing_evidence"], ["deploy"])
        self.assertEqual(detail["recovery"], {
            "reason": None, "hint": None, "explanation": None})

    def test_closed_result_is_a_settled_stop_without_stale_recovery(self):
        closed_copy = (
            "The delivered pull request was closed without merging."
        )
        detail = project_build_detail({
            **mission("CANCELLED"),
            "mission": {"goal": "Ship the Work product", "engine": "codex"},
            "events": [{
                "kind": "workflow.transition",
                "prior_state": "DRAFT_READY",
                "state": "CANCELLED",
                "trigger": "delivery_closed",
                "at": "2026-07-27T02:00:00Z",
            }],
            "pull_request_url": "https://example.test/pr/1",
            "blocked_reason": "stale internal cancellation detail",
            "recovery_hint": {
                "recommended_action": "retry_pipeline",
                "reason": "stale recovery guidance",
            },
            "outcome_receipt": {
                "overall": "stopped",
                "claims": {
                    "verified": {"status": "not_recorded"},
                    "independently_reviewed": {"status": "not_recorded"},
                    "pull_request": {"status": "confirmed"},
                    "merged": {"status": "not_applicable"},
                    "deployed": {"status": "not_applicable"},
                },
                "residual_risk": [],
                "unresolved_work": [],
            },
        })

        stages = {stage["key"]: stage for stage in detail["proof_spine"]}
        self.assertEqual(detail["state"], STOPPED)
        self.assertEqual(detail["state_detail"], closed_copy)
        self.assertIn(
            {
                "at": "2026-07-27T02:00:00Z",
                "label": "Result closed",
                "detail": closed_copy,
            },
            detail["chronology"],
        )
        self.assertEqual(stages["merge"]["status"], "not_applicable")
        self.assertEqual(stages["deploy"]["status"], "not_applicable")
        self.assertNotIn(
            "merge", stages["unresolved_risk"]["missing_evidence"])
        self.assertNotIn(
            "deploy", stages["unresolved_risk"]["missing_evidence"])
        self.assertNotIn(
            "stale internal cancellation detail", str(detail["proof_spine"]))
        self.assertNotIn("stale recovery guidance", str(detail["proof_spine"]))
        self.assertEqual(detail["recovery"], {
            "reason": None, "hint": None, "explanation": None})

    def test_fast_path_skips_do_not_claim_checks_passed(self):
        detail = project_build_detail({
            **mission("CANCELLED", displayed_state="MERGED", merged=True),
            "mission": {"goal": "Ship the Work product", "engine": "codex"},
            "events": [{
                "kind": "workflow.fast_path",
                "verification": "skipped",
                "review": "skipped",
                "head_commit": "fast-path-head",
            }, {
                "kind": "delivery.merge_observed",
            }],
            "evidence": {"passed": True, "commands": 0},
            "pull_request_url": "https://example.test/pr/1",
            "outcome_receipt": {
                "claims": {
                    "verified": {"status": "not_recorded"},
                    "independently_reviewed": {"status": "not_recorded"},
                    "pull_request": {"status": "confirmed"},
                    "merged": {"status": "confirmed"},
                    "deployed": {"status": "not_recorded"},
                },
                "residual_risk": ["verified", "independently reviewed",
                                  "deployed"],
                "unresolved_work": [],
            },
        })

        stages = {stage["key"]: stage for stage in detail["proof_spine"]}
        self.assertEqual(stages["verification"]["status"], "not_recorded")
        self.assertEqual(
            stages["verification"]["summary"], "Verification was skipped.")
        self.assertEqual(
            stages["independent_review"]["summary"],
            "Independent review was skipped.")
        self.assertEqual(detail["proof"]["candidate_revision"], "fast-path-head")
        self.assertEqual(detail["proof"]["verification"], {
            "passed": None,
            "commands": 0,
            "skipped": {
                "verification": True,
                "review": True,
                "reason": "workflow.mode=fast",
            },
        })
        self.assertNotIn("Checks passed.", str(detail["proof_spine"]))
        self.assertIn(
            {"at": None, "label": "Result merged",
             "detail": "The delivered result was merged."},
            detail["chronology"],
        )
        self.assertNotIn("reviewed result", str(detail["chronology"]))

    def test_current_fast_path_evidence_keeps_head_but_not_pass_claim(self):
        detail = project_build_detail({
            **mission("DRAFT_READY"),
            "mission": {"goal": "Ship the Work product", "engine": "codex"},
            "evidence": {
                "passed": True,
                "commands": 0,
                "head_commit": "current-fast-head",
                "skipped": {
                    "verification": True,
                    "review": True,
                    "reason": "workflow.mode=fast",
                },
            },
            "pull_request_url": "https://example.test/pull/fast",
            "outcome_receipt": {
                "claims": {
                    "verified": {"status": "not_recorded"},
                    "independently_reviewed": {"status": "not_recorded"},
                    "pull_request": {"status": "confirmed"},
                    "merged": {"status": "not_recorded"},
                    "deployed": {"status": "not_recorded"},
                },
                "unresolved_work": [],
                "residual_risk": [],
            },
        })

        self.assertEqual(
            detail["proof"]["candidate_revision"], "current-fast-head")
        self.assertEqual(detail["proof"]["verification"]["passed"], None)
        self.assertEqual(detail["proof"]["verification"]["commands"], 0)
        self.assertEqual(
            detail["proof"]["verification"]["skipped"]["verification"], True)
        stages = {stage["key"]: stage for stage in detail["proof_spine"]}
        self.assertEqual(stages["verification"]["status"], "not_recorded")
        self.assertEqual(
            stages["verification"]["summary"], "Verification was skipped.")
        self.assertEqual(
            detail["state_detail"],
            "A delivered change is ready to review.",
        )
        self.assertEqual(detail["result_action"], {
            "kind": "open_delivered_change",
            "label": "Open delivered change",
            "url": "https://example.test/pull/fast",
        })

    def test_legacy_real_verification_remains_confirmed_without_skip_signal(self):
        verification = {
            "passed": True,
            "commands": 1,
            "head_commit": "verified-head",
        }
        detail = project_build_detail({
            **mission("DRAFT_READY"),
            "mission": {"goal": "Ship the Work product", "engine": "codex"},
            "evidence": verification,
            "review": {
                "approve": True,
                "head_commit": "reviewed-head",
                "reviewer_engine": "claude",
            },
        })

        self.assertEqual(detail["proof"]["verification"], verification)
        self.assertEqual(
            detail["proof"]["candidate_revision"], "reviewed-head")
        stages = {stage["key"]: stage for stage in detail["proof_spine"]}
        self.assertEqual(stages["verification"]["status"], "confirmed")
        self.assertEqual(stages["verification"]["summary"], "Checks passed.")
        self.assertEqual(stages["independent_review"]["status"], "confirmed")

    def test_candidate_revision_uses_recorded_priority_and_newest_event(self):
        common = {
            **mission("DRAFT_READY"),
            "mission": {"goal": "Ship the Work product", "engine": "codex"},
            "events": [
                {"kind": "harness.committed", "head": "committed-head"},
                {"kind": "manifest.observed", "head_commit": "manifest-head"},
                {"kind": "workflow.fast_path", "head_commit": "event-head"},
            ],
        }
        cases = (
            ("explicit", {
                **common,
                "candidate_head": "explicit-head",
                "review": {"head_commit": "review-head"},
                "evidence": {"head_commit": "evidence-head"},
            }, "explicit-head"),
            ("review", {
                **common,
                "review": {"head_commit": "review-head"},
                "evidence": {"head_commit": "evidence-head"},
            }, "review-head"),
            ("evidence", {
                **common,
                "evidence": {"head_commit": "evidence-head"},
            }, "evidence-head"),
            ("newest trusted event", common, "event-head"),
        )
        for label, record, expected in cases:
            with self.subTest(label=label):
                detail = project_build_detail(record)
                self.assertEqual(
                    detail["proof"]["candidate_revision"], expected)

    def test_detail_projects_bound_repository_work_and_approval_proof(self):
        detail = project_build_detail({
            **mission("SPEC_READY"),
            "conversation_id": "C-1",
            "repository": {},
            "mission": {
                "goal": "Ship it",
                "repository": {
                    "slug": "acme/authoritative",
                    "root": "/repos/authoritative",
                    "base_commit": "base123",
                },
                "work_binding": {"work_id": "idea-W-1"},
            },
            "mission_digest": "sha256:bound",
        })
        self.assertEqual(detail["repository"]["slug"], "acme/authoritative")
        self.assertEqual(detail["source_work"]["id"], "idea-W-1")
        self.assertEqual(detail["proof"]["mission_digest"], "sha256:bound")
        self.assertEqual(detail["proof"]["base_commit"], "base123")
        self.assertEqual(detail["planning_conversation_id"], "C-1")

    def test_structured_recovery_is_human_readable(self):
        detail = project_build_detail({
            **mission("FAILED"),
            "blocked_reason": {"code": "run.dispatch_failed",
                               "detail": "Execution could not start."},
            "recovery_hint": {"message": "Try starting the Build again."},
        })
        self.assertEqual(
            detail["recovery"],
            {"reason": "Execution could not start.",
             "hint": "Try starting the Build again.",
             "explanation": detail["recovery"]["explanation"]},
        )
        self.assertEqual(
            detail["recovery"]["explanation"]["diagnostic"]["code"],
            "run.dispatch_failed")
        self.assertNotIn("[object Object]", str(detail))

    def test_approved_build_projects_reload_safe_start_state(self):
        ready = project_build_detail({
            **mission("APPROVED"),
            "admission": {"status": "immediate"},
        })
        self.assertTrue(ready["start_ready"])
        self.assertFalse(ready["start_waiting"])
        self.assertEqual(
            ready["state_detail"],
            "Approval is recorded. This Build is ready to start.",
        )

        waiting = project_build_detail({
            **mission("APPROVED"),
            "blocked_reason": "queued: engine at capacity",
            "admission": {"status": "queued"},
        })
        self.assertFalse(waiting["start_ready"])
        self.assertTrue(waiting["start_waiting"])
        self.assertEqual(waiting["activity_label"], "Waiting to start")
        self.assertEqual(
            waiting["state_detail"],
            "Approval is recorded. Waiting for Agent OS to start this Build.",
        )
        self.assertIsNone(waiting["recovery"]["reason"])
        consumer_view = {
            key: value for key, value in waiting.items() if key != "operator"
        }
        self.assertNotIn("engine at capacity", str(consumer_view))
        self.assertEqual(
            waiting["operator"]["blocked_reason"], "queued: engine at capacity")
        self.assertEqual(waiting["operator"]["admission"], {"status": "queued"})

    def test_genuine_active_blocker_stays_on_consumer_surfaces(self):
        reason = "Verification failed: 2 required checks did not pass."
        detail = project_build_detail({
            **mission("RECOVERY_REQUIRED"),
            "blocked_reason": reason,
            "admission": {"status": "inactive"},
            "recovery_hint": {
                "recommended_action": "retry_pipeline",
                "reason": "Repair the failing checks and retry.",
            },
        })
        self.assertEqual(detail["state"], COULD_NOT_FINISH)
        self.assertEqual(detail["state_detail"], reason)
        self.assertEqual(detail["recovery"]["reason"], reason)
        stages = {stage["key"]: stage for stage in detail["proof_spine"]}
        self.assertIn(reason, stages["unresolved_risk"]["unresolved_work"])
        self.assertEqual(detail["operator"]["blocked_reason"], reason)

    def test_post_admission_build_drops_stale_queue_text(self):
        stale = "queued: engine codex at capacity (3)"
        cases = (
            ("RECOVERY_REQUIRED", {"status": "inactive"}),
            ("RUNNING", {"status": "immediate"}),
            # Blocker resolved, but the persisted field has not been
            # refreshed since the last admission check.
            ("APPROVED", {"status": "immediate"}),
        )
        for state, admission in cases:
            with self.subTest(state=state):
                detail = project_build_detail({
                    **mission(state),
                    "blocked_reason": stale,
                    "admission": admission,
                })
                self.assertFalse(detail["start_waiting"])
                self.assertNotIn("at capacity", detail["state_detail"])
                self.assertIsNone(detail["recovery"]["reason"])
                stages = {
                    stage["key"]: stage for stage in detail["proof_spine"]
                }
                self.assertEqual(
                    stages["unresolved_risk"]["unresolved_work"], [])
                self.assertEqual(detail["operator"]["blocked_reason"], stale)
                self.assertEqual(detail["operator"]["admission"], admission)

    def test_finished_and_stopped_builds_never_present_stale_queue_text(self):
        stale = "queued: engine codex at capacity (3)"
        finished = project_build_detail({
            **mission("CANCELLED", displayed_state="MERGED", merged=True),
            "blocked_reason": stale,
            "admission": {"status": "inactive"},
        })
        self.assertEqual(finished["state"], FINISHED)
        self.assertIsNone(finished["recovery"]["reason"])
        self.assertNotIn("at capacity", finished["state_detail"])
        self.assertEqual(finished["operator"]["blocked_reason"], stale)

        stopped = project_build_detail({
            **mission("CANCELLED"),
            "blocked_reason": stale,
            "admission": {"status": "inactive"},
        })
        self.assertEqual(stopped["state"], STOPPED)
        self.assertIsNone(stopped["recovery"]["reason"])
        self.assertNotIn("at capacity", stopped["state_detail"])
        self.assertEqual(stopped["operator"]["blocked_reason"], stale)

    def test_build_summary_distinguishes_waiting_from_active_work(self):
        waiting = project_build_summary({
            **mission("APPROVED"),
            "blocked_reason": "queued: engine at capacity",
            "admission": {"status": "queued"},
        })
        active = project_build_summary(mission("RUNNING"))

        self.assertEqual(waiting["state"], BUILDING)
        self.assertEqual(waiting["activity_label"], "Waiting to start")
        self.assertTrue(waiting["start_waiting"])
        self.assertEqual(active["activity_label"], BUILDING)
        self.assertFalse(active["start_waiting"])

        ready = project_build_summary({
            **mission("APPROVED"),
            "admission": {"status": "immediate"},
        })
        self.assertEqual(ready["activity_label"], "Ready to start")

        needs_you = project_build_summary(
            {
                **mission("APPROVED"),
                "admission": {"status": "queued"},
            },
            open_decision={"decision_id": "D-1", "mission_id": "M-1"},
        )
        self.assertEqual(needs_you["activity_label"], NEEDS_YOU)
        self.assertFalse(needs_you["start_waiting"])

    def test_open_decision_becomes_current_action(self):
        canonical = {
            "outcome": "Ship every requested behavior",
            "included_scope": ["first", "second"],
            "excluded_scope": ["legacy"],
            "success_criteria": ["all content is visible"],
            "writable_paths": ["agentos/web/work.js"],
            "verification_commands": [["python3", "-m", "unittest", "tests.test_build_product"]],
            "network": False,
            "limits": {"timeout_seconds": 900, "max_files": 6,
                       "max_diff_lines": 1200},
            "repository": {
                "root": "/repos/app", "base_branch": "main",
                "base_commit": "abc123",
            },
        }
        detail = project_build_detail(
            mission(
                "SPEC_READY", mission={**canonical},
                mission_digest="sha256:approval"),
            open_decisions=[{
                "decision_id": "D-1",
                "mission_id": "M-1",
                "title": "Approve this plan?",
                "question": "Proceed?",
                "options": ["approve", "reject"],
                "option_effects": {"approve": "starts the Build"},
            }],
        )
        self.assertEqual(detail["state"], NEEDS_YOU)
        self.assertEqual(detail["current_action"]["decision_id"], "D-1")
        self.assertEqual(detail["current_action"]["options"],
                         ["approve", "reject"])
        self.assertEqual(detail["approval_specification"], {
            key: canonical[key] for key in (
                "outcome", "included_scope", "excluded_scope",
                "success_criteria", "verification_commands",
                "writable_paths", "network", "limits",
            )
        } | {
            "approval_digest": "sha256:approval",
            "proof_requirements": [{
                "number": 1, "criterion": "all content is visible", "proof_type": "review",
                "label": "Independent review",
                "instruction": "An independent reviewer must name this criterion in its verdict.",
                "required": True, "commands": [], "deferred_to": None,
            }],
            "base_commit": "abc123",
            "complete": True,
            "problems": [],
        })

    def test_limit_recovery_comes_only_from_this_builds_open_reroute(self):
        recovery = {
            "engine": "codex", "provider": "openai",
            "route": {"kind": "provider_allowance"},
            "actions": [{"kind": "wait", "cooldown_until": 2_000_000_000}],
        }
        decision = {
            "decision_id": "D-REROUTE", "mission_id": "M-1",
            "kind": "engine_reroute", "options": ["reroute", "keep_waiting"],
            "limit_recovery": recovery,
        }
        cases = [
            ("reroute", [decision], recovery),
            ("approval", [{**decision, "kind": "approval",
                           "options": ["approve", "reject"]}], None),
            ("another Build", [{**decision, "mission_id": "M-2"}], None),
            ("no open Decision", [], None),
            ("legacy reroute", [{key: value for key, value in decision.items()
                                  if key != "limit_recovery"}], None),
        ]
        for name, decisions, expected in cases:
            with self.subTest(name=name):
                detail = project_build_detail(
                    mission("APPROVED"), open_decisions=decisions)
                self.assertEqual(detail["limit_recovery"], expected)

    def test_quota_recovery_decision_becomes_needs_you_action(self):
        detail = project_build_detail(
            mission(
                "DRAFT_READY",
                blocked_reason=(
                    "GitHub's capacity window ended. Choose whether to resume; "
                    "nothing has run automatically."
                ),
            ),
            open_decisions=[{
                "decision_id": "D-QUOTA",
                "mission_id": "M-1",
                "title": "Reviewed change can be merged",
                "question": "Make one merge attempt now?",
                "why_now": (
                    "GitHub's recorded capacity window has ended. Agent OS "
                    "has not repeated the paused action."
                ),
                "options": ["resume", "defer"],
                "option_labels": {
                    "resume": "Merge once", "defer": "Keep open",
                },
                "option_effects": {
                    "resume": "Runs one merge attempt against the exact reviewed head.",
                    "defer": "Keeps this Build paused.",
                },
                "default": "none",
            }],
        )
        self.assertEqual(detail["state"], NEEDS_YOU)
        self.assertTrue(detail["needs_you"])
        self.assertEqual(detail["current_action"]["title"], "Resume Build")
        self.assertEqual(detail["current_action"]["option_labels"], {
            "resume": "Merge once", "defer": "Keep open",
        })
        self.assertEqual(
            detail["current_action"]["option_effects"]["resume"],
            "Runs one merge attempt against the exact reviewed head.",
        )

    def test_incomplete_approval_specification_is_explicit(self):
        detail = project_build_detail(
            mission("SPEC_READY", mission={
                "outcome": None,
                "included_scope": "not a list",
                "verification_commands": [["tool", "a b", ""]],
                "network": None,
                "limits": {},
            }),
            open_decisions=[{
                "decision_id": "D-INVALID", "mission_id": "M-1",
                "options": ["approve", "revise", "discard"],
            }],
        )
        specification = detail["approval_specification"]
        self.assertFalse(specification["complete"])
        self.assertEqual(specification["network"], None)
        for problem in (
            "outcome", "included_scope", "excluded_scope",
            "success_criteria", "writable_paths", "network",
            "approval_digest", "repository.base_commit",
            "limits.timeout_seconds", "limits.max_files",
            "limits.max_diff_lines",
        ):
            self.assertIn(problem, specification["problems"])

    def test_empty_writable_paths_cannot_be_approved(self):
        detail = project_build_detail(
            mission(
                "SPEC_READY",
                mission={
                    "outcome": "Ship the exact slice.",
                    "included_scope": [],
                    "excluded_scope": [],
                    "success_criteria": [],
                    "verification_commands": [["python3", "-m", "unittest"]],
                    "writable_paths": [],
                    "network": False,
                    "limits": {
                        "timeout_seconds": 60,
                        "max_files": 1,
                        "max_diff_lines": 10,
                    },
                    "repository": {"base_commit": "abc123"},
                },
                mission_digest="sha256:approval",
            ),
            open_decisions=[{
                "decision_id": "D-INVALID", "mission_id": "M-1",
                "options": ["approve", "revise", "discard"],
            }],
        )
        self.assertFalse(detail["approval_specification"]["complete"])
        self.assertIn(
            "writable_paths",
            detail["approval_specification"]["problems"],
        )

    def test_non_approval_decision_does_not_expose_approval_specification(self):
        detail = project_build_detail(
            mission("RUNNING", mission={"outcome": "canonical"}),
            open_decisions=[{
                "decision_id": "D-2", "mission_id": "M-1",
                "options": ["retry", "discard"],
            }],
        )
        self.assertIsNone(detail["approval_specification"])
        self.assertEqual(detail["specification"]["outcome"], "canonical")

    def test_proof_spine_is_ordered_truthful_and_consumer_safe(self):
        detail = project_build_detail(mission(
            "DRAFT_READY",
            mission={
                "goal": "Ship proof",
                "outcome": "A complete chronological proof",
                "included_scope": ["Build detail"],
                "excluded_scope": ["New evidence"],
                "success_criteria": ["Claims stay truthful"],
                "writable_paths": ["agentos/build_product.py"],
                "verification_commands": [["python3", "-m", "unittest"]],
                "network": False,
                "limits": {"timeout_seconds": 60, "max_files": 1,
                           "max_diff_lines": 100},
                "repository": {"base_commit": "base-proof"},
            },
            mission_digest="sha256:proof",
            evidence={"passed": False, "created_at": "2026-07-27T01:00:00Z"},
            review={"verdict": "changes_requested"},
            pull_request_url="https://example.test/pull/9",
            blocked_reason="A failing check still needs repair.",
            outcome_receipt={
                "requested_outcome": "A complete chronological proof",
                "claims": {
                    "verified": {"status": "failed",
                                 "evidence_refs": ["E-internal"]},
                    "independently_reviewed": {
                        "status": "failed", "evidence_refs": ["R-internal"]},
                    "pull_request": {"status": "confirmed",
                                     "evidence_refs": ["P-internal"]},
                    "merged": {"status": "not_recorded",
                               "evidence_refs": []},
                    "deployed": {"status": "not_applicable",
                                 "evidence_refs": []},
                },
                "unresolved_work": ["Repair the failing check."],
                "residual_risk": ["Review was not approved."],
            },
        ))
        self.assertEqual(
            [stage["title"] for stage in detail["proof_spine"]],
            ["Requested outcome", "Build specification", "Execution controls",
             "Verification", "Independent review", "Delivery", "Merge",
             "Deploy", "Unresolved risk"],
        )
        statuses = {
            stage["key"]: stage["status"] for stage in detail["proof_spine"]
        }
        self.assertEqual(statuses["verification"], "failed")
        self.assertEqual(statuses["delivery"], "confirmed")
        self.assertEqual(statuses["merge"], "not_recorded")
        self.assertEqual(statuses["deploy"], "not_applicable")
        self.assertIn(
            "A failing check still needs repair.",
            detail["proof_spine"][-1]["unresolved_work"],
        )
        self.assertNotIn("E-internal", str(detail["proof_spine"]))

    def test_finished_build_projects_distinct_outcome_receipt_levels(self):
        detail = project_build_detail(mission(
            "CANCELLED",
            displayed_state="MERGED",
            merged=True,
            mission={"outcome": "Ship the requested close-out"},
            pull_request_url="https://example.test/pull/12",
            outcome_receipt={
                "requested_outcome": "Ship the requested close-out",
                "claims": {
                    "candidate": {"status": "confirmed"},
                    "pull_request": {"status": "confirmed"},
                    "merged": {"status": "confirmed"},
                    "deployed": {"status": "not_recorded"},
                    "verified": {"status": "confirmed"},
                    "independently_reviewed": {"status": "failed"},
                    "owner_accepted": {"status": "not_recorded"},
                },
            },
        ))

        receipt = detail["outcome_receipt"]
        self.assertIs(receipt, detail["proof"]["outcome_receipt"])
        self.assertEqual(receipt["asked"], "Ship the requested close-out")
        self.assertEqual(receipt["delivered"], "A delivered change was merged.")
        self.assertEqual(
            {level["key"]: level["status"]
             for level in receipt["proof_levels"]},
            {
                "candidate": "confirmed",
                "pull_request": "confirmed",
                "merged": "confirmed",
                "deployed": "not_recorded",
                "verified": "confirmed",
                "reviewed": "failed",
                "accepted": "not_recorded",
            },
        )

    def test_outcome_receipt_is_only_a_closed_build_surface(self):
        detail = project_build_detail(mission(
            "RUNNING",
            mission={"outcome": "Keep building"},
            outcome_receipt={"claims": {
                "candidate": {"status": "confirmed"},
            }},
        ))
        self.assertIsNone(detail["outcome_receipt"])
        self.assertIsNone(detail["proof"]["outcome_receipt"])

    def test_reviewable_draft_does_not_treat_future_stages_as_risk(self):
        detail = project_build_detail(mission(
            "DRAFT_READY",
            mission={
                "outcome": "Deliver a healthy draft",
                "engine": "codex",
            },
            evidence={"passed": True},
            review={"approve": True, "reviewer_engine": "claude"},
            pull_request_url="https://example.test/pull/10",
            outcome_receipt={
                "claims": {
                    "verified": {"status": "confirmed"},
                    "independently_reviewed": {"status": "confirmed"},
                    "pull_request": {"status": "confirmed"},
                    "merged": {"status": "not_recorded"},
                    "deployed": {"status": "not_recorded"},
                },
                "unresolved_work": [],
                "residual_risk": [],
            },
        ))

        stages = {stage["key"]: stage for stage in detail["proof_spine"]}
        self.assertEqual(stages["merge"]["status"], "not_recorded")
        self.assertEqual(stages["deploy"]["status"], "not_recorded")
        self.assertEqual(stages["unresolved_risk"]["status"], "confirmed")
        self.assertEqual(
            stages["unresolved_risk"]["missing_evidence"], [])
        self.assertFalse(detail["needs_you"])
        self.assertIsNone(detail["current_action"])
        self.assertEqual(
            detail["state_detail"],
            "A delivered change is ready to review.",
        )
        self.assertEqual(detail["result_action"], {
            "kind": "open_delivered_change",
            "label": "Open delivered change",
            "url": "https://example.test/pull/10",
        })

    def test_draft_pull_request_warning_keeps_ready_state_and_marks_risk(self):
        reasons = (
            "GitHub reports that the delivered draft pull request conflicts "
            "with its base branch. The reviewed head must not be edited in "
            "place; create a superseding Build from the current base.",
            "GitHub reports that the delivered draft pull request head changed "
            "after review. The recorded review no longer covers the live head; "
            "create a superseding Build from the current base.",
        )
        for reason in reasons:
            with self.subTest(reason=reason):
                detail = project_build_detail(mission(
                    "DRAFT_READY",
                    mission={
                        "outcome": "Deliver a healthy draft",
                        "engine": "codex",
                    },
                    evidence={"passed": True},
                    review={
                        "approve": True,
                        "reviewer_engine": "claude",
                    },
                    pull_request_url="https://example.test/pull/10",
                    recovery_hint={
                        "recommended_action": None,
                        "reason": reason,
                    },
                    outcome_receipt={
                        "claims": {
                            "verified": {"status": "confirmed"},
                            "independently_reviewed": {
                                "status": "confirmed",
                            },
                            "pull_request": {"status": "confirmed"},
                            "merged": {"status": "not_recorded"},
                            "deployed": {"status": "not_recorded"},
                        },
                        "unresolved_work": [],
                        "residual_risk": [],
                    },
                ))

                stages = {
                    stage["key"]: stage for stage in detail["proof_spine"]
                }
                self.assertEqual(detail["state"], READY_TO_REVIEW)
                self.assertEqual(detail["state_detail"], reason)
                self.assertFalse(detail["needs_you"])
                self.assertIsNone(detail["current_action"])
                self.assertEqual(detail["recovery"], {
                    "reason": None,
                    "hint": reason,
                    "explanation": None,
                })
                self.assertIsNone(detail["result_action"])
                self.assertEqual(
                    stages["unresolved_risk"]["status"], "failed")
                self.assertIn(
                    reason, stages["unresolved_risk"]["unresolved_work"])

    def test_draft_due_now_proof_gaps_and_failures_remain_risks(self):
        cases = (
            ("missing verification", "verified", "not_recorded",
             "not_recorded", ["verification"]),
            ("missing review", "independently_reviewed", "not_recorded",
             "not_recorded", ["independent review"]),
            ("missing delivery", "pull_request", "not_recorded",
             "not_recorded", ["delivery"]),
            ("failed verification", "verified", "failed", "failed", []),
            ("failed review", "independently_reviewed", "failed", "failed", []),
            ("failed future merge", "merged", "failed", "confirmed", []),
            ("failed future deploy", "deployed", "failed", "confirmed", []),
        )
        for label, claim, claim_status, risk_status, missing in cases:
            with self.subTest(label=label):
                claims = {
                    "verified": {"status": "confirmed"},
                    "independently_reviewed": {"status": "confirmed"},
                    "pull_request": {"status": "confirmed"},
                    "merged": {"status": "not_recorded"},
                    "deployed": {"status": "not_recorded"},
                }
                claims[claim] = {"status": claim_status}
                detail = project_build_detail(mission(
                    "DRAFT_READY",
                    mission={
                        "outcome": "Deliver a healthy draft",
                        "engine": "codex",
                    },
                    review={"approve": True, "reviewer_engine": "claude"},
                    pull_request_url="https://example.test/pull/11",
                    outcome_receipt={
                        "claims": claims,
                        "unresolved_work": [],
                        "residual_risk": [],
                    },
                ))

                stages = {
                    stage["key"]: stage for stage in detail["proof_spine"]
                }
                self.assertEqual(
                    stages["unresolved_risk"]["status"], risk_status)
                self.assertEqual(
                    stages["unresolved_risk"]["missing_evidence"], missing)
                if risk_status == "confirmed":
                    self.assertIsNotNone(detail["result_action"])
                else:
                    self.assertIsNone(detail["result_action"])
                if risk_status == "failed":
                    self.assertIsNone(
                        stages["unresolved_risk"]["summary"])

    def test_result_action_rejects_non_web_delivery_urls(self):
        detail = project_build_detail(mission(
            "DRAFT_READY",
            mission={
                "outcome": "Deliver a healthy draft",
                "engine": "codex",
            },
            evidence={"passed": True},
            review={"approve": True, "reviewer_engine": "claude"},
            pull_request_url="javascript:alert(1)",
            outcome_receipt={
                "claims": {
                    "verified": {"status": "confirmed"},
                    "independently_reviewed": {"status": "confirmed"},
                    "pull_request": {"status": "confirmed"},
                    "merged": {"status": "not_recorded"},
                    "deployed": {"status": "not_recorded"},
                },
                "unresolved_work": [],
                "residual_risk": [],
            },
        ))
        self.assertIsNone(detail["result_action"])

    def test_same_engine_and_unknown_reviewers_do_not_claim_independence(self):
        cases = (
            (
                "same engine",
                {
                    "approve": True,
                    "reviewer_engine": "codex",
                    "fallback_from": [{
                        "engine": "claude",
                        "error_code": "oracle.unavailable",
                    }],
                },
                "Binding review approved using the execution engine as a "
                "recorded fallback; independent review is not recorded.",
            ),
            (
                "unknown reviewer",
                {"approve": True},
                "Reviewer identity is not recorded, so independent review "
                "cannot be confirmed.",
            ),
        )
        for label, review, expected_summary in cases:
            with self.subTest(label=label):
                detail = project_build_detail(mission(
                    "DRAFT_READY",
                    mission={
                        "outcome": "Deliver a reviewed draft",
                        "engine": "codex",
                    },
                    evidence={"passed": True},
                    review=review,
                    pull_request_url="https://example.test/pull/12",
                    outcome_receipt={
                        "claims": {
                            "verified": {"status": "confirmed"},
                            "independently_reviewed": {
                                "status": "not_recorded",
                            },
                            "pull_request": {"status": "confirmed"},
                            "merged": {"status": "not_recorded"},
                            "deployed": {"status": "not_recorded"},
                        },
                        "unresolved_work": [],
                        "residual_risk": ["independently reviewed"],
                    },
                ))

                stages = {
                    stage["key"]: stage for stage in detail["proof_spine"]
                }
                self.assertEqual(
                    stages["independent_review"]["status"], "not_recorded")
                self.assertEqual(
                    stages["independent_review"]["summary"],
                    expected_summary,
                )
                self.assertEqual(
                    stages["unresolved_risk"]["missing_evidence"],
                    ["independent review"],
                )
                self.assertEqual(detail["proof"]["review"], review)

    def test_missing_evidence_stays_visible_and_is_not_success(self):
        detail = project_build_detail(mission(
            "RUNNING", mission={"outcome": "Keep building"}))
        stages = {stage["key"]: stage for stage in detail["proof_spine"]}
        for key in ("verification", "independent_review", "merge", "deploy"):
            self.assertEqual(stages[key]["status"], "not_recorded")
        self.assertEqual(
            stages["unresolved_risk"]["missing_evidence"],
            ["verification", "independent review", "merge", "deploy"],
        )

    def test_cancelled_before_approval_never_claims_approval(self):
        detail = project_build_detail(mission(
            "CANCELLED",
            mission={"outcome": "Discard this proposal"},
            mission_digest="sha256:proposal-only",
        ))
        specification = next(
            stage for stage in detail["proof_spine"]
            if stage["key"] == "specification"
        )
        self.assertEqual(specification["status"], "not_recorded")
        self.assertEqual(
            specification["summary"], "Approval binding is not recorded yet.")

    def test_only_durable_approval_transition_confirms_specification(self):
        approval_event = {
            "kind": "workflow.transition",
            "prior_state": "SPEC_READY",
            "state": "APPROVED",
            "trigger": "approve",
            "input_kind": "command",
        }
        for state in ("APPROVED", "RUNNING", "CANCELLED"):
            with self.subTest(state=state):
                detail = project_build_detail(mission(
                    state,
                    mission={"outcome": "Build the approved change"},
                    mission_digest="sha256:approved",
                    events=[approval_event],
                ))
                self.assertEqual(
                    detail["proof_spine"][1]["status"], "confirmed")
        inferred = project_build_detail(mission(
            "APPROVED",
            mission={"outcome": "Do not infer approval"},
            mission_digest="sha256:state-only",
            events=[{
                "kind": "workflow.transition",
                "prior_state": "APPROVED",
                "state": "APPROVED",
                "trigger": "admission",
                "input_kind": "command",
            }],
        ))
        self.assertEqual(
            inferred["proof_spine"][1]["status"], "not_recorded")

    def test_chronology_keeps_meaningful_milestones_without_lifecycle_noise(self):
        detail = project_build_detail(mission(
            "FAILED",
            events=[
                {
                    "kind": "workflow.transition",
                    "prior_state": "SPEC_READY",
                    "state": "APPROVED",
                    "trigger": "approve",
                    "input_kind": "command",
                },
                {
                    "kind": "workflow.transition",
                    "prior_state": "APPROVED",
                    "state": "RUNNING",
                    "trigger": "launch",
                    "input_kind": "observation",
                },
                {"kind": "run.started"},
                {"kind": "overseer.checkpoint_observed", "enabled": False},
                {"kind": "run.usage", "tokens": 1000},
                {"kind": "run.finished", "status": "succeeded"},
                {
                    "kind": "workflow.transition",
                    "prior_state": "RUNNING",
                    "state": "VERIFYING",
                    "trigger": "verify_begin",
                },
                {"kind": "harness.committed", "head": "candidate"},
                {
                    "kind": "manifest.observed",
                    "summary": {"total": 6},
                },
                {
                    "kind": "verification.claims_failed",
                    "findings": [{"code": "ungrounded_delivered_claim"}],
                },
                {
                    "kind": "workflow.transition",
                    "prior_state": "VERIFYING",
                    "state": "FAILED",
                    "trigger": "verification_failed",
                },
            ],
        ))
        self.assertEqual(
            [row["label"] for row in detail["chronology"]],
            [
                "Build approved",
                "Build started",
                "Checks started",
                "Change prepared",
                "Checks need attention",
            ],
        )
        self.assertEqual(
            detail["chronology"][3]["detail"],
            "6 changed files were recorded for checks.",
        )
        self.assertEqual(
            detail["chronology"][4]["detail"],
            "A required documentation check did not pass.",
        )
        self.assertNotIn("Build updated", str(detail["chronology"]))

    def test_chronology_anchors_retry_milestones_to_current_attempt(self):
        detail = project_build_detail(mission(
            "DRAFT_READY",
            events=[
                {
                    "kind": "workflow.transition",
                    "prior_state": "SPEC_READY",
                    "state": "APPROVED",
                    "trigger": "approve",
                    "input_kind": "command",
                    "at": "2026-07-24T20:54:58.605Z",
                },
                {
                    "kind": "workflow.transition",
                    "trigger": "launch",
                    "at": "2026-07-24T20:55:01.387Z",
                },
                {
                    "kind": "workflow.transition",
                    "trigger": "verify_begin",
                    "at": "2026-07-24T20:56:45.412Z",
                },
                {
                    "kind": "verification.claims_failed",
                    "findings": [{"code": "old_attempt_failure"}],
                    "at": "2026-07-24T20:56:46.000Z",
                },
                {
                    "kind": "workflow.transition",
                    "trigger": "retry_run",
                    "at": "2026-07-24T22:48:01.078Z",
                },
                {
                    "kind": "workflow.transition",
                    "trigger": "launch",
                    "at": "2026-07-24T22:48:01.402Z",
                },
                {
                    "kind": "run.started",
                    "at": "2026-07-24T22:48:01.402Z",
                },
                {
                    "kind": "workflow.transition",
                    "trigger": "verify_begin",
                    "at": "2026-07-24T22:51:02.362Z",
                },
                {
                    "kind": "manifest.observed",
                    "summary": {"total": 3},
                    "at": "2026-07-24T22:51:02.554Z",
                },
                {
                    "kind": "delivery.draft_pr",
                    "at": "2026-07-24T22:51:10.821Z",
                },
            ],
        ))

        chronology = detail["chronology"]
        self.assertEqual(
            [row["label"] for row in chronology],
            [
                "Build approved",
                "Build started",
                "Checks started",
                "Change prepared",
                "Result ready",
            ],
        )
        self.assertEqual(
            chronology[1]["at"], "2026-07-24T22:48:01.402Z")
        self.assertEqual(
            chronology[2]["at"], "2026-07-24T22:51:02.362Z")
        timestamps = [row["at"] for row in chronology]
        self.assertEqual(timestamps, sorted(timestamps))
        rendered = str(chronology)
        self.assertNotIn("2026-07-24T20:56:45.412Z", rendered)
        self.assertNotIn("Checks need attention", rendered)

    def test_chronology_fallbacks_consider_only_current_attempt_events(self):
        detail = project_build_detail(mission(
            "FAILED",
            events=[
                {"kind": "run.started", "at": "2026-07-27T01:00:00Z"},
                {
                    "kind": "manifest.observed",
                    "summary": {"total": 8},
                    "at": "2026-07-27T01:01:00Z",
                },
                {
                    "kind": "verification.claims_failed",
                    "findings": [{"code": "old_attempt_failure"}],
                    "at": "2026-07-27T01:02:00Z",
                },
                {"kind": "run.started", "at": "2026-07-27T02:00:00Z"},
                {
                    "kind": "run.finished",
                    "status": "succeeded",
                    "at": "2026-07-27T02:01:00Z",
                },
                {
                    "kind": "workflow.transition",
                    "trigger": "verification_failed",
                    "at": "2026-07-27T02:02:00Z",
                },
            ],
        ))

        self.assertEqual(
            [row["label"] for row in detail["chronology"]],
            [
                "Build started",
                "Build work completed",
                "Checks need attention",
            ],
        )
        self.assertEqual(
            detail["chronology"][2]["detail"],
            "A required check did not pass.",
        )
        self.assertNotIn("8 changed files", str(detail["chronology"]))
        prepared = project_build_detail(mission(
            "VERIFYING",
            events=[
                {
                    "kind": "manifest.observed",
                    "summary": {"total": 8},
                    "at": "2026-07-27T01:01:00Z",
                },
                {"kind": "run.started", "at": "2026-07-27T02:00:00Z"},
                {
                    "kind": "harness.committed",
                    "head": "current-candidate",
                    "at": "2026-07-27T02:01:00Z",
                },
            ],
        ))
        self.assertEqual(
            [row["label"] for row in prepared["chronology"]],
            ["Build started", "Change prepared"],
        )
        self.assertEqual(
            prepared["chronology"][1]["detail"],
            "The completed change was saved for checks.",
        )

    def test_chronology_sorts_dated_rows_around_undated_approval(self):
        detail = project_build_detail(mission(
            "DRAFT_READY",
            events=[
                {
                    "kind": "workflow.transition",
                    "prior_state": "SPEC_READY",
                    "state": "APPROVED",
                    "trigger": "approve",
                    "input_kind": "command",
                },
                {"kind": "run.started", "at": "2026-07-27T01:00:00Z"},
                {
                    "kind": "delivery.draft_pr",
                    "at": "2026-07-27T03:00:00Z",
                },
                {
                    "kind": "workflow.transition",
                    "trigger": "verify_begin",
                    "at": "2026-07-27T02:00:00Z",
                },
            ],
        ))

        chronology = detail["chronology"]
        self.assertEqual(chronology[0]["label"], "Build approved")
        self.assertIsNone(chronology[0]["at"])
        dated = [row["at"] for row in chronology if row["at"]]
        self.assertEqual(dated, sorted(dated))
        self.assertEqual(
            [row["label"] for row in chronology],
            [
                "Build approved",
                "Build started",
                "Checks started",
                "Result ready",
            ],
        )

    def test_chronology_uses_safe_fallbacks_without_richer_events(self):
        detail = project_build_detail(mission(
            "FAILED",
            events=[
                {
                    "kind": "workflow.transition",
                    "trigger": "launch",
                    "at": "2026-07-27T01:00:00Z",
                },
                {"kind": "run.finished", "status": "succeeded"},
                {"kind": "harness.committed", "head": "secret-revision"},
                {
                    "kind": "workflow.transition",
                    "trigger": "verification_failed",
                    "state": "FAILED",
                },
                {"kind": "run.usage", "tokens": 999},
                {"kind": "future.machine_event", "raw": "private"},
            ],
        ))
        self.assertEqual(
            [row["label"] for row in detail["chronology"]],
            [
                "Build started",
                "Change prepared",
                "Checks need attention",
            ],
        )
        rendered = str(detail["chronology"])
        for internal in (
            "secret-revision", "999", "future.machine_event", "FAILED",
        ):
            self.assertNotIn(internal, rendered)
        completed = project_build_detail(mission(
            "VERIFYING",
            events=[{"kind": "run.finished", "status": "succeeded"}],
        ))
        self.assertEqual(
            completed["chronology"][0]["label"], "Build work completed")

    def test_chronology_suppresses_disabled_and_duplicate_milestones(self):
        detail = project_build_detail(mission(
            "DRAFT_READY",
            events=[
                {"kind": "overseer.checkpoint_observed", "enabled": False},
                {"kind": "overseer.checkpoint_observed", "enabled": False},
                {"kind": "overseer.checkpoint_reviewed"},
                {"kind": "overseer.shadow_reviewed"},
                {"kind": "delivery.draft_pr"},
                {"kind": "delivery.draft_pr"},
                {"kind": "delivery.merge_observed"},
                {"kind": "delivery.merged"},
            ],
        ))
        self.assertEqual(
            [row["label"] for row in detail["chronology"]],
            ["Review recorded", "Result ready", "Result merged"],
        )


def _attempt(mission_id, state, *, updated, successor=None, **extra):
    record = {
        **mission(state),
        "mission_id": mission_id,
        "updated_at": updated,
        "superseded_by": successor,
        **extra,
    }
    return project_build_summary(record)


class BuildLineageFoldTest(unittest.TestCase):
    """Page-local, read-only folding of earlier attempts under a successor."""

    def test_summary_carries_superseded_by(self):
        self.assertEqual(
            project_build_summary(mission("CANCELLED", superseded_by="M-2"))[
                "superseded_by"], "M-2")
        self.assertIsNone(project_build_summary(mission("RUNNING"))["superseded_by"])

    def test_cancelled_superseded_attempt_folds_under_in_page_successor(self):
        successor = _attempt("M-2", "RUNNING", updated="2026-08-02T00:00:00Z")
        stopped = _attempt(
            "M-1", "CANCELLED", updated="2026-08-01T00:00:00Z", successor="M-2")
        self.assertEqual(stopped["state"], STOPPED)
        folded = fold_build_lineage([successor, stopped])
        self.assertEqual([row["id"] for row in folded], ["M-2"])
        self.assertEqual(folded[0]["lineage"]["count"], 1)
        attempt = folded[0]["lineage"]["builds"][0]
        self.assertEqual(attempt["state"], STOPPED)
        self.assertEqual(attempt["state_detail"], "This Build was stopped.")
        self.assertFalse(attempt["needs_you"])
        self.assertNotIn("lineage", attempt)

    def test_failed_husk_folds_only_when_the_chain_lands(self):
        husk = _attempt(
            "M-1", "FAILED", updated="2026-08-01T00:00:00Z", successor="M-2")
        self.assertEqual(husk["state"], COULD_NOT_FINISH)
        building = _attempt("M-2", "RUNNING", updated="2026-08-02T00:00:00Z")
        self.assertEqual(
            [row["id"] for row in fold_build_lineage([building, husk])],
            ["M-2", "M-1"])
        landed = _attempt(
            "M-2", "MERGED", updated="2026-08-02T00:00:00Z", merged=True)
        folded = fold_build_lineage([landed, husk])
        self.assertEqual([row["id"] for row in folded], ["M-2"])
        self.assertEqual(folded[0]["lineage"]["builds"][0]["id"], "M-1")
        satisfied = _attempt(
            "M-2", "ALREADY_SATISFIED", updated="2026-08-02T00:00:00Z",
            displayed_state="MERGED")
        self.assertEqual(satisfied["state"], FINISHED)
        self.assertEqual(
            [row["id"] for row in fold_build_lineage([satisfied, husk])], ["M-2"])

    def test_multi_attempt_chain_folds_transitively_oldest_first(self):
        landed = _attempt(
            "M-4", "MERGED", updated="2026-08-04T00:00:00Z", merged=True)
        third = _attempt(
            "M-3", "FAILED", updated="2026-08-03T00:00:00Z", successor="M-4")
        second = _attempt(
            "M-2", "CANCELLED", updated="2026-08-02T00:00:00Z", successor="M-3")
        first = _attempt(
            "M-1", "FAILED", updated="2026-08-01T00:00:00Z", successor="M-2")
        folded = fold_build_lineage([landed, third, second, first])
        self.assertEqual([row["id"] for row in folded], ["M-4"])
        lineage = folded[0]["lineage"]
        self.assertEqual(lineage["count"], 3)
        self.assertEqual(
            [row["id"] for row in lineage["builds"]], ["M-1", "M-2", "M-3"])
        self.assertEqual(
            [row["state"] for row in lineage["builds"]],
            [COULD_NOT_FINISH, STOPPED, COULD_NOT_FINISH])

    def test_successor_absent_from_page_leaves_predecessors_top_level(self):
        stopped = _attempt(
            "M-1", "CANCELLED", updated="2026-08-01T00:00:00Z", successor="M-9")
        other = _attempt("M-2", "RUNNING", updated="2026-08-02T00:00:00Z")
        folded = fold_build_lineage([other, stopped])
        self.assertEqual([row["id"] for row in folded], ["M-2", "M-1"])
        self.assertTrue(all("lineage" not in row for row in folded))

    def test_active_and_finished_rows_never_fold(self):
        landed = _attempt(
            "M-9", "MERGED", updated="2026-08-09T00:00:00Z", merged=True)
        rows = [landed]
        for index, state in enumerate(
                ("RUNNING", "REVIEWING", "MERGED"), start=1):
            rows.append(_attempt(
                f"M-{index}", state, updated=f"2026-08-0{index}T00:00:00Z",
                successor="M-9", merged=state == "MERGED"))
        rows.append(_attempt(
            "M-5", "BLOCKED", updated="2026-08-05T00:00:00Z", successor="M-9",
            blocked_reason="needs a decision"))
        self.assertTrue({row["state"] for row in rows} & {BUILDING, FINISHED})
        folded = fold_build_lineage(rows)
        self.assertEqual(
            [row["id"] for row in folded], [row["id"] for row in rows])
        self.assertTrue(all("lineage" not in row for row in folded))

    def test_lineage_cycle_stays_top_level(self):
        first = _attempt(
            "M-1", "CANCELLED", updated="2026-08-01T00:00:00Z", successor="M-2")
        second = _attempt(
            "M-2", "CANCELLED", updated="2026-08-02T00:00:00Z", successor="M-1")
        self.assertEqual(
            [row["id"] for row in fold_build_lineage([second, first])],
            ["M-2", "M-1"])

    def test_list_applies_fold_and_keeps_pagination(self):
        from agentos.build_product import BuildProduct

        page = {
            "missions": [
                {**mission("MERGED", merged=True), "mission_id": "M-2",
                 "updated_at": "2026-08-02T00:00:00Z"},
                {**mission("CANCELLED"), "mission_id": "M-1",
                 "updated_at": "2026-08-01T00:00:00Z", "superseded_by": "M-2"},
            ],
            "pagination": {"limit": 2, "returned": 2, "total": 2,
                           "next_cursor": None},
        }

        class Service:
            graph = None

            def mission_summary_page(self, **_kwargs):
                return page

            def open_decisions(self):
                return []

        with mock.patch("agentos.build_product._resolved_decisions",
                        return_value={}):
            result = BuildProduct(Service()).list(limit=2)
        self.assertEqual(result["pagination"], page["pagination"])
        self.assertEqual([row["id"] for row in result["builds"]], ["M-2"])
        self.assertEqual(result["builds"][0]["lineage"]["count"], 1)


class FastPathSkipMetadataReaderTest(unittest.TestCase):
    """_fast_path_skip_metadata is the one reader of fast-path skip truth."""

    def test_new_write_evidence_dict_is_canonical(self):
        skipped = {
            "verification": True, "review": True,
            "reason": "workflow.mode=fast",
        }
        self.assertEqual(
            _fast_path_skip_metadata({"passed": True, "skipped": skipped}, []),
            skipped,
        )

    def test_legacy_event_only_historical_row_falls_back(self):
        evidence = {"passed": True, "commands": 0}
        events = [{
            "kind": "workflow.fast_path",
            "verification": "skipped", "review": "skipped",
        }]
        self.assertEqual(
            _fast_path_skip_metadata(evidence, events),
            {"verification": True, "review": True,
             "reason": "workflow.mode=fast"},
        )

    def test_evidence_dict_wins_over_a_conflicting_legacy_event(self):
        evidence = {
            "skipped": {"verification": True, "reason": "workflow.mode=fast"},
        }
        events = [{
            "kind": "workflow.fast_path",
            "verification": "skipped", "review": "skipped",
        }]
        result = _fast_path_skip_metadata(evidence, events)
        self.assertEqual(
            result, {"verification": True, "reason": "workflow.mode=fast"})
        self.assertNotIn("review", result)

    def test_absent_evidence_and_events_is_not_skipped(self):
        self.assertIsNone(_fast_path_skip_metadata({"passed": True}, []))


class FastPathSkipReaderServiceAgreementTest(NativeGraphCase):
    """service._mission_detail and build_product both defer to the shared
    reader; prove they report identical skip truth for the same live row."""

    def setUp(self):
        from agentos.engine_health import record_planning_schema_event

        super().setUp()
        # Admission holds execution below the disk floor; a real service on a
        # low-disk gate shard never settles the fast-path mission (Fly, 2026-09-16).
        self.enterContext(mock.patch(
            "agentos.storage.runtime_health.disk_floor_bytes", return_value=0))
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link.
        self.repo = self.root.resolve() / "repo"
        copy_repository_fixture(self.repo)
        # The native planner requires a passing planning-schema check.
        record_planning_schema_event(self.graph, "stub", passed=True)

    @staticmethod
    def _settled(service, mission_id):
        view = service.poll(mission_id=mission_id)
        if view["state"] in {
            "WAITING", "FAILED", "DRAFT_READY", "RECOVERY_REQUIRED",
        }:
            return view
        return None

    def test_service_and_build_product_agree_on_a_fast_path_completion(self):
        service = self.make_service(
            oracle_transports={
                "stub": StubOracle("stub", [proposal()]),
                "reviewer": StubOracle("reviewer", [APPROVE_REVIEW]),
            },
            engines={"stub": StubEngine(GOOD_SCRIPT)},
        )
        # The native planner requires a checkout bound to this project on
        # the service's host.
        self.identities.bind_checkout(
            self.scope.workspace, service.registry.host, self.repo.as_posix(), self.project)
        with mock.patch.object(
                policy_mod, "fast_path_enabled", return_value=True):
            view = service.new_idea(
                idea_text="x", repo_root=self.repo.as_posix(), engine="stub")
            service.approve(
                mission_id=view["mission_id"], digest=view["mission_digest"],
                base_commit=view["mission"]["repository"]["base_commit"])
            service.start_run(mission_id=view["mission_id"])
            final = wait_until(
                lambda: self._settled(service, view["mission_id"]),
                describe=lambda: "fast-path mission never settled",
            )

        self.assertEqual(
            final["evidence"]["skipped"],
            {"verification": True, "review": True,
             "reason": "workflow.mode=fast"},
        )
        detail = project_build_detail(final)
        self.assertEqual(
            detail["proof"]["verification"]["skipped"],
            final["evidence"]["skipped"],
        )


BLOCKED_FIXTURES = (
    pathlib.Path(__file__).parent / "fixtures" / "blocked_explanations.json")
WORK_BUILDS_JS = (
    pathlib.Path(__file__).parents[1] / "agentos" / "web" / "work-builds.js")
CODE_TOKEN = re.compile(r"\w+[._]\w+")
PRIMARY_COPY = ("what_happened", "safe_work", "needs_attention")


def blocked_cases():
    return json.loads(BLOCKED_FIXTURES.read_text(encoding="utf-8"))["cases"]


def project_blocked_case(case):
    row = dict(case["mission"])
    decision = case.get("open_decision")
    return project_build_detail(
        mission(row.pop("state"), **row),
        open_decisions=[{**decision, "mission_id": "M-1"}] if decision else [])


def escape_build_html(value):
    """Mirror escapeBuildHTML in agentos/web/work-builds.js."""
    return (str(value).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#039;"))


def escape_shared_html(value):
    """Mirror escapeHTML in agentos/web/shared.js (textContent -> innerHTML)."""
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_build_pages(builds):
    """Render buildDetailMarkup from the real work.js source under node."""
    source = (WORK_BUILDS_JS.parent / "work.js").read_text(encoding="utf-8")
    href_start = source.index("function externalActionHref(")
    renderer = (
        source[href_start:source.index("\n}\n", href_start) + 3]
        + source[source.index("const BUILD_RECOVERY_ACTIONS = {"):
                 source.index("function announceStartResult(")])
    harness = """
const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const builds = await import(process.argv[1]);
const escapeHTML = (text) => String(text ?? "").replaceAll("&", "&amp;")
  .replaceAll("<", "&lt;").replaceAll(">", "&gt;");
const names = ["escapeHTML", "renderApprovalSpecification", "renderBlockedExplanation",
  "renderBuildMessage", "renderBuildProof", "renderBuildResult", "buildDisplayTitle",
  "renderIntentTrace", "renderProtectedAcceptance", "buildExplanationSection"];
const { records, renderer } = JSON.parse(Buffer.concat(chunks).toString("utf8"));
const markup = new Function(...names, `${renderer}\\nreturn buildDetailMarkup;`)(
  escapeHTML, builds.renderApprovalSpecification, builds.renderBlockedExplanation,
  builds.renderBuildMessage, builds.renderBuildProof, builds.renderBuildResult,
  builds.buildDisplayTitle, builds.renderIntentTrace, () => "", () => "");
process.stdout.write(JSON.stringify(records.map(
  (record) => markup(builds.normalizeBuildDetail(record)))));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", harness, WORK_BUILDS_JS.as_uri()],
        input=json.dumps({"records": builds, "renderer": renderer}),
        text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


def build_page_summary(page):
    return re.search(r'<p class="note-subtitle">(.*?)</p>', page, re.S).group(1)


def build_page_proof_disclosure(page):
    opening = ('<details class="build-section proof-disclosure"><summary id="proof-title">'
               "Full proof and delivery history</summary>")
    disclosure = page[page.index(opening):]
    return disclosure[:disclosure.index('<p class="operator-link">')]


class BlockedExplanationTest(unittest.TestCase):
    def test_fixtures_hold_one_case_per_category(self):
        self.assertEqual(
            sorted(case["expected"]["category"] for case in blocked_cases()),
            sorted([
                "authentication_expired", "quota_exhausted", "scope_denied",
                "approval_stale", "verification_failed", "service_offline",
                "external_effect_uncertain", "unknown",
            ]))

    def test_each_fixture_projects_its_category_and_plain_copy(self):
        for case in blocked_cases():
            with self.subTest(case=case["name"]):
                explanation = project_blocked_case(case)["recovery"]["explanation"]
                expected = case["expected"]
                self.assertEqual(explanation["category"], expected["category"])
                self.assertEqual(
                    explanation["diagnostic"]["recorded_reason"],
                    case["mission"]["blocked_reason"])
                self.assertEqual(explanation["diagnostic"]["code"], expected["code"])
                copy = " ".join([
                    *(explanation[field] for field in PRIMARY_COPY),
                    explanation["next_action"]["label"],
                ])
                for fragment in expected["copy"]:
                    self.assertIn(fragment, copy)
                for field in PRIMARY_COPY:
                    self.assertIsNone(
                        CODE_TOKEN.search(explanation[field]),
                        f"{field} shows a code token: {explanation[field]}")
                if expected["category"] in ("verification_failed", "unknown"):
                    for claim in ("passed", "merged"):
                        self.assertNotIn(claim, copy.lower())

    def test_next_action_binds_to_server_eligibility(self):
        for case in blocked_cases():
            with self.subTest(case=case["name"]):
                detail = project_blocked_case(case)
                explanation = detail["recovery"]["explanation"]
                next_action = explanation["next_action"]
                action = detail["recovery"].get("action")
                self.assertEqual(next_action["kind"], case["expected"]["next_action"])
                self.assertEqual(
                    explanation["retry_repeats"], case["expected"]["retry_repeats"])
                self.assertEqual(explanation["diagnostic"]["recovery_action"], action)
                if next_action["kind"] == "recovery_action":
                    self.assertIsNotNone(action)
                    self.assertEqual(next_action["action"], action)
                    self.assertIsNotNone(explanation["retry_repeats"])
                else:
                    self.assertNotIn("action", next_action)
                    self.assertIsNone(explanation["retry_repeats"])
                if next_action["kind"] == "decision":
                    self.assertEqual(
                        next_action["decision_id"],
                        case["open_decision"]["decision_id"])
                if explanation["category"] == "external_effect_uncertain":
                    # The server recorded a retry, but an uncertain effect
                    # must be re-read before anything repeats.
                    self.assertEqual(action, "retry_pipeline")
                    self.assertEqual(next_action["kind"], "reconcile")
                    self.assertIs(next_action["repeatable"], False)
                if explanation["category"] in ("approval_stale", "scope_denied"):
                    self.assertEqual(next_action["kind"], "replan")

    def test_explanation_leaves_recorded_recovery_and_state_detail_unchanged(self):
        for case in blocked_cases():
            with self.subTest(case=case["name"]):
                detail = project_blocked_case(case)
                self.assertEqual({
                    "reason": detail["recovery"]["reason"],
                    "hint": detail["recovery"]["hint"],
                    "state_detail": detail["state_detail"],
                }, case["unchanged"])

    def test_evidence_comes_only_from_recorded_fields(self):
        for case in blocked_cases():
            with self.subTest(case=case["name"]):
                row = case["mission"]
                evidence = project_blocked_case(case)["recovery"]["explanation"][
                    "diagnostic"]["evidence"]
                expected = [
                    *([{"kind": "pull_request", "label": "Delivered pull request",
                        "url": row["pull_request_url"]}]
                      if row.get("pull_request_url") else []),
                    *([{"kind": "run", "label": "Recorded run",
                        "reference": row["run_id"]}] if row.get("run_id") else []),
                    {"kind": "explanation", "label": "Recorded Build explanation",
                     "url": "/api/v1/builds/M-1/explanation"},
                ]
                self.assertEqual(evidence, expected)

    def test_unblocked_builds_have_no_explanation(self):
        finished = project_build_detail({
            **mission("MERGED"), "merged": True, "run_id": "R-1",
            "pull_request_url": "https://github.com/acme/app/pull/1",
            "blocked_reason": "stale verification failed text",
        })
        self.assertEqual(finished["state"], FINISHED)
        self.assertIsNone(finished["recovery"]["explanation"])
        running = project_build_detail(mission("RUNNING", run_id="R-2"))
        self.assertIsNone(running["recovery"]["explanation"])

    def test_unsupported_server_action_is_not_offered_as_a_repeat(self):
        detail = project_build_detail(mission(
            "FAILED", blocked_reason="The worker exited without a result.",
            recovery_hint={"recommended_action": "cancel", "reason": "Cancel."}))
        explanation = detail["recovery"]["explanation"]
        self.assertEqual(detail["recovery"]["action"], "cancel")
        self.assertEqual(explanation["next_action"]["kind"], "not_recorded")
        self.assertIsNone(explanation["retry_repeats"])
        self.assertEqual(explanation["diagnostic"]["recovery_action"], "cancel")

    def test_web_renders_explanation_and_binds_button_to_eligible_action(self):
        cases = blocked_cases()
        builds = [project_blocked_case(case) for case in cases]
        harness = """
const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const { renderBlockedExplanation } = await import(process.argv[1]);
const actions = {
  retry_run: { label: "Retry Build" },
  retry_pipeline: { label: "Resume verification" },
  retry_delivery: { label: "Retry delivery" },
};
const builds = JSON.parse(Buffer.concat(chunks).toString("utf8"));
process.stdout.write(JSON.stringify(builds.map((build) => renderBlockedExplanation(build, actions))));
"""
        result = subprocess.run(
            ["node", "--input-type=module", "-e", harness, WORK_BUILDS_JS.as_uri()],
            input=json.dumps(builds), text=True, capture_output=True, check=True)
        rendered = json.loads(result.stdout)
        for case, build, markup in zip(cases, builds, rendered):
            with self.subTest(case=case["name"]):
                explanation = build["recovery"]["explanation"]
                for field in PRIMARY_COPY:
                    self.assertIn(escape_build_html(explanation[field]), markup)
                self.assertIn(escape_build_html(explanation["next_action"]["label"]), markup)
                for heading in ("What happened", "What is safe",
                                "Needs attention", "Next action"):
                    self.assertIn(f"<dt>{heading}</dt>", markup)
                details = re.findall(r"<details\b.*?</details>", markup, re.S)
                self.assertEqual(len(details), 1)
                self.assertIn("<summary>Details for support</summary>", details[0])
                self.assertIn(escape_build_html(case["mission"]["blocked_reason"]), details[0])
                self.assertIn(escape_build_html(case["expected"]["code"] or "Not recorded"),
                              details[0])
                self.assertNotIn(escape_build_html(case["mission"]["blocked_reason"]),
                                 markup.replace(details[0], ""))
                self.assertNotRegex(markup, r"onclick|tabindex|role=\"button\"")
                if explanation["next_action"]["kind"] == "recovery_action":
                    self.assertEqual(markup.count('id="build-recovery-action"'), 1)
                    self.assertIn(
                        f'data-recovery-action="{build["recovery"]["action"]}"', markup)
                else:
                    self.assertNotIn("build-recovery-action", markup)
                if explanation["category"] == "external_effect_uncertain":
                    self.assertNotIn("<button", markup)
                    self.assertIn("Nothing repeats until", markup)
                    self.assertIn("re-reads the outcome", markup)

    def test_build_page_summary_prefers_plain_explanation_over_code(self):
        cases = blocked_cases()
        failed = [project_blocked_case(case) for case in cases]
        reason_only = {**failed[0], "recovery": {
            **failed[0]["recovery"], "explanation": None}}
        finished = project_build_detail({
            **mission("MERGED"), "merged": True, "run_id": "R-1",
            "pull_request_url": "https://github.com/acme/app/pull/1"})
        self.assertIsNone(finished["recovery"]["reason"])
        pages = render_build_pages([*failed, reason_only, finished])
        for case, build, page in zip(cases, failed, pages):
            with self.subTest(case=case["name"]):
                explanation = build["recovery"]["explanation"]
                summary = build_page_summary(page)
                self.assertEqual(summary, escape_shared_html(explanation["what_happened"]))
                self.assertIsNone(CODE_TOKEN.search(summary))
                self.assertNotIn(case["mission"]["blocked_reason"], summary)
                if case["expected"]["code"]:
                    self.assertNotEqual(summary, case["expected"]["code"])
                proof = build_page_proof_disclosure(page)
                self.assertIn(escape_build_html(case["mission"]["blocked_reason"]), proof)
                self.assertIn(escape_build_html(case["expected"]["code"] or ""), proof)
        self.assertEqual(build_page_summary(pages[-2]),
                         escape_shared_html(reason_only["recovery"]["reason"]))
        self.assertEqual(build_page_summary(pages[-1]),
                         escape_shared_html(finished["state_detail"]))

    def test_work_build_detail_routes_blocked_builds_through_explanation(self):
        source = (WORK_BUILDS_JS.parent / "work.js").read_text(encoding="utf-8")
        self.assertIn("renderBlockedExplanation(build, BUILD_RECOVERY_ACTIONS)", source)
        self.assertIn(
            "build.recovery.explanation.next_action?.label : build.recovery.reason",
            source)
        self.assertIn('id="recovery-title"', source)


#: One synthetic blocked record per named failure kind, with what each part
#: of the explanation must mean: what happened, what Agent OS will do, and
#: what the owner can do. Patterns are matched case-insensitively against
#: only that part of the rendered explanation.
RECOVERY_MEANING_MATRIX = (
    {"kind": "external_effect_uncertain", "next_action": "reconcile",
     "mission": mission(
         "VERIFYING", run_id="R-matrix-uncertain",
         blocked_reason=("Build pipeline interrupted. Agent OS could not "
                         "confirm whether the verification selection record "
                         "was saved. Nothing was replayed."),
         recovery_hint={"recommended_action": "retry_pipeline",
                        "reason": "Build pipeline interrupted.",
                        "interruption": {"stage": "verification_selection",
                                         "uncertain": True, "attempts": 2}}),
     "happened": (r"\binterrupted\b",
                  r"(cannot|could not) confirm whether .*took effect"),
     "agent_os": (r"will not repeat\b.*\buntil it re-reads the outcome",),
     "owner": (r"\bunconfirmed\b", r"check the recorded evidence",
               r"instead of repeating it yourself")},
    {"kind": "approval_stale", "next_action": "replan",
     "mission": mission(
         "RECOVERY_REQUIRED",
         blocked_reason="base_moved: main advanced after the plan was approved.",
         recovery_hint={"recommended_action": "replan",
                        "reason": "Replan against the new base."}),
     "happened": (r"approval no longer matches", r"changed after you approved"),
     "agent_os": (r"will not reuse the old approval",),
     "owner": (r"\brevise the plan\b", r"\bnew approval\b")},
    {"kind": "scope_denied", "next_action": "replan",
     "mission": mission(
         "FAILED", run_id="R-matrix-scope",
         blocked_reason=("structure_growth_budget_exceeded: agentos/service.py "
                         "grew past its line budget."),
         recovery_hint={"recommended_action": "replan",
                        "reason": "Replan with a larger budget."}),
     "happened": (r"outside the approved scope", r"\bsize limit\b",
                  r"\bstopped\b"),
     "agent_os": (r"will not widen the scope on its own",),
     "owner": (r"revise the plan to allow those changes", r"\bnew approval\b")},
    {"kind": "authentication_expired", "next_action": "recovery_action",
     "mission": mission(
         "FAILED", run_id="R-matrix-auth",
         blocked_reason="GitHub authentication was refused: the stored token expired.",
         recovery_hint={"recommended_action": "retry_run",
                        "reason": "The run can start again."}),
     "happened": (r"\bsign-in\b", r"\b(expired|refused)\b", r"\bstopped\b"),
     "agent_os": (r"will not (start|run|retry|repeat)\b.*\bon its own",),
     "owner": (r"\brenew the sign-in\b", r"\bretry build\b")},
    {"kind": "quota_exhausted", "next_action": "recovery_action",
     "mission": mission(
         "RECOVERY_REQUIRED", run_id="R-matrix-quota",
         blocked_reason="http_429: the model provider rate limit was reached.",
         recovery_hint={"recommended_action": "retry_run",
                        "reason": "The run can start again later."}),
     "happened": (r"\b(usage|rate) limit\b", r"\bpaused\b"),
     "agent_os": (r"\bkeep the work paused\b",
                  r"will not (start|run|retry|repeat)\b.*\bon its own"),
     "owner": (r"wait for the limit to reset", r"\badd capacity\b")},
    {"kind": "service_offline", "next_action": "recovery_action",
     "mission": mission(
         "RECOVERY_REQUIRED", run_id="R-matrix-offline",
         blocked_reason="Supervisor died while the run was in progress.",
         recovery_hint={"recommended_action": "retry_run",
                        "reason": "The run can start again."}),
     "happened": (r"\blost contact\b", r"\bstopped\b"),
     "agent_os": (r"will not (start|run|retry|repeat)\b.*\bon its own",),
     "owner": (r"check that the service\b.*\bis reachable",)},
    {"kind": "verification_failed", "next_action": "recovery_action",
     "mission": mission(
         "RECOVERY_REQUIRED", run_id="R-matrix-verify",
         blocked_reason="Pre-landing gate failed: the billing tests did not pass.",
         recovery_hint={"recommended_action": "retry_pipeline",
                        "reason": "Repair the failing checks and retry."}),
     "happened": (r"required check failed", r"before landing"),
     "agent_os": (r"will not land this change\b.*\bcheck fails",),
     "owner": (r"fix the failing check", r"\brevise the plan\b",
               r"\bresume verification\b")},
)


def explanation_parts(explanation):
    """Split a rendered explanation into its three owner-facing answers."""
    sentences = re.split(r"(?<=\.)\s+", explanation["needs_attention"].strip())
    return {
        "happened": explanation["what_happened"],
        "agent_os": " ".join(s for s in sentences if s.startswith("Agent OS ")),
        "owner": " ".join([
            *(s for s in sentences if not s.startswith("Agent OS ")),
            explanation["next_action"]["label"],
        ]),
    }


class RecoveryMeaningMatrixTest(unittest.TestCase):
    """Every named failure kind says what happened, what Agent OS will do,
    and what the owner can do next."""

    def test_matrix_names_every_failure_kind_once(self):
        self.assertEqual(
            sorted(case["kind"] for case in RECOVERY_MEANING_MATRIX),
            sorted(["external_effect_uncertain", "approval_stale",
                    "scope_denied", "authentication_expired",
                    "quota_exhausted", "service_offline",
                    "verification_failed"]))

    def test_each_kind_states_all_three_answers(self):
        seen = {part: set() for part in ("happened", "agent_os", "owner")}
        for case in RECOVERY_MEANING_MATRIX:
            with self.subTest(kind=case["kind"]):
                detail = project_build_detail(case["mission"])
                explanation = detail["recovery"]["explanation"]
                self.assertIsNotNone(explanation)
                self.assertEqual(explanation["category"], case["kind"])
                self.assertEqual(
                    explanation["next_action"]["kind"], case["next_action"])
                parts = explanation_parts(explanation)
                self.assertRegex(parts["agent_os"], r"^Agent OS will ")
                self.assertNotRegex(parts["happened"], r"Agent OS will ")
                for part in seen:
                    for meaning in case[part]:
                        self.assertRegex(
                            parts[part], re.compile(meaning, re.I),
                            f"{case['kind']} {part} lacks {meaning!r}")
                    self.assertIsNone(
                        CODE_TOKEN.search(parts[part]),
                        f"{case['kind']} {part} shows a code token")
                    seen[part].add(parts[part])
        for part, texts in seen.items():
            self.assertEqual(len(texts), len(RECOVERY_MEANING_MATRIX),
                             f"{part} is not specific to each kind")


def claims(**statuses):
    names = ("candidate", "verified", "independently_reviewed",
             "pull_request", "merged", "deployed", "owner_accepted")
    return {name: {"status": statuses.get(name, "not_recorded")}
            for name in names}


MESSAGE_FIELDS = ("consequence", "completion_level", "billed_party", "recovery")


class BuildMessageTest(unittest.TestCase):
    def test_every_product_state_has_a_complete_message(self):
        details = {
            BUILDING: project_build_detail(mission("RUNNING")),
            NEEDS_YOU: project_build_detail(
                mission("RUNNING"),
                open_decisions=[{"decision_id": "D-1", "mission_id": "M-1",
                                 "options": ["small", "large"]}]),
            READY_TO_REVIEW: project_build_detail(mission("DRAFT_READY")),
            FINISHED: project_build_detail(mission("MERGED", merged=True)),
            COULD_NOT_FINISH: project_build_detail(mission(
                "FAILED", blocked_reason="The worker exited without a result.")),
            STOPPED: project_build_detail(mission("CANCELLED")),
        }
        self.assertEqual(sorted(details), sorted(PRODUCT_STATES))
        consequences = set()
        for state, detail in details.items():
            with self.subTest(state=state):
                self.assertEqual(detail["state"], state)
                message = detail["message"]
                self.assertEqual(tuple(message), MESSAGE_FIELDS)
                self.assertTrue(message["consequence"])
                for field in MESSAGE_FIELDS[1:]:
                    self.assertTrue(message[field]["text"])
                consequences.add(message["consequence"])
        self.assertEqual(len(consequences), len(PRODUCT_STATES))

    def test_completion_level_is_the_highest_confirmed_level(self):
        merged = project_build_detail(mission(
            "MERGED", merged=True, outcome_receipt={
                "claims": claims(candidate="confirmed", verified="confirmed",
                                 pull_request="confirmed", merged="confirmed"),
                "requested_delivery": {"endpoint": "live",
                                       "remaining": ["deployed"]},
            }))["message"]["completion_level"]
        self.assertEqual(merged["level"], "merged")
        self.assertEqual(merged["still_needed"], ["deployed"])
        self.assertEqual(
            merged["text"], "Highest confirmed level: Merged. Still needed: deployed.")
        delivered = project_build_detail(mission(
            "DRAFT_READY", outcome_receipt={
                "claims": claims(candidate="confirmed", verified="confirmed",
                                 independently_reviewed="confirmed",
                                 pull_request="confirmed"),
            }))["message"]["completion_level"]
        self.assertEqual((delivered["level"], delivered["still_needed"]),
                         ("delivered", []))
        empty = project_build_detail(mission("RUNNING"))["message"]["completion_level"]
        self.assertEqual((empty["level"], empty["text"]),
                         (None, "No completion level is confirmed yet."))

    def test_completion_level_follows_the_declared_order(self):
        order = ("candidate", "verified", "reviewed", "delivered",
                 "merged", "deployed", "accepted")
        for index, level in enumerate(order):
            with self.subTest(level=level):
                message = build_message(
                    state="finished",
                    levels={key: "confirmed" for key in order[:index + 1]},
                    still_needed=(), routes={}, recovery=None)
                self.assertEqual(message["completion_level"]["level"], level)
        failed = build_message(
            state="finished", levels={"candidate": "confirmed", "verified": "failed"},
            still_needed=(), routes={}, recovery=None)
        self.assertEqual(failed["completion_level"]["level"], "candidate")

    def test_billed_party_names_each_slot_payment_route(self):
        detail = project_build_detail(mission("RUNNING", mission={"engine_mix": {
            "planning": "claude", "execution": "grok", "execution_mode": "explicit",
            "execution_fallback_reason": None, "review": None, "review_mode": "auto",
        }}))
        billed = detail["message"]["billed_party"]
        self.assertEqual(billed["slots"], {
            "planning": "provider_allowance", "execution": "api_charges",
            "review": "unknown"})
        self.assertEqual(billed["agentos_charges"], "none (self_hosted)")
        self.assertEqual(billed["infrastructure"], "host costs, not measured")
        self.assertEqual(billed["text"], (
            "Planning: provider_allowance. Execution: api_charges. "
            "Review: unknown. Agent OS charges: none (self_hosted). "
            "Infrastructure: host costs, not measured."))

    def test_recovery_reuses_the_blocked_explanation_next_action(self):
        for case in blocked_cases():
            with self.subTest(case=case["name"]):
                detail = project_blocked_case(case)
                next_action = detail["recovery"]["explanation"]["next_action"]
                recovery = detail["message"]["recovery"]
                self.assertEqual(recovery, {
                    "needed": True, "next_action": next_action,
                    "text": next_action["label"]})
                if case["expected"]["category"] == "external_effect_uncertain":
                    self.assertEqual(recovery["next_action"]["kind"], "reconcile")
                    self.assertIs(recovery["next_action"]["repeatable"], False)
                if recovery["next_action"]["kind"] == "recovery_action":
                    self.assertEqual(recovery["next_action"]["action"],
                                     detail["recovery"]["action"])

    def test_recovery_never_offers_an_ungranted_retry(self):
        detail = project_build_detail(mission(
            "FAILED", blocked_reason="The worker exited without a result.",
            recovery_hint={"recommended_action": "cancel", "reason": "Cancel."}))
        recovery = detail["message"]["recovery"]
        self.assertEqual(recovery["next_action"]["kind"], "not_recorded")
        self.assertNotIn("action", recovery["next_action"])

    def test_unblocked_builds_need_no_recovery(self):
        for detail in (project_build_detail(mission("RUNNING", run_id="R-2")),
                       project_build_detail(mission("MERGED", merged=True))):
            with self.subTest(state=detail["state"]):
                self.assertEqual(detail["message"]["recovery"], {
                    "needed": False, "next_action": None,
                    "text": "No recovery is needed."})


#: Mirrors BUILD_RECOVERY_ACTIONS labels in agentos/web/work.js.
RECOVERY_STEP_LABELS = {
    "retry_run": "Retry Build",
    "retry_pipeline": "Resume verification",
    "retry_delivery": "Retry delivery",
}
BARE_RECOVERY_COPY = (
    '">Recovery</h2>', "(Recovery, below)", "Review the recovery options below.")


def product_state_details():
    return {
        BUILDING: project_build_detail(mission("RUNNING")),
        NEEDS_YOU: project_build_detail(
            mission("RUNNING"),
            open_decisions=[{"decision_id": "D-1", "mission_id": "M-1",
                             "options": ["small", "large"]}]),
        READY_TO_REVIEW: project_build_detail(mission("DRAFT_READY")),
        FINISHED: project_build_detail(mission("MERGED", merged=True)),
        COULD_NOT_FINISH: project_build_detail(mission(
            "FAILED", blocked_reason="The worker exited without a result.")),
        STOPPED: project_build_detail(mission("CANCELLED")),
    }


def build_page_message_section(page):
    match = re.search(
        r'<section class="build-section" aria-labelledby="build-message-title">.*?</section>',
        page, re.S)
    return match.group(0) if match else None


def build_page_recovery_heading(page):
    match = re.search(r'<h2 id="recovery-title">(.*?)</h2>', page, re.S)
    return match.group(1) if match else None


def render_explanation_next_actions(actions):
    """Render the What happened panel's Next action line for each recovery
    action, with the labels work.js passes from BUILD_RECOVERY_ACTIONS."""
    source = (WORK_BUILDS_JS.parent / "work.js").read_text(encoding="utf-8")
    start = source.index("const BUILD_RECOVERY_ACTIONS = {")
    labels = source[start:source.index("\n};\n", start) + 3]
    harness = """
const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const { renderBuildExplanation } = await import(process.argv[1]);
const { actions, labels } = JSON.parse(Buffer.concat(chunks).toString("utf8"));
const BUILD_RECOVERY_ACTIONS = new Function(`${labels}\\nreturn BUILD_RECOVERY_ACTIONS;`)();
process.stdout.write(JSON.stringify(actions.map((action) => renderBuildExplanation({
  state: "Couldn’t finish",
  now: { next_action: { kind: "recovery_action", action, detail: "Recorded hint." } },
}, BUILD_RECOVERY_ACTIONS))));
"""
    explanation_js = WORK_BUILDS_JS.parent / "work-build-explanation.js"
    result = subprocess.run(
        ["node", "--input-type=module", "-e", harness, explanation_js.as_uri()],
        input=json.dumps({"actions": actions, "labels": labels}),
        text=True, capture_output=True, check=True)
    return [re.search(r"<dt>Next action</dt><dd>(.*?)</dd>", markup).group(1)
            for markup in json.loads(result.stdout)]


class BuildMessagePageTest(unittest.TestCase):
    """The Build page shows the served message and names each recovery step."""

    def assert_message_section(self, page, message):
        section = build_page_message_section(page)
        self.assertIsNotNone(section)
        self.assertIn('<h2 id="build-message-title">What this means</h2>', section)
        self.assertIn('<dl class="build-facts">', section)
        for label, text in (
                ("Consequence", message["consequence"]),
                ("Completion level", message["completion_level"]["text"]),
                ("Billed party", message["billed_party"]["text"]),
                ("Recovery step", message["recovery"]["text"])):
            self.assertIn(
                f"<div><dt>{label}</dt><dd>{escape_build_html(text)}</dd></div>",
                section)
        # The meaning follows the Next action section on the page.
        self.assertLess(page.index('id="build-next-action"'), page.index(section))

    def test_each_product_state_page_shows_its_message(self):
        details = product_state_details()
        self.assertEqual(sorted(details), sorted(PRODUCT_STATES))
        pages = render_build_pages(list(details.values()))
        for (state, detail), page in zip(details.items(), pages):
            with self.subTest(state=state):
                self.assertEqual(detail["state"], state)
                self.assert_message_section(page, detail["message"])
                for copy in BARE_RECOVERY_COPY:
                    self.assertNotIn(copy, page)

    def test_payload_without_message_shows_no_message_section(self):
        details = list(product_state_details().values())
        without = [{key: value for key, value in detail.items() if key != "message"}
                   for detail in details]
        for page in render_build_pages(without):
            self.assertIsNone(build_page_message_section(page))
            self.assertNotIn("What this means", page)
            self.assertNotIn("build-message-title", page)

    def test_recovery_headings_name_the_step(self):
        cases = blocked_cases()
        builds = [project_blocked_case(case) for case in cases]
        running = project_build_detail(mission("RUNNING"))
        # Older payloads: no explanation or message, and nothing nameable.
        retry_only = {
            **{key: value for key, value in running.items() if key != "message"},
            "recovery": {"reason": "Execution could not start.",
                         "hint": "Try starting the Build again.",
                         "action": "retry_run", "explanation": None}}
        hint_only = {
            **{key: value for key, value in running.items() if key != "message"},
            "recovery": {"reason": None, "hint": "Check the host.",
                         "action": None, "explanation": None}}
        pages = render_build_pages([*builds, retry_only, hint_only])
        expected = []
        for build in builds:
            action = build["recovery"].get("action")
            step = (RECOVERY_STEP_LABELS[action] if action in RECOVERY_STEP_LABELS
                    else build["recovery"]["explanation"]["next_action"]["label"])
            expected.append(f"Recovery: {step}")
        expected += ["Recovery: Retry Build", "Recovery: no step recorded"]
        names = [case["name"] for case in cases] + ["retry_only", "hint_only"]
        seen = set()
        for name, page, heading in zip(names, pages, expected):
            with self.subTest(case=name):
                self.assertEqual(build_page_recovery_heading(page),
                                 escape_shared_html(heading))
                seen.add(heading)
                for copy in BARE_RECOVERY_COPY:
                    self.assertNotIn(copy, page)
        for step in ("Retry Build", "Resume verification", "Retry delivery"):
            self.assertIn(f"Recovery: {step}", seen)
        # Without a message, the Next action falls back to the named heading.
        self.assertIn("<p>Recovery: no step recorded</p>", pages[-1])

    def test_next_action_falls_back_to_the_message_recovery_text(self):
        detail = project_build_detail(mission("RUNNING"))
        message = {**detail["message"], "recovery": {
            "needed": True, "next_action": None, "text": "Ask support to re-read the run."}}
        page, = render_build_pages([{**detail, "message": message, "recovery": {
            "reason": None, "hint": "Check the host.", "action": None,
            "explanation": None}}])
        next_action = re.search(
            r'<h2 id="build-next-action">Next action</h2>\s*<p>(.*?)</p>', page, re.S)
        self.assertEqual(next_action.group(1), "Ask support to re-read the run.")
        self.assertEqual(build_page_recovery_heading(page), "Recovery: no step recorded")

    def test_explanation_next_action_points_to_the_named_heading(self):
        actions = list(RECOVERY_STEP_LABELS)
        lines = render_explanation_next_actions(actions)
        builds = []
        for action in actions:
            builds.append({**project_build_detail(mission("RUNNING")), "recovery": {
                "reason": "Execution stopped.", "hint": None, "action": action,
                "explanation": None}})
        pages = render_build_pages(builds)
        for action, line, page in zip(actions, lines, pages):
            with self.subTest(action=action):
                step = RECOVERY_STEP_LABELS[action]
                self.assertEqual(
                    line, f"{step} (Recovery: {step}, below). Recorded hint.")
                heading = build_page_recovery_heading(page)
                self.assertEqual(heading, f"Recovery: {step}")
                self.assertIn(f"({heading}, below)", line)
                self.assertNotIn("(Recovery, below)", line)


IOS_ROOT =pathlib.Path(__file__).parents[1] / "apps" / "ios" / "AgentOS"
NATIVE_EXPLANATION_STRUCTS = {
    "explanation": "ProductRecoveryExplanation",
    "next_action": "ProductRecoveryNextAction",
    "diagnostic": "ProductRecoveryDiagnostic",
    "evidence": "ProductRecoveryEvidence",
}
NATIVE_RECOVERY_COMMANDS = {
    "retry_run": "retryRun",
    "retry_pipeline": "retryPipeline",
    "retry_delivery": "retryDelivery",
}


def swift_camel(key):
    return re.sub(r"_(\w)", lambda match: match.group(1).upper(), key)


def swift_between(source, start, end):
    return source[source.index(start):source.index(end, source.index(start))]


def native_button_command(recovery):
    next_action = recovery["explanation"]["next_action"]
    if next_action["kind"] != "recovery_action":
        return None
    if next_action.get("repeatable") is False:
        return None
    if next_action.get("action") != recovery.get("action"):
        return None
    return NATIVE_RECOVERY_COMMANDS.get(next_action["action"])


class NativeBlockedExplanationContractTest(unittest.TestCase):
    """The native Build detail renders the server's recovery.explanation."""

    @classmethod
    def setUpClass(cls):
        cls.models = (IOS_ROOT / "Models" / "ProductModels.swift").read_text("utf-8")
        consumer = (IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text("utf-8")
        cls.detail = swift_between(
            consumer, "private struct ProductBuildDetailView",
            "private func presentPendingDecisionIfNeeded")
        cls.section = swift_between(
            cls.detail, "private func recoverySection(", "private func recoveryLine(")
        cls.next_action = swift_between(
            cls.detail, "private func recoveryNextAction(",
            "private func recoverySupportDetails(")
        cls.support = cls.detail[cls.detail.index("private func recoverySupportDetails("):]
        cls.recoveries = [
            (case, project_blocked_case(case)["recovery"]) for case in blocked_cases()]

    def struct_body(self, name):
        return swift_between(self.models, f"nonisolated struct {name}:", "\n}\n") + "\n"

    def assert_optional_properties(self, struct, payload):
        body = self.struct_body(struct)
        for key in payload:
            self.assertRegex(
                body, rf"\n    var {swift_camel(key)}: [\w\[\]]+\?\n",
                f"{struct} lacks optional {swift_camel(key)} for {key}")

    def test_models_declare_every_emitted_key_as_optional(self):
        recovery = self.struct_body("ProductRecovery")
        self.assertIn("var explanation: ProductRecoveryExplanation?", recovery)
        self.assertIn("var action: String?", recovery)
        for case, payload in self.recoveries:
            with self.subTest(case=case["name"]):
                explanation = payload["explanation"]
                diagnostic = explanation["diagnostic"]
                self.assert_optional_properties("ProductRecoveryExplanation", explanation)
                self.assert_optional_properties(
                    "ProductRecoveryNextAction", explanation["next_action"])
                self.assert_optional_properties("ProductRecoveryDiagnostic", diagnostic)
                for item in diagnostic["evidence"]:
                    self.assert_optional_properties("ProductRecoveryEvidence", item)
        for struct in NATIVE_EXPLANATION_STRUCTS.values():
            stored = re.findall(r"\n    var \w+: [^\n{]+\n", self.struct_body(struct))
            self.assertTrue(stored)
            for declaration in stored:
                self.assertTrue(declaration.strip().endswith("?"), declaration)

    def test_plain_answers_render_in_order_and_codes_stay_in_support(self):
        branch = swift_between(
            self.section, "if let explanation = recovery.explanation {", "} else {")
        order = [
            'recoveryLine("What happened", explanation.whatHappened)',
            'recoveryLine("What is safe", explanation.safeWork)',
            'recoveryLine("Needs attention", explanation.needsAttention)',
            "recoveryNextAction(recovery, explanation.nextAction)",
            "recoverySupportDetails(recovery, explanation.diagnostic)",
        ]
        self.assertEqual([branch.index(line) for line in order],
                         sorted(branch.index(line) for line in order))
        self.assertIn('let label = next?.label ?? "Not recorded"', self.next_action)
        self.assertEqual(self.next_action.count('"Next action", label'), 3)
        self.assertNotIn("recovery.reason", branch)
        self.assertNotIn("recovery.hint", branch)
        self.assertIn("recovery.reason", self.support)
        self.assertIn("if let hint = recovery.hint", self.support)
        for case, payload in self.recoveries:
            with self.subTest(case=case["name"]):
                explanation = payload["explanation"]
                for field in (*PRIMARY_COPY, "next_action"):
                    self.assertTrue(explanation[field])
                self.assertTrue(explanation["next_action"]["label"])

    def test_support_disclosure_lists_diagnostics_and_evidence(self):
        self.assertIn('DisclosureGroup("Details for support")', self.support)
        for line in ('recoveryLine("Code", diagnostic?.code',
                     'recoveryLine("Recorded reason",\n'
                     "                         diagnostic?.recordedReason",
                     'recoveryLine("Recovery action",\n'
                     "                         diagnostic?.recoveryAction",
                     "ForEach(diagnostic?.evidence ?? [])",
                     '["http", "https"].contains(url.scheme?.lowercased() ?? "")',
                     "Link(item.label ?? raw, destination: url)",
                     "item.reference ?? item.url"):
            self.assertIn(line, self.support)
        self.assertIn('?? "Not recorded")', swift_between(
            self.detail, "private func recoveryLine(", "private func recoveryNextAction("))
        for case, payload in self.recoveries:
            with self.subTest(case=case["name"]):
                for item in payload["explanation"]["diagnostic"]["evidence"]:
                    linked = re.match(r"https?://", item.get("url") or "") is not None
                    self.assertEqual(linked, item["kind"] == "pull_request", item)
                    if item["kind"] == "run":
                        self.assertTrue(item["reference"])

    def test_only_the_eligible_server_action_becomes_a_button(self):
        for action, command in NATIVE_RECOVERY_COMMANDS.items():
            self.assertIn(f'case "{action}": return .{command}', self.next_action)
        self.assertIn('guard next?.kind == "recovery_action", next?.repeatable != false,\n'
                      "              let action = next?.action, action == recovery.action",
                      self.next_action)
        self.assertIn("if let command = recoveryCommand(recovery, next)", self.next_action)
        self.assertIn("await store.missionCommand(buildID, command)", self.next_action)
        self.assertIn('} else if next?.kind == "decision"', self.next_action)
        self.assertIn("decisionTarget = ProductDecisionTarget(id: decisionID)",
                      self.next_action)
        labels = {}
        for case, payload in self.recoveries:
            next_action = payload["explanation"]["next_action"]
            command = native_button_command(payload)
            with self.subTest(case=case["name"]):
                self.assertEqual(command is not None,
                                 case["expected"]["next_action"] == "recovery_action")
                if command:
                    labels[command] = next_action["label"]
                if next_action["kind"] == "decision":
                    self.assertEqual(next_action["decision_id"],
                                     case["open_decision"]["decision_id"])
                if case["expected"]["category"] == "external_effect_uncertain":
                    self.assertEqual(payload["action"], "retry_pipeline")
                    self.assertEqual(next_action["kind"], "reconcile")
                    self.assertIsNone(command)
        self.assertEqual(labels, {"retryRun": "Retry Build",
                                  "retryPipeline": "Resume verification",
                                  "retryDelivery": "Retry delivery"})

    def test_payload_without_explanation_keeps_reason_and_hint(self):
        fallback = swift_between(self.section, "} else {", "if let workID")
        self.assertIn("if let reason = recovery.reason, !reason.isEmpty {\n"
                      "                    Text(reason).font(.body)", fallback)
        self.assertIn("if let hint = recovery.hint, !hint.isEmpty {\n"
                      "                    Text(hint).font(.callout)"
                      ".foregroundStyle(DS.inkDim)", fallback)
        self.assertIn("|| recovery.reason?.isEmpty == false || recovery.hint?.isEmpty == false",
                      self.detail)
        server = (pathlib.Path(__file__).parents[1] / "tools"
                  / "verify_work_browser.py").read_text("utf-8")
        payload = swift_between(
            server, '"recovery": (', 'if state == "Couldn’t finish"')
        self.assertIn("Review the failed checks, revise the Work, and try again.", payload)
        self.assertNotIn("explanation", payload)


if __name__ == "__main__":
    unittest.main()
