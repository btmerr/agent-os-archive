import json
from pathlib import Path
import tempfile
import sys
import unittest

from types import SimpleNamespace
from unittest import mock

# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from factories import NativeGraphCase
from native_case import refuse_sqlite_graph

from agentos import choices_auditor
from agentos.oracle.transport import OracleError, OracleTurn
from agentos.service import MissionService


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class _Transport:
    def __init__(self, engine_id, response=None, error=None):
        self.engine_id = engine_id
        self.response = response or {"summary": "Worth a look.", "pushback": []}
        self.error = error
        self.calls = []

    def run_turn(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return OracleTurn(
            self.engine_id, "thread", json.dumps(self.response), 10, "")


def _audit_kwargs(transports, *, binding_review=None):
    return {
        "mission": {"goal": "g", "engine": "codex"},
        "mission_id": "mission-1",
        "mission_digest": "sha256:mission",
        "run_id": "run-1",
        "ledger_payload": {
            "schema": "executor-decision-ledger.v1", "entries": [],
            "no_decisions": True,
        },
        "ledger_id": "ledger-1",
        "ledger_digest": "sha256:ledger",
        "worktree_path": "/repo",
        "base_commit": "a" * 40,
        "head_commit": "b" * 40,
        "manifest": {"entries": [{"new_path": "agentos/x.py"}]},
        "manifest_digest": "sha256:manifest",
        "transports": transports,
        "binding_review": binding_review,
    }


class ChoicesAuditorTests(unittest.TestCase):
    @mock.patch.object(choices_auditor, "candidate_diff", return_value="+exact")
    def test_fresh_read_only_turn_excludes_executor_and_binding_reviewer(
        self, _diff,
    ):
        executor = _Transport("codex")
        reviewer = _Transport("claude")
        auditor = _Transport("grok", {
            "summary": "Two choices deserve scrutiny.",
            "pushback": [
                {"rank": 9, "text": "The generic role may hide ownership."},
                {"rank": 2, "text": "The retry assumption is not evidenced."},
            ],
        })
        result = choices_auditor.audit_choices(**_audit_kwargs(
            [executor, reviewer, auditor],
            binding_review={"id": "review-1", "reviewer_engine": "claude"},
        ))
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.auditor_engine, "grok")
        self.assertFalse(executor.calls)
        self.assertFalse(reviewer.calls)
        call = auditor.calls[0]
        self.assertIsNone(call["thread_id"])
        self.assertEqual(call["workdir"], Path("/repo"))
        self.assertIs(call["schema"], choices_auditor._RESPONSE_SCHEMA)
        self.assertIn("+exact", call["prompt"])
        self.assertIn("sha256:manifest", call["prompt"])
        self.assertIn("review-1", call["prompt"])
        self.assertEqual(result.prompt_ref["template"],
                         choices_auditor.CHOICES_AUDIT_TEMPLATE.ref())
        self.assertFalse(result.prompt_ref["diff_truncated"])
        self.assertEqual([item["rank"] for item in result.pushback], [1, 2])

    @mock.patch.object(choices_auditor, "candidate_diff", return_value="+exact")
    def test_pushback_is_consecutively_ranked_and_bounded(self, _diff):
        transport = _Transport("claude", {
            "summary": " " + "summary " * 500,
            "pushback": [
                {"rank": 100 - index, "text": f" item {index} "}
                for index in range(35)
            ],
        })
        result = choices_auditor.audit_choices(
            **_audit_kwargs([transport]))
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(result.pushback), 30)
        self.assertEqual(
            [item["rank"] for item in result.pushback], list(range(1, 31)))
        self.assertLessEqual(len(result.summary), 1_000)

    @mock.patch.object(choices_auditor, "candidate_diff", return_value="+exact")
    def test_malformed_and_transport_failures_degrade_with_bounded_provenance(
        self, _diff,
    ):
        malformed = _Transport("claude", {"wrong": []})
        failed = _Transport("grok", error=OracleError("oracle.turn_failed"))
        result = choices_auditor.audit_choices(
            **_audit_kwargs([malformed, failed]))
        self.assertEqual(result.status, "unavailable")
        self.assertIsNone(result.auditor_engine)
        self.assertEqual(
            [item["engine"] for item in result.attempts], ["claude", "grok"])
        self.assertEqual(result.attempts[0]["error_code"],
                         "choices.audit_shape_invalid")

    @mock.patch.object(choices_auditor, "candidate_diff", return_value="+exact")
    def test_prohibited_engines_are_never_fallbacks(self, _diff):
        codex = _Transport("codex")
        claude = _Transport("claude")
        result = choices_auditor.audit_choices(**_audit_kwargs(
            [codex, claude],
            binding_review={"id": "review", "reviewer_engine": "claude"},
        ))
        self.assertEqual(result.status, "unavailable")
        self.assertEqual(result.attempts, [])
        self.assertFalse(codex.calls)
        self.assertFalse(claude.calls)

    @mock.patch.object(
        choices_auditor, "candidate_diff",
        side_effect=OracleError("git.command_failed"),
    )
    def test_inspection_failure_is_an_explicit_unavailable_audit(self, _diff):
        result = choices_auditor.audit_choices(
            **_audit_kwargs([_Transport("claude")]))
        self.assertEqual(result.status, "unavailable")
        self.assertEqual(result.attempts[0]["engine"], "inspection")
        self.assertEqual(result.attempts[0]["error_code"],
                         "git.command_failed")


class ChoicesAuditRecordingTests(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.mission = self.graph.put_node(
            "Mission", {"goal": "g", "engine": "codex"},
            {"creator": "oracle"})
        # The native store checks the binding: the Run names its mission and
        # the ledger names its run.
        self.run = self.graph.put_node(
            "Run", {"engine": "codex", "run_dir": self.tmp.name},
            {"creator": "agentos", "mission": self.mission.id})
        self.graph.put_edge(self.mission.id, self.run.id, "executed_as")
        self.ledger = self.graph.put_node(
            "Evidence", {"schema": "executor-decision-ledger.v1", "run": self.run.id},
            {"creator": "agentos"})
        self.graph.put_edge(self.run.id, self.ledger.id, "produced")
        self.review = self.graph.put_node(
            "Review", {"reviewer_engine": "claude", "head_commit": "b" * 40,
                       "manifest_digest": "sha256:manifest"},
            {"creator": "overseer"})
        self.graph.put_edge(self.run.id, self.review.id, "reviewed_by")
        self.service = SimpleNamespace(graph=self.graph, transports={})
        self.allocation = SimpleNamespace(worktree_path=self.tmp.name)


    @mock.patch.object(choices_auditor, "audit_choices")
    def test_exact_identity_is_bound_and_repeated_recording_is_idempotent(
        self, audit,
    ):
        audit.return_value = choices_auditor.AuditResult(
            "completed", "grok", "summary", [{"rank": 1, "text": "question"}],
            [{"engine": "grok", "status": "completed"}],
            {"template": choices_auditor.CHOICES_AUDIT_TEMPLATE.ref()},
        )
        kwargs = {
            "base_commit": "a" * 40, "head_commit": "b" * 40,
            "manifest_digest": "sha256:manifest",
            "manifest_payload": {"entries": []},
            "binding_review": self.review,
        }
        first = MissionService._record_choices_audit(
            self.service, self.mission, self.run, self.allocation,
            self.ledger, **kwargs)
        second = MissionService._record_choices_audit(
            self.service, self.mission, self.run, self.allocation,
            self.ledger, **kwargs)
        self.assertEqual(first.id, second.id)
        self.assertEqual(audit.call_count, 1)
        payload = first.payload
        self.assertEqual(payload["run_id"], self.run.id)
        self.assertEqual(payload["decision_ledger_id"], self.ledger.id)
        self.assertEqual(payload["decision_ledger_digest"], self.ledger.digest)
        self.assertEqual(payload["base_commit"], "a" * 40)
        self.assertEqual(payload["head_commit"], "b" * 40)
        self.assertEqual(payload["manifest_digest"], "sha256:manifest")
        self.assertEqual(payload["auditor_engine"], "grok")
        self.assertEqual(payload["binding_review"]["id"], self.review.id)
        self.assertEqual(payload["binding_review"]["digest"], self.review.digest)
        self.assertTrue(payload["non_binding"])
        self.assertTrue(payload["read_only"])
        self.assertNotIn("approve", payload)
        self.assertNotIn("block", payload)

    def test_audit_fault_never_escapes_the_nonbinding_wrapper(self):
        with mock.patch.object(
            MissionService, "_record_choices_audit", side_effect=RuntimeError,
        ):
            self.assertIsNone(MissionService._attempt_choices_audit(
                self.service, self.mission, self.run, self.allocation,
                self.ledger, base_commit="a", head_commit="b",
                manifest_digest="m", manifest_payload={}))

    def test_no_decisions_skips_a_redundant_model_audit(self):
        ledger = SimpleNamespace(payload={"no_decisions": True, "entries": []})
        with mock.patch.object(
            MissionService, "_record_choices_audit",
        ) as record:
            result = MissionService._attempt_choices_audit(
                self.service, self.mission, self.run, self.allocation,
                ledger, base_commit="a", head_commit="b",
                manifest_digest="m", manifest_payload={})
        self.assertIsNone(result)
        record.assert_not_called()

    def test_unavailable_audit_renders_explicitly_for_operator_story(self):
        unavailable = self.graph.put_node(
            "Evidence", {
                "schema": "choices-audit.v1", "status": "unavailable",
                "summary": "No permitted auditor completed.",
                "attempts": [{"engine": "grok", "status": "failed",
                              "error_code": "oracle.turn_failed"}],
            }, {"creator": "choices-auditor"})
        item = choices_auditor.story_item(unavailable)
        self.assertIn("Choices audit unavailable (non-binding)", item["text"])
        self.assertIn("grok (oracle.turn_failed)", item["text"])

    @mock.patch.object(choices_auditor, "audit_choices")
    def test_detached_crash_gap_evidence_is_reattached_not_duplicated(self, audit):
        detached = self.graph.put_node(
            "Evidence", {
                "schema": "choices-audit.v1", "status": "unavailable",
                "run_id": self.run.id,
                "decision_ledger_id": self.ledger.id,
                "decision_ledger_digest": self.ledger.digest,
                "base_commit": "a" * 40, "head_commit": "b" * 40,
                "manifest_digest": "sha256:manifest",
            }, {"creator": "choices-auditor"})
        recorded = MissionService._record_choices_audit(
            self.service, self.mission, self.run, self.allocation, self.ledger,
            base_commit="a" * 40, head_commit="b" * 40,
            manifest_digest="sha256:manifest", manifest_payload={})
        self.assertEqual(recorded.id, detached.id)
        audit.assert_not_called()
        linked = [node for _, node in self.graph.neighbors(
            self.run.id, edge_type="produced", direction="out")]
        self.assertEqual(sum(node.id == detached.id for node in linked), 1)


if __name__ == "__main__":
    unittest.main()
