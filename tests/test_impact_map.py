"""The source-bound code and impact map (roadmap E13, first slice)."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from agentos import impact_map

ROOT = Path(__file__).resolve().parents[1]
GIT_ENV = {**{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"}
REGISTRY = {"modules": [
    {"path": "agentos/core.py", "purpose": "Core module.", "domain_owner": "core",
     "focused_test_modules": ["test_core"]},
    {"path": "agentos/user.py", "purpose": "Uses core.", "domain_owner": "users",
     "focused_test_modules": ["test_user"]},
]}
MISSION = {
    "success_criteria": ["Core works", "User works"],
    "verification_commands": [["python3", "-m", "unittest", "tests.test_core"],
                              ["python3", "-m", "unittest", "tests.test_user", "-v"]],
    "criteria_coverage": [["Core works"], ["User works"]],
    "writable_paths": ["agentos/core.py", "agentos/user.py"],
}


class ImpactMapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.map = impact_map.impact(ROOT, ["agentos/decision_packet.py", "AGENTS.md", "README.md"])
        cls.rows = {row["path"]: row for row in cls.map["paths"]}

    def test_a_registered_module_names_its_importers_and_stale_tests(self):
        row = self.rows["agentos/decision_packet.py"]
        self.assertTrue(row["known"])
        self.assertIn("agentos.server", row["imported_by"])
        self.assertIn("test_decision_packet", row["tests"])
        self.assertTrue(set(row["tests"]) <= set(self.map["stale_tests"]))
        self.assertTrue(row["purpose"])

    def test_unknown_paths_are_explicit_and_risky_paths_are_labelled(self):
        self.assertEqual(self.map["unknown"], ["AGENTS.md", "README.md"])
        self.assertIn("not in the architecture registry", self.rows["README.md"]["unknown"])
        self.assertIn("agent_instructions", self.rows["AGENTS.md"]["risk"])
        self.assertEqual(self.rows["README.md"]["risk"], [])

    def test_relative_and_function_level_imports_count_as_edges(self):
        importers = impact_map.import_graph(ROOT)
        self.assertIn("agentos.candidate_pipeline", importers["agentos.security_findings"])
        self.assertIn("agentos.storage.deploy_state", importers["agentos.storage.schema"])
        self.assertIn("agentos.approval_binding", importers["agentos.governance_config"])


class ImpactTraceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.criteria = ["Packet behavior", "Impact behavior", "Reviewer judgement"]
        cls.commands = [
            ["python3", "-m", "unittest", "tests.test_impact_map", "-v"],
            ["python3", "-B", "-m", "unittest", "tests.test_decision_packet"],
            ["python3", "-m", "unittest", "tests.test_architecture_contract"],
            ["echo", "tests.test_architecture_contract"],
        ]
        cls.payload = {
            "success_criteria": cls.criteria,
            "verification_commands": cls.commands,
            "criteria_coverage": [[cls.criteria[1], cls.criteria[0]], [cls.criteria[0]], [], [cls.criteria[1]]],
            "writable_paths": ["agentos/impact_map.py", "agentos/decision_packet.py",
                               "agentos/architecture_contract.py", "unknown/planned.txt"],
        }
        cls.trace = impact_map.trace(ROOT, cls.payload)

    def test_criteria_keep_order_and_trace_commands_tests_and_path_rows(self):
        value = self.trace
        self.assertEqual(value["schema"], "agentos.impact-trace.v1")
        self.assertNotIn("observed", value)
        self.assertEqual([row["criterion"] for row in value["criteria"]], self.criteria)
        first, second, unmapped = value["criteria"]
        self.assertEqual(first["commands"], self.commands[:2])
        self.assertEqual(second["commands"], [self.commands[0], self.commands[3]])
        self.assertEqual(first["tests"], ["test_decision_packet", "test_impact_map"])
        self.assertEqual(second["tests"], ["test_impact_map"])
        self.assertEqual(unmapped["commands"], [])
        self.assertEqual(unmapped["tests"], [])
        self.assertEqual(value["plan"], impact_map.impact(ROOT, self.payload["writable_paths"]))
        for row in value["criteria"]:
            self.assertEqual(row["paths"], value["plan"]["paths"])
        paths = {row["path"]: row for row in first["paths"]}
        self.assertTrue(paths["agentos/decision_packet.py"]["known"])
        self.assertIn("test_decision_packet", paths["agentos/decision_packet.py"]["tests"])
        self.assertIn("agentos.server", paths["agentos/decision_packet.py"]["imported_by"])
        self.assertTrue(paths["agentos/decision_packet.py"]["owner"])

    def test_stale_tests_only_discount_commands_mapped_to_a_criterion(self):
        stale = self.trace["stale_tests_unmapped"]
        self.assertEqual(stale, sorted(set(self.trace["plan"]["stale_tests"])
                                      - {"test_impact_map", "test_decision_packet"}))
        self.assertIn("test_architecture_contract", stale)
        self.assertNotIn("test_impact_map", stale)
        self.assertNotIn("test_decision_packet", stale)

    def test_unknown_planned_paths_are_explicit_in_the_trace_and_rows(self):
        self.assertEqual(self.trace["unknown"], ["unknown/planned.txt"])
        unknown = next(row for row in self.trace["criteria"][0]["paths"] if not row["known"])
        self.assertEqual(unknown["path"], "unknown/planned.txt")
        self.assertIn("not in the architecture registry", unknown["unknown"])

    def test_observed_change_reports_impact_unplanned_and_untouched_paths(self):
        changed = ["agentos/impact_map.py", "agentos/risk_register.py", "unknown/observed.txt"]
        value = impact_map.trace(ROOT, self.payload, changed + changed)
        observed = value.pop("observed")
        self.assertEqual(value, self.trace)
        self.assertEqual(observed["unplanned"], ["agentos/risk_register.py", "unknown/observed.txt"])
        self.assertEqual(observed["untouched"], ["agentos/architecture_contract.py",
                                               "agentos/decision_packet.py", "unknown/planned.txt"])
        self.assertEqual(observed["unknown"], ["unknown/observed.txt"])
        self.assertIn("test_risk_register", observed["stale_tests_unmapped"])
        self.assertEqual(observed["stale_tests_unmapped"],
                         sorted(set(observed["stale_tests"]) - {"test_impact_map", "test_decision_packet"}))
        for key, expected in impact_map.impact(ROOT, changed).items():
            self.assertEqual(observed[key], expected)

    def test_an_explicit_empty_change_keeps_all_planned_paths_untouched(self):
        observed = impact_map.trace(ROOT, self.payload, [])["observed"]
        self.assertEqual(observed["paths"], [])
        self.assertEqual(observed["unplanned"], [])
        self.assertEqual(observed["untouched"], sorted(self.payload["writable_paths"]))
        self.assertEqual(observed["stale_tests_unmapped"], [])

    def test_missing_coverage_keeps_every_criterion_and_all_stale_tests(self):
        payload = {key: value for key, value in self.payload.items() if key != "criteria_coverage"}
        value = impact_map.trace(ROOT, payload)
        self.assertEqual([row["criterion"] for row in value["criteria"]], self.criteria)
        self.assertTrue(all(row["commands"] == [] and row["tests"] == [] for row in value["criteria"]))
        self.assertEqual(value["stale_tests_unmapped"], value["plan"]["stale_tests"])

    def test_only_unittest_runner_arguments_name_test_modules(self):
        for command in (
                ["echo", "python3", "-m", "unittest", "tests.test_impact_map"],
                ["python3", "script.py", "-m", "unittest", "tests.test_impact_map"],
                ["python3", "-c", "pass", "-m", "unittest", "tests.test_impact_map"],
                ["python3", "-m", "other", "tests.test_impact_map"], []):
            with self.subTest(command=command):
                self.assertEqual(impact_map._command_tests(command), [])
        self.assertEqual(impact_map._command_tests([
            "python3", "-m", "unittest", "tests.test_impact_map.ImpactMapTest", "tests.test_impact_map"]),
            ["test_impact_map"])


class PlanSectionTest(unittest.TestCase):
    def test_a_checkout_on_disk_carries_the_plan_trace(self):
        payload = {"success_criteria": ["Trace exists"], "writable_paths": ["agentos/impact_map.py"],
                   "verification_commands": [["python3", "-m", "unittest", "tests.test_impact_map"]],
                   "criteria_coverage": [["Trace exists"]]}
        value = impact_map.plan_section(ROOT, payload)
        self.assertEqual(value, impact_map.trace(ROOT, payload))
        self.assertEqual(value["criteria"][0]["tests"], ["test_impact_map"])

    def test_a_missing_or_partial_root_explains_unavailability(self):
        unavailable = {"available": False, "reason": "repository checkout not on disk"}
        for root in (None, "", ROOT / "missing-checkout", ROOT / "docs", ROOT / "AGENTS.md"):
            with self.subTest(root=root):
                self.assertEqual(impact_map.plan_section(root, {}), unavailable)


def _write_checkout(root: Path) -> None:
    (root / "agentos").mkdir()
    (root / "agentos/__init__.py").write_text("")
    (root / "agentos/core.py").write_text("VALUE = 1\n")
    (root / "agentos/user.py").write_text("from .core import VALUE\n")
    (root / impact_map.REGISTRY).write_text(json.dumps(REGISTRY))


class SourceBindingTest(unittest.TestCase):
    """Maps name the commit and registry they were read from, on tempfile checkouts."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "checkout"
        self.root.mkdir()
        _write_checkout(self.root)
        # A tempfile directory is outside Git unless a parent happens to be a repository.
        ceiling = mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": temporary.name})
        ceiling.start()
        self.addCleanup(ceiling.stop)

    def git(self, *args) -> str:
        return subprocess.run(["git", "-C", str(self.root), "-c", "user.name=Test", "-c", "user.email=t@example.com",
                               "-c", "commit.gpgsign=false", *args], env=GIT_ENV, capture_output=True, text=True,
                              check=True, timeout=60).stdout.strip()

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def init(self) -> tuple[str, str]:
        self.git("init", "-q")
        base = self.commit("base")
        (self.root / "agentos/core.py").write_text("VALUE = 2\n")
        (self.root / "notes.txt").write_text("unplanned\n")
        return base, self.commit("head")

    def digest(self) -> str:
        return "sha256:" + hashlib.sha256((self.root / impact_map.REGISTRY).read_bytes()).hexdigest()

    def run_cli(self, *argv) -> tuple[int, str, str]:
        parser = argparse.ArgumentParser()
        impact_map.add_cli(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["code-map", "--repo", str(self.root), *argv])
        out, err = io.StringIO(), io.StringIO()
        return impact_map.cli(args, out, err), out.getvalue(), err.getvalue()

    def test_outside_git_the_commit_is_null_and_the_registry_is_digested(self):
        expected = {"commit": None, "registry_digest": self.digest()}
        self.assertEqual(impact_map.impact(self.root, ["agentos/core.py"])["source"], expected)
        value = impact_map.trace(self.root, MISSION, [])
        self.assertEqual(value["source"], expected)
        self.assertEqual(value["plan"]["source"], expected)
        self.assertEqual(value["observed"]["source"], expected)

    def test_a_checkout_names_its_head_commit_and_a_registry_edit_changes_the_digest(self):
        _, head = self.init()
        before = impact_map.impact(self.root, ["agentos/core.py"])["source"]
        self.assertEqual(before, {"commit": head, "registry_digest": self.digest()})
        self.assertEqual(impact_map.trace(self.root, MISSION)["source"], before)
        (self.root / impact_map.REGISTRY).write_text(json.dumps(REGISTRY, indent=1))
        after = impact_map.impact(self.root, ["agentos/core.py"])["source"]
        self.assertEqual(after["commit"], head)
        self.assertNotEqual(after["registry_digest"], before["registry_digest"])
        self.assertEqual(after["registry_digest"], self.digest())

    def test_a_head_the_checkout_is_not_at_exits_2_naming_both_commits(self):
        base, head = self.init()
        code, out, err = self.run_cli("--base", head, "--head", base)
        self.assertEqual((code, out), (2, ""))
        self.assertIn(base, err)
        self.assertIn(head, err)
        code, out, err = self.run_cli("--head", "no-such-revision", "agentos/core.py")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("no-such-revision", err)
        self.assertIn(head, err)

    def test_the_checkout_head_prints_the_change_map(self):
        base, head = self.init()
        for revision in (head, "HEAD", head[:12]):
            with self.subTest(head=revision):
                code, out, err = self.run_cli("--base", base, "--head", revision)
                self.assertEqual((code, err), (0, ""))
                value = json.loads(out)
                self.assertEqual(value, impact_map.impact(self.root, ["agentos/core.py", "notes.txt"]))
                self.assertEqual(value["source"]["commit"], head)
                self.assertEqual(value["stale_tests"], ["test_core", "test_user"])
                self.assertEqual(value["unknown"], ["notes.txt"])

    def test_path_arguments_alone_print_the_map_with_its_source(self):
        code, out, err = self.run_cli("agentos/user.py", "README.md")
        self.assertEqual((code, err), (0, ""))
        value = json.loads(out)
        self.assertEqual(set(value), {"schema", "source", "paths", "stale_tests", "unknown"})
        self.assertEqual(value["schema"], "agentos.impact-map.v1")
        self.assertEqual(value["source"], {"commit": None, "registry_digest": self.digest()})
        self.assertEqual([row["path"] for row in value["paths"]], ["README.md", "agentos/user.py"])
        self.assertEqual(value["stale_tests"], ["test_user"])
        self.assertEqual(value["unknown"], ["README.md"])

    def test_a_mission_prints_the_criteria_trace(self):
        mission = self.root.parent / "mission.json"
        mission.write_text(json.dumps(MISSION))
        code, out, err = self.run_cli("--mission", str(mission))
        self.assertEqual((code, err), (0, ""))
        value = json.loads(out)
        self.assertEqual(value, impact_map.trace(self.root, MISSION))
        self.assertNotIn("observed", value)
        self.assertEqual([(row["criterion"], row["tests"]) for row in value["criteria"]],
                         [("Core works", ["test_core"]), ("User works", ["test_user"])])
        self.assertEqual(value["source"], {"commit": None, "registry_digest": self.digest()})

    def test_a_mission_with_base_and_head_adds_the_observed_change(self):
        base, head = self.init()
        mission = self.root.parent / "mission.json"
        mission.write_text(json.dumps(MISSION))
        code, out, err = self.run_cli("--mission", str(mission), "--base", base, "--head", head)
        self.assertEqual((code, err), (0, ""))
        value = json.loads(out)
        self.assertEqual(value, impact_map.trace(self.root, MISSION, ["agentos/core.py", "notes.txt"]))
        observed = value["observed"]
        self.assertEqual(observed["changed"], ["agentos/core.py", "notes.txt"])
        self.assertEqual(observed["unplanned"], ["notes.txt"])
        self.assertEqual(observed["untouched"], ["agentos/user.py"])
        self.assertEqual(observed["source"]["commit"], head)
        self.assertEqual(value["criteria"][0]["tests"], ["test_core"])

    def test_an_unreadable_mission_or_mission_with_paths_exits_2(self):
        mission = self.root.parent / "mission.json"
        for content in ("not json", "[]"):
            with self.subTest(content=content):
                mission.write_text(content)
                code, out, err = self.run_cli("--mission", str(mission))
                self.assertEqual((code, out), (2, ""))
                self.assertIn(str(mission), err)
        code, out, err = self.run_cli("--mission", str(self.root.parent / "missing.json"))
        self.assertEqual((code, out), (2, ""))
        mission.write_text(json.dumps(MISSION))
        code, out, err = self.run_cli("--mission", str(mission), "agentos/core.py")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("no path arguments", err)


if __name__ == "__main__":
    unittest.main()
