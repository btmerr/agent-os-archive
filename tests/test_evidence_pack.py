from pathlib import Path
import tempfile
import sys
import unittest

from unittest import mock

# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from factories import NativeGraphCase

from agentos.evidence import evidence_pack, render_markdown
from agentos.graph import GraphError
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


class EvidencePackTests(NativeGraphCase):

    def _seed(self):
        g = self.graph
        idea = g.put_node("Idea", {"text": "ship it"}, {"creator": "brian"})
        conversation = g.put_node(
            "Conversation",
            {"engine": "test",
             "turns": [{"role": "oracle", "text": "plan", "tokens": 9}]},
            {"creator": "oracle"})
        g.put_edge(conversation.id, idea.id, "derived_from")
        mission = g.put_node(
            "Mission",
            {"goal": "ship the widget", "why": "users want it",
             "outcome": "widget ships", "engine": "codex",
             "included_scope": ["widget"], "excluded_scope": ["docs"],
             "writable_paths": ["src"], "success_criteria": ["works"],
             "verification_commands": [["make", "test"]],
             "repository": {"slug": "o/r", "root": "/tmp/r",
                            "base_commit": "abc", "base_branch": "main"}},
            {"creator": "oracle", "conversation": conversation.id})
        g.put_edge(conversation.id, mission.id, "proposes")
        decision = g.put_node(
            "Decision",
            {"title": "approve?", "options": ["approve", "revise", "discard"],
             "mission_digest": mission.digest, "base_commit": "abc"},
            {"creator": "agentos"})
        g.put_edge(decision.id, mission.id, "decides")
        answer = g.put_node(
            "Answer",
            {"choice": "approve", "digest": mission.digest,
             "base_commit": "abc", "approver": "brian",
             "preflight_findings": [], "preflight_override": False},
            {"creator": "brian", "harness_version": "0.test"})
        g.put_edge(answer.id, decision.id, "answers")
        run = g.put_node("Run", {"engine": "codex"}, {"creator": "agentos"})
        g.put_edge(mission.id, run.id, "executed_as")
        usage = g.put_node(
            "Event", {"kind": "run.usage", "engine": "codex", "tokens": 7,
                      "cost_usd": 0.2},
            {"creator": "agentos"})
        g.put_edge(run.id, usage.id, "produced")
        ledger = g.put_node(
            "Evidence",
            {"schema": "executor-decision-ledger.v1",
             "entries": [
                 {"confidence": 22, "guess": "Reuse the evidence pack Run.",
                  "would_have_asked": "Should this be a top-level section?"},
                 {"confidence": 90, "guess": "Keep the graph schema stable.",
                  "would_have_asked": "Is an epoch cut intended?"},
             ],
             "no_decisions": False,
             "no_decisions_statement": None,
             "rendered_ledger": "EXECUTOR DECISION LEDGER\n...",
             "source_final_message_digest": "sha256:final",
             "executor_prompt_ref": {"template": {
                 "id": "executor.mission", "version": 6,
                 "digest": "sha256:template"}}},
            {"creator": "agentos"})
        g.put_edge(run.id, ledger.id, "produced")
        evidence = g.put_node(
            "Evidence",
            {"base_commit": "h1", "head_commit": "h2", "passed": True,
             "manifest_digest": "sha256:verification-manifest",
             "manifest": {"entries": [], "policy": {}},
             "observations": [{"argv": ["make", "test"], "exit_code": 0,
                               "duration_ms": 42}]},
            {"creator": "agentos"})
        g.put_edge(run.id, evidence.id, "produced")
        audit = g.put_node(
            "Evidence",
            {"schema": "choices-audit.v1", "status": "completed",
             "non_binding": True, "auditor_engine": "grok",
             "summary": "One choice deserves scrutiny.",
             "pushback": [{"rank": 1, "text": "Question the generic role."}],
             "manifest_digest": "sha256:audit-binding"},
            {"creator": "choices-auditor"})
        g.put_edge(run.id, audit.id, "produced")
        review = g.put_node(
            "Review",
            {"approve": False, "blockers": ["tests are vacuous"],
             "notes": "", "drift_reasons": [], "reviewer_engine": "claude",
             "fallback_from": None, "head_commit": "h2"},
            {"creator": "overseer"})
        g.put_edge(run.id, review.id, "reviewed_by")
        pr = g.put_node(
            "PullRequest", {"number": 3, "url": "https://x/pr/3",
                            "repository": "o/r", "head_commit": "h2",
                            "head_branch": "b", "is_draft": True},
            {"creator": "agentos"})
        g.put_edge(run.id, pr.id, "delivered_as")
        receipt = g.put_node(
            "Receipt", {"effect": "merge", "run": run.id, "sha": "h2",
                        "url": "https://x/pr/3", "delegated_by": "grant"},
            {"creator": "agentos"})
        g.put_edge(receipt.id, pr.id, "receipt_of")
        return mission

    def test_pack_sections_and_integrity(self):
        mission = self._seed()
        pack = evidence_pack(self.graph, mission.id, mission_state="DRAFT_READY")
        self.assertEqual(pack["format"], "agentos-evidence-pack")
        self.assertEqual(pack["mission"]["digest"], mission.digest)
        self.assertEqual(pack["mission"]["state"], "DRAFT_READY")
        self.assertEqual(pack["idea"]["payload"]["text"], "ship it")
        self.assertEqual(pack["conversation"]["turn_count"], 1)
        self.assertEqual(
            pack["approval"]["answer"]["payload"]["approver"], "brian")
        self.assertEqual(
            pack["approval"]["answer"]["harness_version"], "0.test")
        self.assertIsNotNone(pack["approval"]["latency_seconds"])
        self.assertEqual(len(pack["runs"]), 1)
        run = pack["runs"][0]
        self.assertEqual(run["usage"]["tokens"], 7)
        self.assertEqual(len(run["evidence"]), 1)
        self.assertEqual(run["choices_audit"]["payload"]["auditor_engine"],
                         "grok")
        self.assertEqual(run["changed_file_manifest"]["digest"],
                         "sha256:verification-manifest")
        self.assertEqual(run["decision_ledger"]["payload"]["entries"][0][
            "confidence"], 22)
        self.assertEqual(len(run["reviews"]), 1)
        self.assertEqual(len(run["pull_requests"]), 1)
        self.assertEqual(len(pack["receipts"]), 1)
        integrity = pack["integrity"]
        self.assertTrue(integrity["chain"]["healthy"])
        ids = {info["id"] for info in integrity["nodes"]}
        self.assertIn(mission.id, ids)
        self.assertIn(run["decision_ledger"]["id"], ids)
        self.assertIn(run["choices_audit"]["id"], ids)
        self.assertEqual(len(integrity["nodes"]),
                         integrity["included_node_count"])
        for info in integrity["nodes"]:
            self.assertTrue(info["chain_hash"])

    def test_pack_digest_stable_and_content_sensitive(self):
        mission = self._seed()
        first = evidence_pack(self.graph, mission.id)
        second = evidence_pack(self.graph, mission.id)
        self.assertEqual(first["pack_digest"], second["pack_digest"])
        # appending a new artifact changes the fingerprint
        event = self.graph.put_node(
            "Event", {"kind": "run.finished"}, {"creator": "agentos"})
        run_id = first["runs"][0]["id"]
        self.graph.put_edge(run_id, event.id, "produced")
        third = evidence_pack(self.graph, mission.id)
        self.assertNotEqual(first["pack_digest"], third["pack_digest"])

    def test_pre_run_mission_degrades(self):
        mission = self.graph.put_node(
            "Mission", {"goal": "spec only"}, {"creator": "oracle"})
        pack = evidence_pack(self.graph, mission.id, mission_state="SPEC_READY")
        self.assertIsNone(pack["approval"])
        self.assertEqual(pack["runs"], [])
        rendered = render_markdown(pack)
        self.assertIn("No runs yet", rendered)
        self.assertIn("No digest-bound approval", rendered)

    def test_unknown_mission_raises(self):
        with self.assertRaises(GraphError):
            evidence_pack(self.graph, "nope")

    def test_markdown_contains_verbatim_facts(self):
        mission = self._seed()
        pack = evidence_pack(self.graph, mission.id)
        rendered = render_markdown(pack)
        self.assertIn("ship the widget", rendered)
        self.assertIn("**brian**", rendered)
        self.assertIn("tests are vacuous", rendered)
        self.assertIn("BLOCKED", rendered)
        self.assertIn("make test", rendered)
        self.assertIn("#### Executor decision ledger", rendered)
        self.assertIn("#### Choices audit (non-binding)", rendered)
        self.assertIn("Question the generic role.", rendered)
        self.assertIn("**22% confidence**", rendered)
        self.assertIn("Should this be a top-level section?", rendered)
        self.assertNotIn("Verification FAILED at head `None`", rendered)
        self.assertIn("HEALTHY", rendered)
        mission_info = next(info for info in pack["integrity"]["nodes"]
                            if info["id"] == mission.id)
        self.assertIn(mission_info["chain_hash"], rendered)
        self.assertNotIn("{", rendered.replace("{'", ""))

    def test_no_decisions_and_historical_runs_render_without_verification_labels(self):
        mission = self.graph.put_node(
            "Mission", {"goal": "history"}, {"creator": "oracle"})
        historical = self.graph.put_node(
            "Run", {"engine": "codex"}, {"creator": "agentos"})
        current = self.graph.put_node(
            "Run", {"engine": "claude"}, {"creator": "agentos"})
        self.graph.put_edge(mission.id, historical.id, "executed_as")
        self.graph.put_edge(mission.id, current.id, "executed_as")
        statement = (
            "No material specification decisions; the specification settled "
            "every material choice.")
        ledger = self.graph.put_node(
            "Evidence", {"schema": "executor-decision-ledger.v1",
                         "entries": [], "no_decisions": True,
                         "no_decisions_statement": statement},
            {"creator": "agentos"})
        self.graph.put_edge(current.id, ledger.id, "produced")
        pack = evidence_pack(self.graph, mission.id)
        self.assertIsNone(pack["runs"][0]["decision_ledger"])
        self.assertEqual(pack["runs"][1]["decision_ledger"]["id"], ledger.id)
        self.assertEqual(pack["runs"][1]["evidence"], [])
        rendered = render_markdown(pack)
        self.assertIn("No executor decision ledger was recorded for this historical Run",
                      rendered)
        self.assertIn("No choices audit was recorded for this historical Run",
                      rendered)
        self.assertIn(statement, rendered)
        self.assertNotIn("Verification FAILED", rendered)


class EvidencePackChainIntegrityTests(NativeGraphCase):
    """pack["integrity"]["chain"] must certify all three verify_integrity()
    dimensions, not the payload chain alone."""


    def _seed(self):
        g = self.graph
        idea = g.put_node("Idea", {"text": "ship it"}, {"creator": "brian"})
        mission = g.put_node(
            "Mission", {"goal": "ship the widget"},
            {"creator": "oracle", "conversation": None})
        g.put_edge(idea.id, mission.id, "proposes")
        return mission

    def _tamper(self, sql: str, params: tuple = ()) -> None:
        # The superuser connection bypasses the runtime role's write path.
        with self.admin.transaction():
            self.admin.execute(sql, params)

    def test_healthy_graph_reports_healthy_chain(self):
        mission = self._seed()
        pack = evidence_pack(self.graph, mission.id)
        chain = pack["integrity"]["chain"]
        self.assertTrue(chain["healthy"])
        self.assertIsNone(chain["first_break"])
        self.assertTrue(pack["integrity"]["claim"]["chain_healthy"])

    def test_envelope_only_corruption_is_reported_unhealthy(self):
        mission = self._seed()
        extra = self.graph.put_node("Idea", {"n": 1}, {"creator": "test"})
        self._tamper("UPDATE agentos.graph_nodes SET type='Mission' WHERE workspace_id=%s AND id=%s",
                     (self.scope.workspace, extra.id))
        report = self.graph.verify_integrity()
        self.assertTrue(report["payload_chain"]["healthy"])
        self.assertFalse(report["envelope_chain"]["healthy"])
        self.assertTrue(report["edge_chain"]["healthy"])
        pack = evidence_pack(self.graph, mission.id)
        chain = pack["integrity"]["chain"]
        self.assertFalse(chain["healthy"])
        # The native report names a failed workspace, not the dimension;
        # the dimension is asserted on the report above.
        self.assertEqual(chain["first_break"], "workspace_integrity_failed")
        self.assertFalse(pack["integrity"]["claim"]["chain_healthy"])
        rendered = render_markdown(pack)
        self.assertIn("BROKEN", rendered)

    def test_asserted_edge_only_corruption_is_reported_unhealthy(self):
        mission = self._seed()
        a = self.graph.put_node("Idea", {"n": 1}, {"creator": "test"})
        b = self.graph.put_node("Mission", {"n": 2}, {"creator": "test"})
        edge = self.graph.put_edge(a.id, b.id, "proposes", kind="asserted")
        # Reverse the asserted edge in place; its commitment no longer matches.
        self._tamper(
            "UPDATE agentos.graph_edges SET src=%s, dst=%s WHERE workspace_id=%s AND id=%s",
            (b.id, a.id, self.scope.workspace, edge.id),
        )
        report = self.graph.verify_integrity()
        self.assertTrue(report["payload_chain"]["healthy"])
        self.assertTrue(report["envelope_chain"]["healthy"])
        self.assertFalse(report["edge_chain"]["healthy"])
        pack = evidence_pack(self.graph, mission.id)
        chain = pack["integrity"]["chain"]
        self.assertFalse(chain["healthy"])
        self.assertEqual(chain["first_break"], "workspace_integrity_failed")
        self.assertFalse(pack["integrity"]["claim"]["chain_healthy"])

    def test_evidence_pack_calls_verify_integrity_exactly_once(self):
        mission = self._seed()
        with mock.patch.object(
                self.graph, "verify_integrity",
                wraps=self.graph.verify_integrity) as verify:
            evidence_pack(self.graph, mission.id)
        self.assertEqual(verify.call_count, 1)


if __name__ == "__main__":
    unittest.main()
