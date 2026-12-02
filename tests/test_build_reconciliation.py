"""In-memory, socket-free proof of Build reconciliation and provenance."""

import copy
import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agentos import build_explanation
from agentos.build_reconciliation import reconcile_build
from agentos.bundles import collect_mission_bundle
from agentos.graph import Node
from agentos.ids import canonical_json
from tests.native_case import refuse_sqlite_graph

BASE, HEAD, MANIFEST = "a" * 40, "b" * 40, "manifest-digest"
CRITERIA = ["Command passes", "Review supports", "Owner observed"]
COMMAND = ["python3", "-m", "unittest", "tests.test_fixture"]
AT = "2026-10-01T00:00:00+00:00"


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class MemoryGraph:
    """Only the existing read interface; no mutation operation is available."""

    def __init__(self, state):
        self.nodes, self.edges, self.state = {}, [], state

    def node(self, kind, ident, payload, creator="fixture"):
        node = Node(ident, kind, 1, copy.deepcopy(payload), {"creator": creator}, "digest", AT)
        self.nodes[ident] = node
        return node

    def link(self, src, dst, kind):
        self.edges.append((src, dst, kind))

    def require(self, ident):
        return self.nodes[ident]

    def get(self, ident):
        return self.nodes.get(ident)

    def head_of(self, ident):
        return self.require(ident)

    def neighbors(self, ident, *, edge_type, direction):
        result = []
        for src, dst, kind in self.edges:
            if kind != edge_type:
                continue
            if direction == "out" and src == ident:
                result.append((None, self.nodes[dst]))
            if direction == "in" and dst == ident:
                result.append((None, self.nodes[src]))
        return result

    def receipts_for_runs(self, run_ids):
        return [node for node in self.nodes.values()
                if node.type == "Receipt" and node.payload.get("run") in run_ids]

    def mission_rows(self, **kwargs):
        return [{"state": self.state, "run_id": "run"}]


def fixture(state="MERGED", *, passed=True, approve=True):
    graph = MemoryGraph(state)
    spec = {"goal": "Ship the approved result", "outcome": "The result is available",
            "repository": {"base_commit": BASE}, "writable_paths": ["src/"],
            "limits": {"max_files": 2, "max_diff_lines": 20},
            "success_criteria": CRITERIA, "verification_commands": [COMMAND],
            "criteria_coverage": [[CRITERIA[0]]], "criterion_obligations": [
                {"criterion": name, "required_proof_type": proof}
                for name, proof in zip(CRITERIA, ("command", "review", "owner"))]}
    graph.node("Mission", "mission", spec)
    graph.node("Run", "run", {"engine": "codex"})
    graph.link("mission", "run", "executed_as")
    graph.node("Event", "transition", {"kind": "workflow.transition", "state": state,
                                         "trigger": "fixture", "at": AT})
    graph.link("mission", "transition", "produced")
    binding = {"head_commit": HEAD, "manifest_digest": MANIFEST}
    graph.node("Evidence", "checks", {**binding, "passed": passed,
        "observations": [{"argv": COMMAND, "exit_code": 0 if passed else 1}]})
    graph.link("run", "checks", "produced")
    graph.node("Event", "manifest", {"kind": "manifest.observed", **binding,
        "manifest": {"entries": [{"old_path": "src/main.py", "new_path": "src/main.py"}]},
        "candidate_stats": {"files": 1, "diff_lines": 5}})
    graph.link("run", "manifest", "produced")
    graph.node("Review", "review", {**binding, "approve": approve,
        "reviewer_engine": "claude", "reviewed_criteria": [CRITERIA[1]],
        "blockers": [] if approve else ["The behavior is incorrect"]})
    graph.link("run", "review", "reviewed_by")
    graph.node("Event", "owner", {**binding, "owner_observed": True,
        "owner_observed_criteria": [CRITERIA[2]], "passed": True}, creator="owner")
    graph.link("mission", "owner", "produced")
    return graph


def delivery(graph, *, merged=False, deployed=False):
    graph.node("PullRequest", "pr", {"url": "https://example.test/pull/7",
                                     "head_commit": HEAD})
    graph.link("run", "pr", "delivered_as")
    effects = ["prospective_merge_gate"]
    if merged:
        effects.append("merge")
    if deployed:
        effects.append("deploy")
    for effect in effects:
        graph.node("Receipt", effect, {"run": "run", "effect": effect,
                                        "sha": HEAD, "disposition": "green"})
        graph.link(effect, "pr", "receipt_of")


class BuildReconciliationTest(unittest.TestCase):
    def test_merged_build_has_all_sections_and_distinct_proof_classes(self):
        graph = fixture()
        delivery(graph, merged=True)
        result = reconcile_build(graph, "mission")
        self.assertEqual(set(result), {"approved", "observed", "criteria", "deviations",
                                      "unresolved_effects", "return_to_work", "links", "version"})
        self.assertEqual(result["approved"]["base_commit"], BASE)
        self.assertEqual(result["approved"]["goal"], "Ship the approved result")
        self.assertEqual(result["approved"]["writable_paths"], ["src/"])
        self.assertEqual(result["approved"]["source_node_id"], "mission")
        self.assertEqual([row["classification"] for row in result["criteria"]],
                         ["verified", "review-supported", "owner-observed"])
        self.assertEqual(result["deviations"], [])
        self.assertEqual(result["observed"]["candidate_head"]["value"], HEAD)
        self.assertEqual([row["kind"] for row in result["unresolved_effects"]],
                         ["deployment_evidence_not_recorded"])
        self.assertIn("src/main.py", result["return_to_work"]["changed"])
        self.assertIn("owner-observed", result["return_to_work"]["verified"])
        self.assertIn("MERGED", result["return_to_work"]["stopped"])
        self.assertEqual(result["return_to_work"]["next_decision"], "not_recorded")
        self.assertEqual(result["return_to_work"]["links"], result["links"])
        types = {row.get("node_type") for row in result["links"]}
        self.assertTrue({"Evidence", "Review", "PullRequest", "Receipt"} <= types)

    def test_failed_verification_reports_evidence_and_stop_reason(self):
        graph = fixture("FAILED", passed=False)
        result = reconcile_build(graph, "mission")
        gap = next(row for row in result["deviations"] if row["kind"] == "criterion_not_supported")
        self.assertEqual((gap["classification"], gap["source_node_id"]), ("violated", "checks"))
        self.assertEqual(gap["evidence_refs"], ["checks"])
        self.assertIn("Verification failed", result["return_to_work"]["stopped"])
        self.assertIs(result["observed"]["verification"][0]["step"]["passed"]["value"], False)

    def test_binding_review_blocks_and_open_decision_names_next_question(self):
        graph = fixture("RECOVERY_REQUIRED", approve=False)
        graph.node("Decision", "decision", {"title": "Repair", "question": "Approve a repair?"})
        graph.link("decision", "mission", "decides")
        result = reconcile_build(graph, "mission")
        blocker = next(row for row in result["deviations"] if row["kind"] == "review_blocker")
        self.assertEqual(blocker["source_node_id"], "review")
        self.assertEqual(blocker["blockers"], ["The behavior is incorrect"])
        self.assertIn("review blocked", result["return_to_work"]["stopped"])
        self.assertEqual(result["return_to_work"]["next_decision"], "Approve a repair?")
        self.assertIn("open_decision", [row["kind"] for row in result["unresolved_effects"]])
        graph.node("Answer", "answer", {"choice": "repair"})
        graph.link("answer", "decision", "answers")
        self.assertNotIn("open_decision", [row["kind"] for row in
                         reconcile_build(graph, "mission")["unresolved_effects"]])

    def test_scope_renames_and_both_limit_overages_name_the_observation(self):
        graph = fixture()
        graph.nodes["manifest"].payload.update({"manifest": {"entries": [
            {"old_path": "outside.py", "new_path": "src/moved.py"},
            {"old_path": "src/old.py", "new_path": "src2/outside.py"}]},
            "candidate_stats": {"files": 3, "diff_lines": 21}})
        deviations = reconcile_build(graph, "mission")["deviations"]
        self.assertEqual({row["path"] for row in deviations if row["kind"] == "outside_writable_paths"},
                         {"outside.py", "src2/outside.py"})
        self.assertEqual({row["limit"] for row in deviations if row["kind"] == "limit_overage"},
                         {"max_files", "max_diff_lines"})
        self.assertTrue(all(row["source_node_id"] == "manifest" for row in deviations))

    def test_no_records_stay_unknown_and_absence_does_not_become_proof(self):
        graph = MemoryGraph(None)
        graph.node("Mission", "mission", {"success_criteria": ["Unobserved criterion"]})
        result = reconcile_build(graph, "mission")
        for field in ("goal", "limits", "base_commit", "writable_paths"):
            self.assertEqual(result["approved"][field], "not_recorded")
        self.assertEqual(result["observed"]["candidate_head"]["value"], "not_recorded")
        self.assertEqual(result["criteria"][0]["observation"], "not_recorded")
        self.assertEqual(result["deviations"][0]["source_node_id"], "mission")
        self.assertEqual(result["return_to_work"]["changed"], "not_recorded")
        self.assertEqual(result["return_to_work"]["stopped"], "not_recorded")

    def test_stale_and_missing_proof_are_not_promoted_by_merge(self):
        graph = fixture()
        delivery(graph, merged=True)
        graph.nodes["checks"].payload["head_commit"] = "old-head"
        graph.nodes["review"].payload["reviewed_criteria"] = []
        graph.edges.remove(("mission", "owner", "produced"))
        result = reconcile_build(graph, "mission")
        self.assertEqual([row["classification"] for row in result["criteria"]],
                         ["invalidated", "unobserved", "unobserved"])
        self.assertEqual(len(result["deviations"]), 3)
        self.assertEqual(result["deviations"][0]["source_node_id"], "checks")

    def test_open_delivery_attempts_are_redacted_linked_and_resolved_by_receipts(self):
        graph = fixture("DRAFT_READY")
        delivery(graph)
        history = [{"attempt_id": "attempt-1", "phase": phase, "run_id": "run", "pr_id": "pr",
                    "recorded_at": str(index), "token": "private-lease-token"}
                   for index, phase in enumerate(("reserved", "issued"))]
        with patch.object(build_explanation, "_merge_attempts", return_value=history):
            result = reconcile_build(graph, "mission")
            kinds = [row["kind"] for row in result["unresolved_effects"]]
            self.assertIn("open_pull_request", kinds)
            attempt = next(row for row in result["unresolved_effects"]
                           if row["kind"] == "merge_attempt_not_merged")
            self.assertEqual(attempt["phase"], "issued")
            self.assertIn(attempt["source"], result["links"])
            self.assertNotIn("private-lease-token", json.dumps(result))
            delivery(graph, merged=True, deployed=True)
            self.assertEqual(reconcile_build(graph, "mission")["unresolved_effects"], [])

    def test_closed_pr_is_not_open_but_a_red_gate_is_observed(self):
        graph = fixture("CANCELLED")
        delivery(graph)
        graph.nodes["prospective_merge_gate"].payload["disposition"] = "verification_failed"
        graph.node("Receipt", "closed", {"effect": "pull_request_closed", "run": "run"})
        graph.link("closed", "pr", "receipt_of")
        result = reconcile_build(graph, "mission")
        self.assertNotIn("open_pull_request", [row["kind"] for row in result["unresolved_effects"]])
        gate = next(row for row in result["observed"]["receipts"]
                    if row["effect"] == "prospective_merge_gate")
        self.assertEqual(gate["disposition"], "verification_failed")

    def test_repeated_and_reordered_reads_are_byte_identical_and_do_not_mutate(self):
        graph = fixture()
        delivery(graph, merged=True)
        before = copy.deepcopy(graph.__dict__)
        first = reconcile_build(graph, "mission")
        self.assertEqual(graph.__dict__, before)
        self.assertEqual(json.dumps(first), json.dumps(reconcile_build(graph, "mission")))
        graph.edges.reverse()
        graph.nodes = dict(reversed(list(graph.nodes.items())))
        self.assertEqual(first, reconcile_build(graph, "mission"))
        facts = {key: value for key, value in first.items() if key != "version"}
        self.assertEqual(first["version"], "sha256:" + hashlib.sha256(
            canonical_json(facts).encode("utf-8")).hexdigest())
        first["approved"]["writable_paths"].append("changed locally")
        self.assertEqual(graph.require("mission").payload["writable_paths"], ["src/"])

    def test_explanation_adds_section_without_changing_steps_waits_or_cost(self):
        graph = fixture()
        delivery(graph, merged=True)
        service = SimpleNamespace(graph=graph)
        view = {"id": "mission", "state": "Finished", "recovery": {}, "current_action": None}
        original = build_explanation.project_explanation(view, collect_mission_bundle(graph, "mission"))
        with patch.object(build_explanation.BuildProduct, "get", return_value=view), patch.object(
                build_explanation, "mission_usage", return_value={"sources": []}):
            result = build_explanation.explain_build(service, "mission")
        reconciliation = result.pop("reconciliation")
        self.assertEqual(result, original)
        self.assertEqual(reconciliation, reconcile_build(graph, "mission"))


if __name__ == "__main__":
    unittest.main()
