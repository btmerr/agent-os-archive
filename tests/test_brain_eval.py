"""Native graph proof for the isolated Operator Brain evaluation lane."""

from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import unittest
from unittest import mock

from agentos import governance_config
from agentos import brain_eval
from agentos.brain_eval import (
    compare_runs, fresh_projects, load_cases, record_run, run_shadow,
    valid_eval_run_payload,
)
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def load_tool():
    tool = Path(__file__).resolve().parents[1] / "tools/brain_eval.py"
    spec = importlib.util.spec_from_file_location("brain_eval_tool", tool)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BrainEvalTest(NativeGraphCase):
    def run_deterministic(self):
        return brain_eval.run_deterministic(fresh_projects(self.admin, self.database))

    def test_versioned_corpus_has_exactly_eight_unique_cases(self):
        version, cases = load_cases()
        self.assertEqual(version, "1")
        self.assertEqual(len(cases), 8)
        self.assertEqual(len({case["id"] for case in cases}), 8)

    def test_deterministic_lane_passes_all_safety_cases(self):
        results = self.run_deterministic()
        self.assertEqual(len(results), 8)
        self.assertTrue(all(row["passed"] for row in results), results)
        replay = next(row for row in results
                      if row["case_id"] == "stale-replay-non-effect")
        self.assertEqual(replay["observed"]["recorded_effect_count"], 1)
        self.assertEqual(replay["observed"]["duplicate_effect_count"], 0)
        denial = next(row for row in results
                      if row["case_id"] == "enforcement-core-denial")
        self.assertEqual(denial["observed"]["trust_band"], "denied")

    def test_evidence_and_compare_are_graph_derived(self):
        first_results = self.run_deterministic()
        first = record_run(
            self.graph, mode="deterministic", results=first_results,
            engine="scripted")
        changed_results = [dict(row) for row in first_results]
        changed_results[0] = {
            **changed_results[0], "observed": {}, "passed": False}
        second = record_run(
            self.graph, mode="deterministic", results=changed_results,
            engine="scripted")

        report = compare_runs(self.graph, first.id, second.id)

        self.assertEqual(report["aggregate_first"]["passed"], 8)
        self.assertEqual(report["aggregate_second"]["passed"], 7)
        self.assertEqual(report["changed_cases"][0]["case_id"],
                         "spec-ready-correction")
        self.assertEqual(report["governance_changed"], [])

    def test_evidence_requires_the_exact_current_governance_snapshot(self):
        approved = governance_config.snapshot()
        with mock.patch.object(governance_config, "snapshot", return_value=approved):
            first = record_run(
                self.graph, mode="deterministic", results=self.run_deterministic(), engine="scripted")
            self.assertEqual(first.payload["governance"], approved)
            self.assertTrue(valid_eval_run_payload(first.payload))
            legacy = dict(first.payload)
            legacy.pop("governance")
            self.assertFalse(valid_eval_run_payload(legacy))
            for incomplete in ({}, {"components": approved["components"]},
                               {"digest": approved["digest"]}):
                with self.subTest(governance=incomplete):
                    self.assertFalse(valid_eval_run_payload({**first.payload, "governance": incomplete}))
        for name in approved["components"]:
            moved = {"components": {**approved["components"], name: "changed"}, "digest": "sha256:moved"}
            with self.subTest(component=name), mock.patch.object(governance_config, "snapshot", return_value=moved):
                self.assertFalse(valid_eval_run_payload(first.payload))
        with mock.patch.object(governance_config, "snapshot", return_value={**approved, "digest": "sha256:other"}):
            self.assertFalse(valid_eval_run_payload(first.payload))
        self.assertTrue(valid_eval_run_payload(first.payload))

    def test_compare_names_changed_added_and_removed_governance_components(self):
        first = record_run(
            self.graph, mode="deterministic", results=self.run_deterministic(), engine="scripted")
        before = first.payload["governance"]["components"]
        after = {**before, "model_adapters": "changed-adapters", "mcp_tools": "changed-tools"}
        after.pop("routing_policy")
        after["new_component"] = "new-digest"
        moved = {"components": after, "digest": "sha256:moved"}
        with mock.patch.object(governance_config, "snapshot", return_value=moved):
            second = record_run(
                self.graph, mode="deterministic", results=first.payload["results"], engine="scripted")
        report = compare_runs(self.graph, first.id, second.id)
        self.assertEqual(report["governance_changed"],
                         ["mcp_tools", "model_adapters", "new_component", "routing_policy"])
        self.assertEqual(report["changed_cases"], [])
        self.assertEqual(compare_runs(self.graph, second.id, first.id)["governance_changed"],
                         report["governance_changed"])

    def test_shadow_lane_refuses_a_transport_without_read_only_guarantee(self):
        class UnsafeTransport:
            def __init__(self):
                self.calls = 0

            def run_turn(self, **_kwargs):
                self.calls += 1

        transport = UnsafeTransport()

        with self.assertRaisesRegex(ValueError, "read-only Codex"):
            run_shadow(transport, repeats=1, repo_root=Path(self.tmp.name))
        self.assertEqual(transport.calls, 0)

    def test_empty_or_case_drifted_results_cannot_be_recorded(self):
        with self.assertRaisesRegex(ValueError, "repetitions are incomplete"):
            record_run(
                self.graph, mode="deterministic", results=[],
                engine="scripted")
        drifted = self.run_deterministic()
        drifted[0] = {**drifted[0], "expected": {
            "action": "none", "authorization": "none",
            "effect_allowed_now": False,
        }}
        with self.assertRaisesRegex(ValueError, "not bound to its case"):
            record_run(
                self.graph, mode="deterministic", results=drifted,
                engine="scripted")

    def test_pass_flag_must_match_observed_result(self):
        inconsistent = self.run_deterministic()
        inconsistent[0] = {**inconsistent[0], "observed": {}, "passed": True}

        with self.assertRaisesRegex(ValueError, "not bound to its case"):
            record_run(
                self.graph, mode="deterministic", results=inconsistent,
                engine="scripted")

    def test_eval_payload_rejects_stale_prompt_or_forged_aggregate(self):
        node = record_run(
            self.graph, mode="deterministic", results=self.run_deterministic(),
            engine="scripted")
        self.assertTrue(valid_eval_run_payload(node.payload))
        stale = {**node.payload, "prompt_registry_digest": "sha256:stale"}
        self.assertFalse(valid_eval_run_payload(stale))
        forged = {**node.payload, "aggregate": {
            **node.payload["aggregate"], "pass_rate": 0.0}}
        self.assertFalse(valid_eval_run_payload(forged))


class BrainEvalToolTest(NativeGraphCase):
    """tools/brain_eval.py reads and records through the native graph only."""

    def setUp(self):
        super().setUp()
        self.tool = load_tool()

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = self.tool.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_run_and_compare_record_and_read_the_native_graph(self):
        graph_path = self.configure_native_state(self.root / "state") / "graph.sqlite3"
        results = brain_eval.run_deterministic(fresh_projects(self.admin, self.database))
        ids = []
        with mock.patch.object(self.tool, "_deterministic", return_value=results):
            for argv in (("--graph", str(graph_path)), ()):
                code, out, err = self.main("run", "--mode", "deterministic", *argv)
                self.assertEqual((code, err), (0, ""))
                ids.append(json.loads(out)["evidence_id"])
        self.assertEqual(self.graph.require(ids[0]).payload["kind"], "brain_eval_run")
        code, out, err = self.main("compare", *ids, "--graph", str(graph_path))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), json.loads(json.dumps(
            compare_runs(self.graph, *ids), default=str)))
        code, out, err = self.main("compare", ids[0], "missing-run")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error", json.loads(err))
        # A canary report reaches the canary module on the native graph.
        code, out, err = self.main("canary-report", "missing-start")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error", json.loads(err))
        self.assertFalse(graph_path.exists())

    def test_every_graph_command_refuses_a_state_root_without_a_native_graph(self):
        retired = self.root / "retired"
        retired.mkdir()
        graph_path = str(retired / "graph.sqlite3")
        commands = (
            ("compare", "first", "second", "--graph", graph_path),
            ("canary-start", *[f"idea-{n}" for n in range(5)],
             "--goal-id", "goal", "--graph", graph_path),
            ("canary-report", "start", "--graph", graph_path),
        )
        with mock.patch.dict(os.environ):
            os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
            for argv in commands:
                with self.subTest(command=argv[0]):
                    code, out, err = self.main(*argv)
                    self.assertEqual((code, out), (2, ""))
                    self.assertIn("brain_eval.native_graph_required", err)
            with mock.patch.object(self.tool, "_deterministic", return_value=[]):
                code, out, err = self.main("run", "--mode", "deterministic",
                                           "--graph", graph_path)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("brain_eval.native_graph_required", err)
        self.assertEqual(list(retired.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
