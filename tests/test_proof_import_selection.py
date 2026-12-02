"""Bounded release proof imports over the real tree and disposable sources."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agentos import rule_registry, test_impact


ROOT = Path(__file__).resolve().parents[1]


def release_scope(root, paths):
    manifest = SimpleNamespace(
        entries=[{"old_path": path, "new_path": path, "change_kind": "modified"}
                 for path in paths], digest="fixture-manifest")
    with patch.object(test_impact, "generate_manifest", return_value=manifest):
        return test_impact.plan_release_impact(root, "base", "candidate")


class RepositoryProofImportSelectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.proofs = test_impact.disposable_command_proofs(ROOT)
        cls.references = test_impact.test_references(ROOT)

    def setUp(self):
        self.enterContext(patch.object(test_impact, "test_references", return_value=self.references))

    def test_queue_groom_direct_import_is_added_to_release_selection(self):
        path = "agentos/queue_groom.py"
        proof = "tools/postgres_groom_sweep_proof.py"
        self.assertIn(proof, test_impact.import_selected_proofs(ROOT, [path], set(), self.proofs))
        scope = release_scope(ROOT, [path])
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertIn(proof, scope["modules"])
        self.assertIn(proof, scope["import_selected_proofs"])

    def test_delivery_execution_is_reached_through_its_tools_helper(self):
        path = "agentos/storage/delivery_execution.py"
        proof = "tools/postgres_delivery_settlement_proof.py"
        helper = "tools/postgres_delivery_execution_cases.py"
        self.assertNotIn(path, test_impact._module_level_imports(str(ROOT), proof))
        self.assertIn(helper, test_impact._module_level_imports(str(ROOT), proof))
        self.assertIn(path, test_impact._module_level_imports(str(ROOT), helper))
        self.assertIn(proof, test_impact.import_selected_proofs(ROOT, [path], set(), self.proofs))
        scope = release_scope(ROOT, [path])
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertIn(proof, scope["modules"])

    def test_service_hub_adds_nothing_beyond_existing_selection(self):
        paths = ["agentos/service.py"]
        self.assertEqual(test_impact.import_selected_proofs(ROOT, paths, set(), self.proofs), [])
        with patch.object(test_impact, "import_selected_proofs", return_value=[]):
            existing = release_scope(ROOT, paths)
        scope = release_scope(ROOT, paths)
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertEqual(scope, existing)
        self.assertNotIn("import_selected_proofs", scope)

    def test_spec_gate_selects_its_direct_test_importers(self):
        scope = release_scope(ROOT, ["agentos/spec_gate.py"])
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertIn("test_planning_consistency", scope["modules"])
        self.assertIn("test_rule_registry", scope["modules"])

    def test_every_check_source_selects_its_declared_readers(self):
        for path in rule_registry.CHECK_SOURCES:
            with self.subTest(path=path):
                scope = release_scope(ROOT, [path])
                self.assertEqual(scope["kind"], "focused", scope)
                self.assertTrue(set(rule_registry.CHECK_SOURCE_READERS) <= set(scope["modules"]))

    def test_ios_payload_modules_select_the_ios_contract(self):
        # PRs 1581 and 1585 reshaped the iOS payloads through these modules.
        for path in ("agentos/payment_routes.py", "agentos/review_queue.py"):
            with self.subTest(path=path):
                self.assertIn(path, test_impact.proof_reach(str(ROOT), test_impact.IOS_CONTRACT_PROOF))
                scope = release_scope(ROOT, [path])
                self.assertEqual(scope["kind"], "focused", scope)
                self.assertIn("test_ios_contract", scope["modules"])

    def test_module_outside_the_ios_contract_reach_does_not_select_it(self):
        path = "agentos/chunking.py"
        self.assertNotIn(path, test_impact.proof_reach(str(ROOT), test_impact.IOS_CONTRACT_PROOF))
        scope = release_scope(ROOT, [path])
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertNotIn("test_ios_contract", scope["modules"])


class SyntheticProofImportSelectionTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "candidate"
        self.driver = Path(directory.name) / "driver"
        self.proofs = []
        self.write("agentos/__init__.py")
        self.write("tools/__init__.py")
        self.write("agentos/changed.py")

    def write(self, path, source="", *, root=None):
        file = (root or self.root) / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(source, encoding="utf-8")

    def proof(self, name, source="from agentos import changed\n"):
        path = f"tools/postgres_{name}_proof.py"
        self.proofs.append(path)
        self.write(path, source)
        self.write(path, source, root=self.driver)
        return path

    def select(self, paths=("agentos/changed.py",), selected=()):
        return test_impact.import_selected_proofs(self.root, paths, set(selected), self.proofs)

    def test_cap_is_sorted_and_counts_only_existing_unselected_registered_proofs(self):
        proofs = [self.proof(f"case_{number:02}") for number in reversed(range(10))]
        self.proofs.extend(["tools/postgres_missing_proof.py"] * 2)
        self.write("tools/postgres_unregistered_proof.py", "from agentos import changed\n")
        selected = set(sorted(proofs)[:2])
        additions = self.select(selected=selected)
        self.assertEqual(additions, sorted(set(proofs) - selected)[:6])
        self.assertEqual(len(additions), 6)

    def test_ninth_importer_is_a_hub_but_eight_unselected_importers_are_allowed(self):
        proofs = [self.proof(f"case_{number}") for number in range(9)]
        self.assertEqual(self.select(), [])
        self.assertEqual(self.select(selected=[proofs[0]]), sorted(proofs[1:])[:6])

    def test_hub_does_not_hide_a_rare_import_and_cap_applies_across_modules(self):
        for number in range(9):
            self.proof(f"hub_{number}")
        self.write("agentos/other.py")
        rare = self.proof("rare", "from agentos import changed, other\n")
        paths = ["agentos/changed.py", "agentos/other.py"]
        self.assertEqual(self.select(paths), [rare])
        self.write("agentos/third.py")
        extra = [self.proof(f"extra_{number}", "from agentos import third\n") for number in range(6)]
        self.assertEqual(self.select([*paths, "agentos/third.py"]), sorted([rare, *extra])[:6])

    def test_only_module_level_tools_helpers_are_followed_with_cycles_deduplicated(self):
        proof = self.proof("via_helper", "from tools import first, second\n")
        self.write("tools/first.py", "from . import second\nfrom agentos import bridge\n"
                   "def run():\n    from tools import lazy\n")
        self.write("tools/second.py", "from tools import first\nfrom agentos import changed\n")
        self.write("tools/lazy.py", "from agentos import hidden\n")
        self.write("agentos/bridge.py", "from agentos import indirect\n")
        self.write("agentos/indirect.py")
        self.write("agentos/hidden.py")
        self.assertEqual(self.select(), [proof])
        self.assertEqual(self.select(["agentos/indirect.py", "agentos/hidden.py"]), [])
        self.assertEqual(self.select(["tools/second.py"]), [proof])
        self.assertEqual(self.select(["README.md"]), [])

    def plan(self, selected=(), support=None):
        self.write(test_impact.GATE_MANIFEST,
                   json.dumps({"disposable_command_proofs": self.proofs}), root=self.driver)
        for module in (*test_impact.RELEASE_WIDE_MODULES, "test_existing"):
            self.write(f"tests/{module}.py")
        mapping = {"modules": [{"path": "agentos/changed.py",
                                "focused_test_modules": ["test_existing"]}]}
        with (patch("agentos.release_checks.DRIVER_ROOT", self.driver),
              patch.object(test_impact, "load_architecture_module_map", return_value=mapping),
              patch.object(test_impact, "merged_support_checks", return_value=support or {}),
              patch.object(test_impact, "file_obligations", return_value=set(selected))):
            return release_scope(self.root, ["agentos/changed.py"])

    def test_seventeenth_direct_importer_is_selected_and_recorded_as_overflow(self):
        importers = ["test_existing", *(f"test_reader_{number:02}" for number in range(15))]
        for module in importers:
            self.write(f"tests/{module}.py", "from agentos import changed\n", root=self.driver)
            self.write(f"tests/{module}.py")
        scope = self.plan()
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertEqual(scope["modules"], sorted([*test_impact.RELEASE_WIDE_MODULES, *importers]))
        self.assertEqual(scope["direct_import_overflow"], {})
        self.write("tests/test_seventeenth.py", "import agentos.changed\n", root=self.driver)
        self.write("tests/test_seventeenth.py")
        scope = self.plan()
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertEqual(scope["modules"], sorted([
            *test_impact.RELEASE_WIDE_MODULES, *importers, "test_seventeenth"]))
        self.assertEqual(scope["direct_import_overflow"],
                         {"agentos/changed.py": {"importers": 17, "omitted": []}})

    def test_overflowing_path_keeps_its_support_and_safety_checks(self):
        for number in range(40):
            self.write(f"tests/test_reader_{number:02}.py", "from agentos import changed\n", root=self.driver)
            self.write(f"tests/test_reader_{number:02}.py")
        for module in ("test_safety", "test_support"):
            self.write(f"tests/{module}.py")
        with patch.dict("agentos.release_checks.SAFETY_CHECKS",
                        {"agentos/changed.py": ("test_safety.SafetyTest.test_boundary",)}):
            scope = self.plan(support={"agentos/changed.py": ("test_support",)})
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertEqual(scope["direct_import_overflow"]["agentos/changed.py"]["importers"], 40)
        self.assertIn("test_safety.SafetyTest.test_boundary", scope["modules"])
        self.assertIn("test_support", scope["modules"])

    def test_only_direct_driver_test_importers_of_changed_modules_are_added(self):
        sources = {
            "test_direct": "from agentos.changed import run as renamed\n",
            "test_lazy": "def check():\n    import agentos.changed\n",
            "test_star": "from agentos.changed import *\n",
            "test_unchanged": "from agentos import unchanged\n",
            "test_prefix": "import agentos.changed_extra\n",
            "test_indirect": "from tests.test_direct import helper\n",
            "test_via_helper": "from tests.support import helper\n",
            "support": "from agentos import changed\n",
        }
        for module, source in sources.items():
            self.write(f"tests/{module}.py", source, root=self.driver)
            self.write(f"tests/{module}.py")  # Candidate imports cannot erase driver obligations.
        self.write("tests/test_candidate_only.py", "from agentos import changed\n")
        scope = self.plan()
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertEqual(scope["modules"], sorted([
            *test_impact.RELEASE_WIDE_MODULES, "test_existing", "test_direct", "test_lazy", "test_star"]))

    def test_overflow_is_per_module_and_does_not_drop_declared_readers(self):
        hub = rule_registry.CHECK_SOURCES[0]
        hubs = {f"test_hub_{number}" for number in range(17)}
        references = {name: {"import:agentos.spec_gate"} for name in hubs}
        references.update({"test_rare": {"import:agentos.changed"},
                           "tools/postgres_proof.py": {"import:agentos.changed"},
                           "test_tool": {"import:tools.changed"}})
        additions, overflow = test_impact.direct_import_checks(
            references, [hub, "agentos/changed.py", "tools/changed.py", hub])
        self.assertEqual(additions, {"test_rare", *hubs, *rule_registry.CHECK_SOURCE_READERS})
        self.assertEqual(overflow, {hub: {"importers": 17, "omitted": []}})

    def test_plan_uses_driver_registry_and_records_only_additions(self):
        existing = self.proof("existing")
        added = self.proof("added")
        unregistered = "tools/postgres_candidate_only_proof.py"
        self.write(unregistered, "from agentos import changed\n")
        self.write(test_impact.GATE_MANIFEST,
                   json.dumps({"disposable_command_proofs": [unregistered]}))
        scope = self.plan(selected=[existing])
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertEqual(scope["import_selected_proofs"], [added])
        self.assertEqual(scope["modules"], sorted([
            *test_impact.RELEASE_WIDE_MODULES, "test_existing", existing, added]))

    def test_source_reading_error_discards_all_additions_and_keeps_existing_selection(self):
        existing = self.proof("existing")
        self.proof("a_valid")
        broken = self.proof("z_unreadable")
        read_text = Path.read_text

        def read(path, *args, **kwargs):
            if path == self.root / broken:
                raise OSError("fixture source unavailable")
            return read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", read):
            scope = self.plan(selected=[existing])
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertNotIn("import_selected_proofs", scope)
        self.assertEqual(scope["modules"], sorted([
            *test_impact.RELEASE_WIDE_MODULES, "test_existing", existing]))

    def test_unexpected_helper_error_preserves_the_map_selection(self):
        with patch.object(test_impact, "import_selected_proofs", side_effect=RuntimeError("fixture")):
            scope = self.plan()
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertNotIn("import_selected_proofs", scope)
        self.assertEqual(scope["modules"], sorted([
            *test_impact.RELEASE_WIDE_MODULES, "test_existing"]))


if __name__ == "__main__":
    unittest.main()
