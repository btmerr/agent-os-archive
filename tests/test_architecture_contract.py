"""Fixture-backed proof of the read-only architecture contract."""

from __future__ import annotations

import ast
import datetime
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from agentos import architecture_contract, policy, test_impact
from agentos.architecture_contract import (
    MODULE_MAP_FIELDS,
    MODULE_MAP_REGENERATION,
    ArchitectureContractError,
    StaleArchitectureBinding,
    build_architecture_projection,
    classify_dependency,
    evaluate_sunset,
    load_architecture_module_map,
    observe_binding,
    production_module_inventory,
    regenerate_module_map,
    require_projection_binding,
)
from agentos.oracle.planner import planning_impact_snapshot
from agentos.review_lenses import select_lenses
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


ROOT = Path(__file__).resolve().parents[1]
CASES = json.loads((
    ROOT / "tests/fixtures/architecture_contract/cases.json"
).read_text(encoding="utf-8"))


STRUCTURAL_TEST_MODULES = {
    "test_structure_ratchet": "Repository-wide structure and history.",
    "test_structure_ratchet_lane": "Contained structure measurements.",
    "test_gate_contracts": "Cross-cutting gate contracts.",
    "test_architecture_contract": "Architecture declarations.",
    "test_native_evidence": "Native proof coverage.",
    "test_sql_cost_patterns": "Repository-wide SQL cost patterns.",
}


def read_support_checks(source):
    """Read only the literal declaration, without importing executable code."""
    tree = ast.parse(source)
    return next(
        ast.literal_eval(node.value) for node in tree.body
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "SUPPORT_CHECKS"
            for target in node.targets))


def missing_canonical_coverage(manifest, module_map, support_checks, structural):
    canonical = {name for lane in manifest["canonical_lanes"] for name in lane}
    focused = {name for entry in module_map["modules"]
               if isinstance(entry["focused_test_modules"], list)
               for name in entry["focused_test_modules"]}
    supported = set()
    for checks in support_checks.values():
        for reference in checks:
            match = re.fullmatch(r"(?:tests\.)?(test_\w+)(?:\.\w+)*", reference)
            if match:
                supported.add(match[1])
    return sorted(canonical - focused - supported - set(structural))


def missing_adapter_consumer_coverage(root, manifest, module_map):
    """Find canonical class imports without executing adapters or tests."""
    return test_impact.undeclared_adapter_consumers(root, manifest, module_map)


class AdapterConsumerCoverageTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = "agentos/runner/example.py"
        sources = {
            self.path: 'raise RuntimeError("Do not execute")\n'
                       'class FixtureAdapter:\n    def prepare_run(self): pass\n'
                       'OTHER = None\n',
            "tests/test_a.py": "from agentos.runner.example import FixtureAdapter\n",
            "tests/test_z.py": "def test_local_import():\n"
                               "    from agentos.runner.example import FixtureAdapter as Adapter\n",
            "tests/test_other.py": "from agentos.runner.example import OTHER\n",
            "tests/test_noncanonical.py": "from agentos.runner.example import FixtureAdapter\n",
        }
        for relative, source in sources.items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source, encoding="utf-8")
        self.manifest = {"canonical_lanes": [["test_z", "test_other"], ["test_a"]]}

    def assert_coverage(self, root, manifest, module_map):
        missing = missing_adapter_consumer_coverage(root, manifest, module_map)
        self.assertFalse(missing, "Undeclared adapter consumers: " + "; ".join(
            f"{path}: {', '.join(names)}" for path, names in missing.items()))

    def fixture_map(self, focused):
        return {"modules": [{"path": self.path, "focused_test_modules": focused}]}

    def test_omission_names_the_row_and_every_missing_consumer(self):
        with self.assertRaisesRegex(
                AssertionError, r"Undeclared adapter consumers: agentos/runner/example\.py: test_a, test_z$"):
            self.assert_coverage(self.root, self.manifest, self.fixture_map([]))

    def test_unknown_declaration_is_missing_coverage(self):
        self.assertEqual(missing_adapter_consumer_coverage(
            self.root, self.manifest, self.fixture_map({"status": "unknown"})),
            {self.path: ["test_a", "test_z"]})

    def test_complete_declaration_is_accepted(self):
        self.assert_coverage(self.root, self.manifest,
                             self.fixture_map(["test_a", "test_z"]))

    def test_importing_only_another_name_does_not_require_coverage(self):
        manifest = {"canonical_lanes": [["test_other"]]}
        self.assert_coverage(self.root, manifest, self.fixture_map([]))

    def test_contract_and_planning_readiness_share_one_decision(self):
        shared = test_impact.undeclared_adapter_consumers
        with mock.patch.object(test_impact, "undeclared_adapter_consumers", wraps=shared) as decision:
            self.assertEqual(missing_adapter_consumer_coverage(
                self.root, self.manifest, self.fixture_map(["test_a"])), {self.path: ["test_z"]})
        decision.assert_called_once_with(self.root, self.manifest, self.fixture_map(["test_a"]))

    def test_intended_relationship_agrees_with_the_import_it_predicts(self):
        intended = {self.path: ["test_other", "test_noncanonical"]}
        for focused, expected in (([], ["test_a", "test_other", "test_z"]),
                                  (["test_a", "test_z"], ["test_other"]),
                                  (["test_a", "test_other", "test_z"], [])):
            with self.subTest(focused=focused):
                found = test_impact.undeclared_adapter_consumers(
                    self.root, self.manifest, self.fixture_map(focused), intended=intended)
                self.assertEqual(found, {self.path: expected} if expected else {})
        (self.root / "tests/test_other.py").write_text(
            "from agentos.runner.example import FixtureAdapter\n", encoding="utf-8")
        self.assertEqual(missing_adapter_consumer_coverage(
            self.root, self.manifest, self.fixture_map(["test_a", "test_z"])), {self.path: ["test_other"]})
        self.assertEqual(test_impact.undeclared_adapter_consumers(
            self.root, self.manifest, self.fixture_map([]), tests=["test_other"]),
            {self.path: ["test_other"]})

    def test_repository_adapters_declare_every_canonical_consumer(self):
        manifest = json.loads((ROOT / "tests/gate_manifest.json").read_text())
        module_map = json.loads((ROOT / "agentos/architecture_modules.json").read_text())
        self.assert_coverage(ROOT, manifest, module_map)
        grok = next(entry for entry in module_map["modules"]
                    if entry["path"] == "agentos/runner/grok.py")
        self.assertIn("test_adapters", grok["focused_test_modules"])
        self.assertIn("test_cli_conformance", grok["focused_test_modules"])


class CanonicalCoverageTest(unittest.TestCase):
    def assert_coverage(self, manifest, module_map, support_checks, structural):
        missing = missing_canonical_coverage(
            manifest, module_map, support_checks, structural)
        self.assertFalse(missing, "Undeclared canonical test modules: "
                         + ", ".join(missing))

    def test_every_canonical_module_has_declared_coverage(self):
        manifest = json.loads((ROOT / "tests/gate_manifest.json").read_text())
        module_map = json.loads((ROOT / "agentos/architecture_modules.json").read_text())
        support = read_support_checks((ROOT / "agentos/release_checks.py").read_text())
        self.assert_coverage(manifest, module_map, support, STRUCTURAL_TEST_MODULES)

    def test_undeclared_modules_are_all_reported_in_sorted_order(self):
        manifest = {"canonical_lanes": [["test_z", "test_a"], [], ["test_m", "test_z"]]}
        with self.assertRaisesRegex(
                AssertionError, "Undeclared canonical test modules: test_a, test_m, test_z$"):
            self.assert_coverage(manifest, {"modules": []}, {}, {})

    def test_each_coverage_source_is_recognized(self):
        manifest = {"canonical_lanes": [["test_example"]]}
        for focused, support, structural in (
                (["test_example"], {}, {}),
                ([], {"tools/example.py": ("test_example",)}, {}),
                ([], {}, {"test_example": "Fixture structural exception."})):
            with self.subTest(focused=focused, support=support, structural=structural):
                self.assert_coverage(manifest, {"modules": [
                    {"focused_test_modules": {"status": "unknown"}},
                    {"focused_test_modules": focused}]}, support, structural)

    def test_support_references_resolve_to_the_owning_module_without_execution(self):
        support = read_support_checks('''
raise RuntimeError("This module must never execute")
SUPPORT_CHECKS = {
    "tools/example.py": ("test_example.Case.test_method",),
    "docs/example.md": ("tests.test_other.Case.test_method",),
}
''')
        self.assert_coverage({"canonical_lanes": [["test_example"], ["test_other"]]},
                             {"modules": []}, support, {})

    def test_proof_paths_and_support_keys_do_not_declare_test_modules(self):
        support = {"test_key": ("tools/test_proof.py", "tools/unrelated_proof.py")}
        with self.assertRaisesRegex(
                AssertionError, "Undeclared canonical test modules: test_key, test_proof$"):
            self.assert_coverage({"canonical_lanes": [["test_proof", "test_key"]]},
                                 {"modules": []}, support, {})

    def test_planning_consistency_covers_all_three_production_consumers(self):
        entries = {entry["path"]: entry for entry in
                   load_architecture_module_map(ROOT)["modules"]}
        for path in ("agentos/oracle/planner.py", "agentos/planning_amendments.py",
                     "agentos/planning_consistency.py"):
            with self.subTest(path=path):
                self.assertIn("test_planning_consistency",
                              entries[path]["focused_test_modules"])


class ArchitectureProjectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binding = observe_binding(ROOT)
        cls.projection = build_architecture_projection(ROOT, cls.binding)

    def test_projection_is_machine_readable_and_exactly_base_bound(self):
        encoded = json.dumps(self.projection, sort_keys=True)
        self.assertIn("agentos-architecture-contract.v1", encoded)
        self.assertEqual(
            {key: self.projection["binding"][key] for key in self.binding},
            self.binding)
        require_projection_binding(self.projection, self.binding)

    def test_stale_base_and_tree_are_explicitly_refused(self):
        for key in ("base_commit", "tree_digest"):
            stale = dict(self.binding)
            stale[key] = "0" * 40
            with self.subTest(key=key), self.assertRaises(
                    StaleArchitectureBinding) as raised:
                build_architecture_projection(ROOT, stale)
            self.assertEqual(raised.exception.code,
                             "architecture_contract.stale_binding")

    def test_every_declared_fact_names_its_existing_owner(self):
        declared = [fact for fact in self.projection["facts"]
                    if fact["status"] == "declared"]
        self.assertTrue(declared)
        self.assertTrue(all(
            fact["source"]["path"] and fact["source"]["symbol"]
            for fact in declared))
        self.assertTrue(all(
            fact["grants_mission_authority"] is False for fact in declared))

    def test_authority_shape_drift_is_fixture_visible(self):
        by_status = {
            status: [fact for fact in self.projection["facts"]
                     if fact["status"] == status]
            for status in ("declared", "unknown")
        }
        protected = sorted(
            fact["id"] for fact in by_status["declared"]
            if fact["category"] == "protected_surfaces")
        declared_categories = sorted({
            fact["category"] for fact in by_status["declared"]})
        unknown_categories = sorted(
            fact["category"] for fact in by_status["unknown"])
        self.assertEqual(protected,
                         CASES["authority_shape"]["protected_surfaces"])
        self.assertEqual(
            declared_categories,
            sorted(CASES["authority_shape"]["declared_categories"]
                   + CASES["authority_shape"]["unknown_categories"]))
        self.assertEqual(unknown_categories, [])

    def test_projection_reads_live_authority_instead_of_a_copy(self):
        original = policy.FLOOR_MODULES
        with mock.patch.object(
                policy, "FLOOR_MODULES", original + ("fixture/new_floor.py",)):
            changed = build_architecture_projection(ROOT, self.binding)
        fact = next(item for item in changed["facts"]
                    if item["id"] == "policy.floor_modules")
        self.assertIn("fixture/new_floor.py", fact["value"])
        self.assertNotEqual(changed["projection_digest"],
                            self.projection["projection_digest"])

    def test_reader_refuses_legacy_authority_shape_drift(self):
        with mock.patch.object(policy, "FLOOR_MODULES", {"old": "shape"}):
            with self.assertRaises(ArchitectureContractError) as raised:
                build_architecture_projection(ROOT, self.binding)
        self.assertEqual(raised.exception.code,
                         "architecture_contract.authority_drift")

    def test_declared_surfaces_and_catalogs_are_exposed_without_guessing(self):
        facts = {fact["id"]: fact for fact in self.projection["facts"]}
        self.assertIn("agentos/policy.py",
                      facts["policy.floor_modules"]["value"])
        self.assertIn("agentos/service.py",
                      facts["admission.protected_prefixes"]["value"])
        generated = facts["manifest.artifact_policy"]["value"]
        self.assertEqual(generated["generated_attribute"],
                         "agentos-generated")
        self.assertTrue(facts["static.proof_sources"]["value"]["source_files"])
        for category in CASES["authority_shape"]["unknown_categories"]:
            fact = next(item for item in self.projection["facts"]
                        if item["category"] == category)
            self.assertEqual(fact["status"], "declared")
            self.assertEqual(fact["source"]["path"],
                             "agentos/architecture_modules.json")
            self.assertTrue(all(
                item["grants_mission_authority"] is False
                for item in fact["value"]))

    def test_map_covers_inventory_and_detailed_domains_are_concrete(self):
        module_map = load_architecture_module_map(ROOT)
        inventory = list(production_module_inventory(ROOT))
        self.assertEqual(
            [entry["path"] for entry in module_map["modules"]], inventory)
        # The registry lists every module and counts them. A hard-coded total here
        # only made each Build that adds a module edit this test too, and Builds
        # without it in scope failed (E02, E05, E11 on 2026-10-25; PX03 on 10-29).
        self.assertEqual(module_map["module_count"], len(inventory))
        self.assertIn("agentos/main_red.py", inventory)
        reissue = next(entry for entry in module_map['modules']
                       if entry['path'] == 'agentos/gate_reissue.py')
        self.assertEqual(reissue['focused_test_modules'], ['test_gate_reissue'])
        reconciliation = next(entry for entry in module_map["modules"]
                              if entry["path"] == "agentos/build_reconciliation.py")
        self.assertIn("test_build_reconciliation", reconciliation["focused_test_modules"])
        detailed = {
            "admission", "delivery", "merge_grant", "workflow_reducer",
            "obligation_contract", "access_broker", "fly_gate", "planning",
            "candidate_pipeline", "routing",
            "corrective_replan", "program_contract", "brain_senses",
            "program_product", "brain_autopilot", "sense_loop",
        }
        entries = [entry for entry in module_map["modules"]
                   if isinstance(entry["domain_owner"], str)]
        self.assertTrue(detailed <= {entry["domain_owner"] for entry in entries})
        for owner in detailed:
            # A domain can also own coarse records. Those must not overwrite
            # its concrete declarations merely by sorting later in the map.
            self.assertTrue(any(all(value != {"status": "unknown"}
                                    for field, value in entry.items() if field != "path")
                                for entry in entries if entry["domain_owner"] == owner), owner)

    def test_unknown_counts_and_digest_change_on_refinement(self):
        original = load_architecture_module_map(ROOT)
        payload = {key: original[key]
                   for key in ("schema", "version", "modules")}
        fixture = json.loads(json.dumps(payload))
        fixture["modules"][0]["domain_owner"] = {"status": "unknown"}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "map.json"
            path.write_text(json.dumps(fixture), encoding="utf-8")
            original = load_architecture_module_map(
                ROOT, map_path=path,
                production_modules=production_module_inventory(ROOT))
            refined = json.loads(json.dumps(fixture))
            refined["modules"][0]["domain_owner"] = "coarse-owner"
            path.write_text(json.dumps(refined), encoding="utf-8")
            changed = load_architecture_module_map(
                ROOT, map_path=path,
                production_modules=production_module_inventory(ROOT))
        self.assertEqual(changed["unknown_count"],
                         original["unknown_count"] - 1)
        self.assertEqual(changed["known_count"], original["known_count"] + 1)
        self.assertNotEqual(changed["digest"], original["digest"])

    def test_module_map_regeneration_satisfies_the_inventory_pin(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("kept.py", "added.py"):
                (root / "agentos" / name).parent.mkdir(exist_ok=True)
                (root / "agentos" / name).write_text("", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_kept.py").write_text("", encoding="utf-8")
            entry = {"path": "agentos/kept.py", **{field: ["x"] for field in MODULE_MAP_FIELDS},
                     "domain_owner": "x", "purpose": "x", "allowed_dependency_direction": "x",
                     "focused_test_modules": ["test_kept"]}
            mapped = root / "agentos" / "architecture_modules.json"
            mapped.write_text(json.dumps({"schema": "agentos-architecture-modules.v1", "version": 1,
                                          "modules": [entry, {**entry, "path": "agentos/gone.py"}]},
                                         indent=1) + "\n", encoding="utf-8")
            with self.assertRaises(ArchitectureContractError) as raised:
                load_architecture_module_map(root)
            self.assertIn(MODULE_MAP_REGENERATION, str(raised.exception))
            self.assertTrue(MODULE_MAP_REGENERATION.startswith(
                "regenerate: python3 -m agentos.architecture_contract --write-module-map,"))
            self.assertEqual(regenerate_module_map(root),
                             ["added agentos/added.py", "removed agentos/gone.py"])
            module_map = load_architecture_module_map(root)
            inventory = list(production_module_inventory(root))
            self.assertEqual([item["path"] for item in module_map["modules"]], inventory)
            self.assertEqual(module_map["module_count"], len(inventory))
            self.assertIn(entry, module_map["modules"])
            written = mapped.read_bytes()
            self.assertEqual(regenerate_module_map(root), [])
            self.assertEqual(mapped.read_bytes(), written)

    def test_map_validation_rejects_missing_stale_malformed_and_absent_test(self):
        original = load_architecture_module_map(ROOT)
        canonical = {key: original[key]
                     for key in ("schema", "version", "modules")}
        inventory = production_module_inventory(ROOT)
        cases = []
        missing = json.loads(json.dumps(canonical))
        missing["modules"].pop()
        cases.append((missing, "architecture_contract.module_map_missing_modules"))
        stale = json.loads(json.dumps(canonical))
        stale["modules"].append({
            **stale["modules"][-1], "path": "agentos/stale_module.py"})
        cases.append((stale, "architecture_contract.module_map_stale_paths"))
        malformed = json.loads(json.dumps(canonical))
        malformed["modules"][0]["purpose"] = []
        cases.append((malformed, "architecture_contract.module_map_malformed"))
        absent = json.loads(json.dumps(canonical))
        absent["modules"][0]["focused_test_modules"] = ["test_absent_987"]
        cases.append((
            absent, "architecture_contract.module_map_absent_focused_tests"))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "map.json"
            for payload, code in cases:
                with self.subTest(code=code):
                    path.write_text(json.dumps(payload), encoding="utf-8")
                    with self.assertRaises(ArchitectureContractError) as raised:
                        load_architecture_module_map(
                            ROOT, map_path=path,
                            production_modules=inventory)
                    self.assertEqual(raised.exception.code, code)


class ContainedCheckoutTest(unittest.TestCase):
    def test_binding_git_runs_with_the_harness_owner_override(self):
        # Contained verification runs this module's git as the sandbox user in
        # a worktree the cell parent owns; without safe.directory every call
        # fails and setUpClass above never binds (live 2026-10-27).
        seen = []

        def fake_run(argv, **kwargs):
            seen.append((tuple(argv), kwargs.get("env") or {}))
            if argv[1:] == ["remote", "get-url", "origin"]:
                out = "git@github.com:btmerr/agent-os-v1.git\n"
            else:
                out = "0" * 40 + "\n"
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

        with mock.patch.object(architecture_contract.subprocess, "run", fake_run):
            binding = observe_binding(ROOT)
        self.assertEqual(binding["base_commit"], "0" * 40)
        self.assertEqual([list(argv[1:3]) for argv, _ in seen],
                         [["remote", "get-url"], ["rev-parse", "HEAD"],
                          ["rev-parse", "HEAD^{tree}"]])
        for argv, env in seen:
            with self.subTest(argv=argv):
                self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
                self.assertEqual(env["GIT_CONFIG_KEY_0"], "safe.directory")
                self.assertEqual(env["GIT_CONFIG_VALUE_0"], "*")
                self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
                self.assertNotIn("HOME", env)


class DependencyAndSunsetFixtureTest(unittest.TestCase):
    def test_allowed_forbidden_and_unknown_relationships(self):
        for case in CASES["dependencies"]:
            with self.subTest(case=case["id"]):
                finding = classify_dependency(
                    case["source"], case["dependency"])
                self.assertEqual(finding["classification"],
                                 case["classification"])
                self.assertEqual(finding["authority"], "advisory")
                self.assertFalse(finding["grants_mission_authority"])

    def test_active_expired_and_removed_exceptions_follow_sunset_boundary(self):
        for case in CASES["sunsets"]:
            entry = (
                case["id"], "fixture.py", "marker", case["expires"],
                "successor", "fixture",
            )
            result = evaluate_sunset(
                entry,
                today=datetime.date.fromisoformat(case["today"]),
                present=case["present"])
            with self.subTest(case=case["id"]):
                self.assertEqual(result["status"], case["status"])
                self.assertEqual(result["mechanical_result"],
                                 case["mechanical_result"])


class SharedConsumerTest(unittest.TestCase):
    def test_planning_and_review_receive_the_identical_projection(self):
        repository = {
            "root": ROOT.as_posix(), "slug": self._binding()[
                "repository_identity"],
            "base_commit": self._binding()["base_commit"],
            "tree_digest": self._binding()["tree_digest"],
        }
        snapshot = planning_impact_snapshot(
            _EmptyGraph(), repository, repo_root=ROOT.as_posix())
        projected = snapshot["architecture_projection"]
        selection = select_lenses(
            "high", ["agentos/graph.py"], repository=repository,
            architecture_projection=projected)
        self.assertEqual(selection.as_dict()["architecture_projection"],
                         projected)
        self.assertEqual(
            projected["module_map"], {
                **{key: load_architecture_module_map(ROOT)[key]
                   for key in ("schema", "version", "digest", "module_count",
                               "known_count", "unknown_count")}})

    @staticmethod
    def _binding():
        return observe_binding(ROOT)


class _EmptyGraph:
    def impact_dossier_nodes(self, repository_identity, *, limit=1000):
        return []

    def nodes_of_type(self, _node_type, *, limit=100000):
        return []


if __name__ == "__main__":
    unittest.main()
