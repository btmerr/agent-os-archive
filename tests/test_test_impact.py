from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import test_impact as test_impact_mod
from agentos import verification_preflight
from agentos.manifest import generate_manifest
from agentos.service import MissionService
from agentos.test_impact import (
    TestImpactError, plan_test_impact, run_verification_commands,
    stale_unwritable_test_remedy,
)
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


from agentos.test_impact import (  # noqa: E402 -- the scan lives where the list is used
    _MARKER_FAMILY_A, _MARKER_FAMILY_C, _MARKER_FAMILY_D, _code_without_comments_or_docstrings,
    _family_e_hit, _family_f_hit, hermetic_marker_hits as _scan_forbidden_markers)


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class GatePoolWorkerImportTest(unittest.TestCase):
    def test_pool_worker_starts_without_tools_shadowing_the_standard_library(self):
        # tools/operator.py shadows the standard library's operator module when
        # tools/ is first on sys.path. Without site's early imports (as on the
        # Linux check cell) a worker started without -P died at import.
        import sys
        argv = [sys.executable, "-S", *test_impact_mod.GATE_POOL_WORKER[1:-1], "--help"]
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(argv, cwd=root, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertIn("-P", test_impact_mod.GATE_POOL_WORKER)


class GeneratedDocumentDependencyTest(unittest.TestCase):
    def test_rule_registry_dependency_names_the_enforced_document_and_remedy(self):
        [dependency] = test_impact_mod.generated_document_dependencies(["agentos/rule_registry.py"])
        self.assertEqual(dependency.source_paths, ("agentos/rule_registry.py",))
        self.assertEqual(dependency.document_path, "docs/RULES.md")
        self.assertEqual(dependency.regeneration_instruction,
                         "regenerate: python3 -m agentos.rule_registry --write-doc")

    def test_source_prefixes_and_repeated_sources_select_one_dependency(self):
        select = test_impact_mod.generated_document_dependencies
        self.assertEqual(select(["agentos/rule_registry.py", "agentos/rule_registry.py"]),
                         select(["agentos/rule_registry.py"]))
        expected = select(["agentos/rule_registry.py", "agentos/mcp.py"])
        # agentos/mcp.py feeds both docs/MCP.md and the Work and Build matrix.
        self.assertEqual([item.document_path for item in expected],
                         ["docs/RULES.md", "docs/MCP.md", "docs/WORK_BUILD_CAPABILITIES.md"])
        expected = select(["agentos/rule_registry.py", "agentos/mcp.py", "agentos/invariants.py",
                           "agentos/feature_registry.py"])
        self.assertEqual([item.document_path for item in expected],
                         ["docs/RULES.md", "docs/MCP.md", "docs/INVARIANTS.md", "docs/FEATURES.md",
                          "docs/WORK_BUILD_CAPABILITIES.md"])
        for paths in (["agentos/"], ["agentos/", "agentos/rule_registry.py", "agentos/mcp.py", "docs/"]):
            with self.subTest(paths=paths):
                self.assertEqual(select(paths), expected)

    def test_pinned_tool_count_and_module_inventory_name_their_regeneration(self):
        select = test_impact_mod.generated_document_dependencies
        tools, matrix = select(["agentos/mcp.py"])
        self.assertEqual((tools.document_path, tools.regeneration_instruction),
                         ("docs/MCP.md", "regenerate: python3 -m agentos.mcp --write-doc"))
        self.assertEqual((matrix.document_path, matrix.regeneration_instruction),
                         ("docs/WORK_BUILD_CAPABILITIES.md",
                          "regenerate: python3 -m agentos.work_contract_matrix --write"))
        [modules] = select([], ["agentos/report_cache.py", "tests/test_report_cache.py"])
        self.assertEqual(modules.document_path, "agentos/architecture_modules.json")
        self.assertTrue(modules.regeneration_instruction.startswith(
            "regenerate: python3 -m agentos.architecture_contract --write-module-map,"))
        self.assertEqual(select(["agentos/runner/"], ["agentos/runner/new_host.py"]), (modules,))
        self.assertEqual(select([], ["tests/test_x.py", "tools/x.py", "docs/x.md", "agentos/x.json"]), ())

    def test_unrelated_paths_and_other_generated_contracts_are_not_connected(self):
        self.assertEqual(test_impact_mod.generated_document_dependencies([
            "agentos/rule_registry_extra.py", "agentos/spec_gate.py", "docs/RULES.md", "docs/MCP.md",
            "agentos/mcp_extra.py", "agentos/architecture_modules.json",
            "agentos/invariants_extra.py", "docs/INVARIANTS.md", "docs/FEATURES.md",
            "agentos/policy.py", "tests/test_rule_registry.py"]), ())
        self.assertEqual(test_impact_mod.generated_document_dependencies([]), ())


class ChangedSymbolTestImpactTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Impact Test")
        self.git("config", "user.email", "impact@example.invalid")

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo, check=True, capture_output=True,
            text=True,
        ).stdout.strip()

    def write(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def fixture(self, *, include_manifest=True):
        self.write("tools/test_gate.py", "# stub gate script for test_impact fixtures\n")
        if include_manifest:
            self.write("tests/gate_manifest.json", json.dumps({
                "canonical_lanes": [
                    ["test_workflow_reducer", "test_service_loop",
                     "test_unrelated"],
                ],
                "hermetic_modules": ["test_service_loop", "test_workflow_reducer"],
            }))
        self.write("agentos/service.py", """
class MissionService:
    def start(self):
        return self._admission_blocker()

    def _admission_blocker(self):
        return None

    def _admission_assessment(self):
        return None
""")
        self.write("tests/test_workflow_reducer.py", """
from unittest import mock

def test_start(service):
    with mock.patch.object(service, "_admission_blocker"):
        service.start()
""")
        self.write("tests/test_service_loop.py", """
def test_start(service):
    service._admission_blocker()
    service._admission_assessment()
""")
        self.write("tests/test_unrelated.py", """
\"\"\"_admission_blocker is historical prose, not a direct reference.\"\"\"
# _admission_blocker is historical prose, not a direct reference.
def test_other():
    assert True
""")
        self.write("tests/test_unregistered.py", """
def test_old_seam(service):
    service._admission_blocker()
""")
        return self.commit("base")

    def plan(self, base, head, commands=(), **kwargs):
        manifest = generate_manifest(self.repo, base, head)
        return plan_test_impact(
            self.repo, base, head, manifest.entries, commands, **kwargs)

    def replace_start_target(self):
        path = self.repo / "agentos/service.py"
        path.write_text(path.read_text().replace(
            "return self._admission_blocker()",
            "return self._admission_assessment()",
        ))
        return self.commit("replace call target")

    def test_host_speed_budgets_stay_out_of_contained_verification(self):
        # The check cell's shared CPUs ran test_history_scale 16x slower than
        # a Mac and failed two Builds it was added to (2026-10-30); the deploy
        # gate's known hosts carry it.
        manifest = json.loads((Path(__file__).resolve().parents[1]
                               / "tests" / "gate_manifest.json").read_text())
        self.assertNotIn("test_history_scale", manifest["hermetic_modules"])

    def test_python_change_adds_the_structure_ratchet_gate_beyond_the_cap(self):
        # Trial 2026-09-14 (PR #960): the lane verified only the two modules
        # the spec named and let a stale drift pin through. Repository-wide
        # gates now ride along with every code change, outside the cap.
        base = self.fixture()
        self.write("tests/test_structure_ratchet_lane.py", "def test_ratchet():\n    assert True\n")
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [["test_workflow_reducer", "test_service_loop",
                                 "test_unrelated", "test_structure_ratchet_lane"]],
            "hermetic_modules": ["test_service_loop", "test_workflow_reducer",
                                 "test_structure_ratchet_lane"],
        }))
        base = self.commit("register the ratchet lane")
        head = self.replace_start_target()

        plan = self.plan(base, head, max_added_modules=1)

        modules = [item.module for item in plan.additions]
        self.assertIn("test_structure_ratchet_lane", modules)
        ratchet = next(item for item in plan.additions if item.module == "test_structure_ratchet_lane")
        self.assertEqual(ratchet.reasons, ("repository_gate:structure_ratchet",))
        # The cap still applies to symbol-selected modules only.
        self.assertEqual(len([m for m in modules if m != "test_structure_ratchet_lane"]), 1)
        self.assertEqual(
            [entry.module for entry in plan.deferred_modules
             if entry.reason == test_impact_mod.DEFERRED_OVER_CAP],
            ["test_workflow_reducer"])

    def test_registrar_change_adds_the_prompt_registry_pin_gate(self):
        base = self.fixture()
        self.write("tests/test_prompt_registry.py", "def test_pin():\n    assert True\n")
        self.write("agentos/prompts.py", "TEMPLATE = 'one'\n")
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [["test_workflow_reducer", "test_service_loop",
                                 "test_unrelated", "test_prompt_registry"]],
            "hermetic_modules": ["test_service_loop", "test_workflow_reducer",
                                 "test_prompt_registry"],
        }))
        base = self.commit("register the pin lane")
        marker = verification_preflight.PROMPT_REGISTRAR_MARKER
        self.write("agentos/prompts.py", f"TEMPLATE = {marker}'p', 2, 'two')\n")
        head = self.commit("bump a template")

        plan = self.plan(base, head)

        pin = next(item for item in plan.additions if item.module == "test_prompt_registry")
        self.assertEqual(pin.reasons, ("agentos/prompts.py:repository_gate:prompt_registry_pin",))
        gates = test_impact_mod.repository_gates(
            self.repo, ["agentos/prompts.py"], generate_manifest(self.repo, base, head).entries)
        self.assertEqual(set(gates), {"test_prompt_registry"})

    def test_imported_prompt_constant_selects_and_runs_stale_pin(self):
        for transitive in (False, True):
            with self.subTest(transitive=transitive):
                self.write("tools/test_gate.py", "# disposable gate\n")
                self.write("tests/gate_manifest.json", json.dumps({
                    "canonical_lanes": [["test_prompt_registry"]],
                    "hermetic_modules": ["test_prompt_registry"],
                }))
                self.write("agentos/__init__.py", "")
                self.write("tests/__init__.py", "")
                self.write("agentos/constants.py", "TEXT = 'one'\n")
                self.write("agentos/unrelated.py", "VALUE = 'one'\n")
                self.write("agentos/helpers.py", "from .constants import TEXT\n")
                self.write("agentos/prompts.py",
                           f"from .{'helpers' if transitive else 'constants'} import TEXT\n"
                           "from hashlib import sha256\n"
                           "def register_prompt(name, version, text):\n"
                           "    return sha256(text.encode()).hexdigest()\n"
                           "TEMPLATE = register_prompt('p', 1, TEXT)\n")
                self.write("tests/test_prompt_registry.py",
                           "import unittest\nfrom agentos.prompts import TEMPLATE\n"
                           "class PinTest(unittest.TestCase):\n"
                           "    def test_digest(self):\n"
                           f"        self.assertEqual(TEMPLATE, {hashlib.sha256(b'one').hexdigest()!r})\n")
                base = self.commit("prompt dependency fixture")
                command = ["python3", "-B", "-m", "unittest", "tests.test_prompt_registry"]
                baseline = subprocess.run(command, cwd=self.repo, capture_output=True, text=True)
                self.assertEqual(baseline.returncode, 0, baseline.stderr)
                self.write("agentos/unrelated.py", "VALUE = 'two'\n")
                head = self.commit("unrelated module edit")
                self.assertEqual(self.plan(base, head).selected, ())
                base = head
                self.write("agentos/constants.py", "TEXT = 'two'\n")
                head = self.commit("unbumped imported prompt text")
                plan = self.plan(base, head, max_added_modules=0)
                self.assertEqual(plan.changed_symbols, ())
                self.assertEqual([item.module for item in plan.additions], ["test_prompt_registry"])
                stale = subprocess.run(plan.additions[0].command, cwd=self.repo,
                                       capture_output=True, text=True)
                self.assertEqual(stale.returncode, 1, stale.stderr)
                self.assertIn("AssertionError", stale.stderr)

    def test_removed_private_call_target_adds_every_registered_direct_reference(self):
        base = self.fixture()
        head = self.replace_start_target()

        plan = self.plan(base, head)

        self.assertEqual(
            [item.module for item in plan.additions],
            ["test_service_loop", "test_workflow_reducer"],
        )
        self.assertIn("_admission_blocker", plan.changed_symbols)
        self.assertEqual(
            plan.commands[-1],
            ("python3", "-B", "-m", "unittest", "tests.test_workflow_reducer"),
        )
        self.assertEqual(plan.to_event()["deferred_to_deploy_gate"], [])

    def test_dotted_path_string_literal_only_reference_selects_and_adds_module(self):
        base = self.fixture()
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [
                ["test_workflow_reducer", "test_service_loop", "test_unrelated",
                 "test_dotted_patch_target"],
            ],
            "hermetic_modules": [
                "test_service_loop", "test_workflow_reducer",
                "test_dotted_patch_target",
            ],
        }))
        self.write("tests/test_dotted_patch_target.py", """
from unittest import mock

def test_patches_via_dotted_string(service):
    with mock.patch("agentos.service.MissionService._admission_blocker"):
        service.start()
""")
        base = self.commit("register dotted-string-only module")
        head = self.replace_start_target()

        plan = self.plan(base, head)

        by_module = {item.module: item for item in plan.selected}
        self.assertIn("test_dotted_patch_target", by_module)
        self.assertIn("_admission_blocker",
                      by_module["test_dotted_patch_target"].symbols)
        self.assertIn(
            "test_dotted_patch_target",
            [item.module for item in plan.additions],
        )

    def test_authored_module_is_reported_as_covered_and_not_repeated(self):
        base = self.fixture()
        head = self.replace_start_target()

        plan = self.plan(
            base, head,
            (("python3", "-B", "-m", "unittest", "tests.test_service_loop"),),
        )

        self.assertEqual([item.module for item in plan.covered],
                         ["test_service_loop"])
        self.assertEqual([item.module for item in plan.additions],
                         ["test_workflow_reducer"])

    def test_non_test_command_that_mentions_module_does_not_claim_coverage(self):
        base = self.fixture()
        head = self.replace_start_target()

        plan = self.plan(
            base, head,
            (("/usr/bin/grep", "-q", "python3", "tests/test_service_loop.py"),),
        )

        self.assertEqual([item.module for item in plan.covered], [])
        self.assertEqual(
            [item.module for item in plan.additions],
            ["test_service_loop", "test_workflow_reducer"],
        )

    def test_changed_test_and_changed_shared_helper_have_different_consumers(self):
        self.fixture()
        helper = "class Helper:\n    value = 1\n\nclass LocalTest:\n    value = 1\n"
        self.write("tests/test_fixture.py", helper)
        self.write("tests/test_workflow_reducer.py", "from tests.test_fixture import Helper\n")
        base = self.commit("shared helper")
        self.write("tests/test_fixture.py", helper.replace("class LocalTest:\n    value = 1", "class LocalTest:\n    value = 2"))
        head = self.commit("edit only independent test")
        self.assertNotIn("test_workflow_reducer", [item.module for item in self.plan(base, head).selected])
        self.write("tests/test_fixture.py", helper.replace("class Helper:\n    value = 1", "class Helper:\n    value = 2"))
        head = self.commit("change shared helper")
        self.assertIn("test_workflow_reducer", [item.module for item in self.plan(base, head).selected])

    def test_shared_helper_dependencies_retain_consumers(self):
        self.fixture()
        self.write("tests/test_workflow_reducer.py", "from tests.test_fixture import Helper\n")
        for source in (
            "LIMIT=1\ndef Helper(): return LIMIT\n",
            "def _value(): return 1\ndef Helper(): return _value()\n",
            "class Base:\n    value=1\nclass Helper(Base): pass\n",
            "DEFAULT=1\ndef Helper(value=DEFAULT): return value\n",
            "LIMIT=1\ndef Helper(): return globals()['LIMIT']\n",
        ):
            with self.subTest(source=source):
                self.write("tests/test_fixture.py", source)
                base = self.commit("shared fixture dependency")
                self.write("tests/test_fixture.py", source.replace("1", "2"))
                head = self.commit("change dependency without editing helper")
                self.assertIn("test_workflow_reducer", [item.module for item in self.plan(base, head).selected])

    def test_callable_body_change_selects_direct_test(self):
        base = self.fixture()
        path = self.repo / "agentos/service.py"
        path.write_text(path.read_text().replace("return None", "return False", 1))
        head = self.commit("change callable")

        plan = self.plan(base, head)

        by_module = {item.module: item for item in plan.selected}
        self.assertIn("_admission_blocker", by_module["test_service_loop"].symbols)
        self.assertIn("_admission_blocker",
                      by_module["test_workflow_reducer"].symbols)

    def test_call_target_moved_to_another_method_is_still_removed_from_scope(self):
        base = self.fixture()
        path = self.repo / "agentos/service.py"
        text = path.read_text().replace(
            "return self._admission_blocker()",
            "return self._admission_assessment()",
        ).replace(
            "def _admission_assessment(self):\n        return None",
            "def _admission_assessment(self):\n"
            "        return self._admission_blocker()",
        )
        path.write_text(text)
        head = self.commit("move call target")

        plan = self.plan(base, head)

        self.assertIn("_admission_blocker", plan.changed_symbols)
        reason = next(reason for item in plan.selected for reason in item.reasons
                      if "call_target_removed" in reason)
        self.assertIn("MissionService.start", reason)

    def test_uncovered_module_fanout_is_bounded_and_deferred_deterministically(self):
        self.fixture()
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [
                ["test_alpha", "test_beta", "test_service_loop",
                 "test_workflow_reducer"],
            ],
            "hermetic_modules": [
                "test_alpha", "test_beta", "test_service_loop",
                "test_workflow_reducer",
            ],
        }))
        self.write("tests/test_alpha.py", """
def test_start(service):
    service._admission_blocker()
""")
        self.write("tests/test_beta.py", """
def test_start(service):
    service._admission_blocker()
""")
        base = self.commit("fanout base")
        head = self.replace_start_target()

        first = self.plan(base, head, max_added_modules=2)
        second = self.plan(base, head, max_added_modules=2)

        self.assertEqual(
            [item.module for item in first.additions],
            ["test_alpha", "test_beta"],
        )
        self.assertEqual(
            [(entry.module, entry.reason) for entry in first.deferred_modules],
            [("test_service_loop", "over_cap"),
             ("test_workflow_reducer", "over_cap")],
        )
        self.assertEqual(
            first.to_event()["deferred_to_deploy_gate"],
            [{"module": "test_service_loop", "reason": "over_cap"},
             {"module": "test_workflow_reducer", "reason": "over_cap"}],
        )
        self.assertEqual(first.additions, second.additions)
        self.assertEqual(first.deferred_modules, second.deferred_modules)
        self.assertEqual(
            first.commands[-2:],
            tuple(item.command for item in first.additions),
        )

        runner = mock.Mock()
        runner.run.return_value.to_dict.return_value = {
            "exit_code": 0, "timed_out": False,
        }

        observations = run_verification_commands(
            runner, first.commands, cwd=self.repo,
            base_commit=base, head_commit=head, manifest_digest="digest",
            manifest={}, network=False,
        )
        self.assertEqual(len(observations), 2)
        self.assertEqual(
            [call.kwargs["argv"][-1] for call in runner.run.call_args_list],
            ["tests.test_alpha", "tests.test_beta"],
        )

    def test_git_inspection_failure_remains_fail_closed(self):
        base = self.fixture()

        with self.assertRaises(TestImpactError) as caught:
            plan_test_impact(
                self.repo, base, "missing-head", (), (),
            )

        self.assertEqual(caught.exception.code, "test_impact.inspection_failed")
        self.assertIn("changed-symbol test-impact closure failed:",
                      caught.exception.blocking_reason())
        self.assertIn(
            "repair the candidate or gate registry so the committed Python "
            "references can be inspected, then retry the pipeline",
            caught.exception.blocking_reason(),
        )

    def test_hazardous_module_is_excluded_and_deferred_non_hermetic(self):
        self.fixture()
        path = self.repo / "tests/test_workflow_reducer.py"
        path.write_text("import agentos.runner.process\n" + path.read_text())
        base = self.commit("hazardous registered test")
        head = self.replace_start_target()

        plan = self.plan(base, head)

        self.assertEqual(
            [item.module for item in plan.additions], ["test_service_loop"])
        self.assertEqual(
            [(entry.module, entry.reason) for entry in plan.deferred_modules],
            [("test_workflow_reducer", "non_hermetic")],
        )
        self.assertEqual(
            plan.commands[-1],
            ("python3", "-B", "-m", "unittest", "tests.test_service_loop"),
        )
        self.assertEqual(
            plan.to_event()["deferred_to_deploy_gate"],
            [{"module": "test_workflow_reducer", "reason": "non_hermetic"}],
        )

    def test_extending_shared_hazard_inventory_excludes_new_module_via_import(self):
        base = self.fixture()
        head = self.replace_start_target()
        real = test_impact_mod.verification_preflight.hazardous_test_modules

        def extended(repo_root):
            return real(repo_root) | {"test_service_loop"}

        with mock.patch.object(
            test_impact_mod.verification_preflight, "hazardous_test_modules",
            side_effect=extended,
        ):
            plan = self.plan(base, head)

        self.assertEqual(
            [item.module for item in plan.additions], ["test_workflow_reducer"])
        self.assertEqual(
            [(entry.module, entry.reason) for entry in plan.deferred_modules],
            [("test_service_loop", "non_hermetic")],
        )

    #: sentinel for "hermetic_modules key omitted entirely from the manifest".
    _MANIFEST_FIELD_ABSENT = object()

    #: (case name, hermetic_modules manifest value or _MANIFEST_FIELD_ABSENT,
    #: substring the cause-naming ValueError detail must contain). Covers
    #: absence, null, non-list, and -- the RESPIN CATCH -- a non-string
    #: member, which must raise this same cause-naming ValueError rather
    #: than an opaque TypeError from a premature len(set(modules)).
    GATE_MANIFEST_HERMETIC_MALFORMATION_CASES = (
        ("missing_field", _MANIFEST_FIELD_ABSENT,
         "hermetic_modules must be a list of non-empty strings"),
        ("null_value", None,
         "hermetic_modules must be a list of non-empty strings"),
        ("non_list", 7,
         "hermetic_modules must be a list of non-empty strings"),
        ("non_string_member",
         [["test_service_loop"], "test_workflow_reducer"],
         "hermetic_modules must be a list of non-empty strings"),
        ("missing_test_prefix",
         ["service_loop", "test_workflow_reducer"],
         "does not start with 'test_'"),
        ("duplicate_member",
         ["test_service_loop", "test_service_loop"],
         "duplicate member"),
    )

    def test_hermetic_modules_malformation_fails_inspection_naming_cause(self):
        for name, hermetic_value, expected in (
                self.GATE_MANIFEST_HERMETIC_MALFORMATION_CASES):
            with self.subTest(name):
                self.fixture()
                manifest = {
                    "canonical_lanes": [
                        ["test_workflow_reducer", "test_service_loop",
                         "test_unrelated"],
                    ],
                }
                if hermetic_value is not self._MANIFEST_FIELD_ABSENT:
                    manifest["hermetic_modules"] = hermetic_value
                self.write("tests/gate_manifest.json", json.dumps(manifest))
                base = self.commit(f"HERMETIC_MODULES {name}")
                head = self.replace_start_target()

                with self.assertRaises(TestImpactError) as caught:
                    self.plan(base, head)

                self.assertEqual(
                    caught.exception.code, "test_impact.inspection_failed")
                self.assertIn(expected, caught.exception.detail)

    def test_empty_hermetic_modules_is_legal_and_defers_every_uncovered_module(self):
        self.fixture()
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [
                ["test_workflow_reducer", "test_service_loop", "test_unrelated"],
            ],
            "hermetic_modules": [],
        }))
        base = self.commit("hermetic_modules is empty")
        head = self.replace_start_target()

        plan = self.plan(base, head)

        self.assertEqual(plan.additions, ())
        self.assertEqual(
            [(entry.module, entry.reason) for entry in plan.deferred_modules],
            [("test_service_loop", "non_hermetic"),
             ("test_workflow_reducer", "non_hermetic")],
        )

    def test_listed_module_that_gains_a_marker_is_deferred_not_failed(self):
        """A hermetic_modules member whose source now names a host path, the
        network or a child process is deferred at selection. Until 2026-11-11 a
        pinned test failed the merge gate for it (22 red gates in five days)."""
        for marker in ('LOG = "/tmp/reducer.log"\n', "import subprocess\n", "import socket\n"):
            with self.subTest(marker=marker):
                self.fixture()
                path = self.repo / "tests/test_workflow_reducer.py"
                path.write_text(marker + path.read_text())
                base = self.commit("listed test gains a marker")
                head = self.replace_start_target()

                plan = self.plan(base, head)

                self.assertEqual(
                    [item.module for item in plan.additions], ["test_service_loop"])
                self.assertEqual(
                    [(entry.module, entry.reason) for entry in plan.deferred_modules],
                    [("test_workflow_reducer", "non_hermetic")])
                self.git("checkout", "-q", "--orphan", f"next-{abs(hash(marker))}")
                self.git("rm", "-rqf", ".")

    def test_marker_scan_reads_the_candidate_not_the_working_tree(self):
        base = self.fixture()
        head = self.replace_start_target()
        # A dirty working tree must not change what the candidate selects.
        path = self.repo / "tests/test_workflow_reducer.py"
        path.write_text("import subprocess\n" + path.read_text())
        plan = self.plan(base, head)
        self.assertEqual(sorted(item.module for item in plan.additions),
                         ["test_service_loop", "test_workflow_reducer"])

    def test_unlisted_clean_module_defers_non_hermetic(self):
        self.fixture()
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [
                ["test_workflow_reducer", "test_service_loop", "test_unrelated"],
            ],
            "hermetic_modules": ["test_service_loop"],
        }))
        base = self.commit("test_workflow_reducer not allowlisted")
        head = self.replace_start_target()

        plan = self.plan(base, head)

        self.assertEqual(
            [item.module for item in plan.additions], ["test_service_loop"])
        self.assertEqual(
            [(entry.module, entry.reason) for entry in plan.deferred_modules],
            [("test_workflow_reducer", "non_hermetic")],
        )

    def test_stale_out_of_scope_fixture_names_spec_amendment(self):
        base = self.fixture()
        head = self.replace_start_target()
        plan = self.plan(base, head)
        observations = [
            {"exit_code": 1, "timed_out": False, "stdout_tail": "",
             "stderr_tail": '  File "/repo/tests/test_service_loop.py", line 1, in test_start\n'
                            '  File "/lib/unittest/mock.py", line 1, in get_original\n'
                            "AttributeError: MissionService does not have the "
                            "attribute '_admission_blocker'"},
            {"exit_code": 0, "timed_out": False, "stdout_tail": "",
             "stderr_tail": ""},
        ]

        remedy = stale_unwritable_test_remedy(
            plan, observations, ["agentos/service.py"],
        )

        self.assertIn("tests/test_service_loop.py", remedy)
        self.assertIn("amend the mission spec", remedy)

    def test_stale_remedy_requires_the_failed_fixture_reference(self):
        item = test_impact_mod.ImpactedTest(
            "test_brain_zero_touch_report", "tests/test_brain_zero_touch_report.py",
            ("call",), (),
        )
        # A plan double without gate_fallback, as plans predating the fallback were.
        plan = SimpleNamespace(additions=(item,), declared_commands=(),
                               commands=(item.command,),
                               commands_on=lambda host: (item.command,),
                               to_event=lambda: {})
        fixture_frame = f'  File "/repo/{item.path}", line 12, in test_report\n'
        production_frame = '  File "/repo/agentos/graph.py", line 42, in query\n'
        graph_error = "AttributeError: 'Graph' object has no attribute '_readonly_node_cache_limit'"
        cases = (
            ("Traceback (most recent call last):\n" + fixture_frame
             + '  File "/lib/unittest/mock.py", line 1, in __call__\n'
             + "    return self._mock_call(*args, **kwargs)\n"
             + production_frame + graph_error, False),
            (production_frame + "AttributeError: 'Graph' object has no attribute 'call'", False),
            (fixture_frame + "AttributeError: 'Graph' object has no attribute 'call'", True),
            (fixture_frame + "AttributeError: 'Graph' object has no attribute 'callback'", False),
            ("AttributeError: 'Graph' object has no attribute 'call'", False),
            ("AttributeError: Graph does not have the attribute 'call'", False),
            (fixture_frame + "ImportError: cannot import name 'call' from 'agentos.graph'", True),
            (fixture_frame + '  File "/lib/unittest/mock.py", line 1, in get_original\n'
             + "AttributeError: Graph does not have the attribute 'call'", True),
            ('  File "/lib/unittest/mock.py", line 1, in get_original\n'
             + "AttributeError: Graph does not have the attribute 'call'", False),
        )
        manifest = SimpleNamespace(base_commit="base", head_commit="head",
                                   digest="digest", entries=())
        for failure, stale in cases:
            with self.subTest(failure=failure):
                observation = dict(argv=list(item.command), exit_code=1, timed_out=False,
                                   stdout_tail="", stderr_tail=failure)
                with mock.patch.object(test_impact_mod, "plan_test_impact", return_value=plan), \
                     mock.patch.object(test_impact_mod, "run_verification_commands",
                                       return_value=[observation]):
                    result = test_impact_mod.execute_impacted_verification(
                        mock.Mock(), repository=self.repo, changed_manifest=manifest,
                        manifest_payload={}, payload={"writable_paths": ["agentos/service.py"]},
                    )
                self.assertFalse(result.ok)
                self.assertNotIn("gate_fallback", result.event)
                self.assertIn(failure, result.failure_evidence)
                if stale:
                    self.assertIn("amend the mission spec", result.blocked)
                else:
                    self.assertEqual(result.blocked, "verification failed")

    def test_repository_without_canonical_gate_registry_is_not_applicable(self):
        self.write("source.py", "def changed():\n    return 1\n")
        base = self.commit("base")
        self.write("source.py", "def changed():\n    return 2\n")
        head = self.commit("head")

        plan = self.plan(base, head)

        self.assertEqual(plan.to_event()["added_modules"], [])
        self.assertEqual(plan.to_event()["deferred_to_deploy_gate"], [])
        self.assertEqual(plan.changed_symbols, ())

    def test_gate_manifest_content_drives_selection(self):
        self.fixture()
        # canonical_lanes/hermetic_modules here deliberately DIFFER from
        # fixture()'s own manifest: test_workflow_reducer is allowlisted and
        # registered there but excluded from both here. Selection must
        # follow this overwritten manifest, not the one committed by
        # fixture().
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [["test_service_loop", "test_unrelated"]],
            "hermetic_modules": ["test_service_loop"],
        }))
        base = self.commit("add gate manifest excluding test_workflow_reducer")
        head = self.replace_start_target()

        plan = self.plan(base, head)

        self.assertEqual(
            [item.module for item in plan.additions], ["test_service_loop"])
        self.assertEqual(plan.to_event()["deferred_to_deploy_gate"], [])

    def test_gate_manifest_absent_fails_closed_with_clear_error(self):
        base = self.fixture(include_manifest=False)
        head = self.replace_start_target()

        with self.assertRaises(TestImpactError) as caught:
            self.plan(base, head)

        self.assertEqual(caught.exception.code, "test_impact.inspection_failed")
        self.assertIn("no gate manifest", caught.exception.detail)
        self.assertIn("tests/gate_manifest.json", caught.exception.detail)

    def test_malformed_gate_manifest_at_head_fails_closed(self):
        self.fixture()
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": "nope",
            "hermetic_modules": ["test_service_loop"],
        }))
        base = self.commit("add malformed gate manifest")
        head = self.replace_start_target()

        with self.assertRaises(TestImpactError) as caught:
            self.plan(base, head)

        self.assertEqual(caught.exception.code, "test_impact.inspection_failed")
        self.assertIn("malformed gate manifest", caught.exception.detail)
        self.assertIn("canonical_lanes", caught.exception.detail)

    def test_destination_policy_shape_stays_exact_at_verification(self):
        calls = []

        class Observation:
            @staticmethod
            def to_dict():
                return {"exit_code": 0, "timed_out": False}

        class Runner:
            def run(self, **kwargs):
                calls.append(kwargs)
                return Observation()

        run_verification_commands(
            Runner(), (("/usr/bin/true",),), cwd=self.repo,
            base_commit="base", head_commit="head", manifest_digest="digest",
            manifest={}, network=False, destinations=None,
        )
        run_verification_commands(
            Runner(), (("/usr/bin/true",),), cwd=self.repo,
            base_commit="base", head_commit="head", manifest_digest="digest",
            manifest={}, network=True,
            destinations=("198.51.100.7:443",),
        )

        self.assertIsNone(calls[0]["destinations"])
        self.assertEqual(["198.51.100.7:443"], calls[1]["destinations"])

    def alias_reference_fixture(self):
        """PR #664 incident shape: module B owns the symbol, module A
        imports B under an alias and never names the bare symbol itself,
        and the only test reference is a string literal spelling A's
        alias path to the symbol (mirroring
        mock.patch("agentos.service.overseer_mod.shadow_candidate", ...)
        where shadow_candidate actually lives in agentos.overseer)."""
        self.write("tools/test_gate.py", "# stub gate script for test_impact fixtures\n")
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [["test_shadow_alias"]],
            "hermetic_modules": ["test_shadow_alias"],
        }))
        self.write("agentos/overseer.py", """
def shadow_candidate():
    return "candidate"


def publish():
    return "published"
""")
        self.write("agentos/shadow_host.py", """
from agentos import overseer as overseer_mod


class ShadowHost:
    def announce(self):
        return overseer_mod.publish()
""")
        self.write("tests/test_shadow_alias.py", """
from unittest import mock


def test_notifies_shadow_candidate():
    with mock.patch("agentos.shadow_host.overseer_mod.shadow_candidate"):
        pass
""")
        return self.commit("alias reference base")

    def remove_shadow_candidate(self):
        path = self.repo / "agentos/overseer.py"
        path.write_text(path.read_text().replace(
            'def shadow_candidate():\n    return "candidate"\n\n\n', "",
        ))
        return self.commit("remove shadow_candidate from home module")

    def test_alias_path_string_literal_only_reference_selects_and_adds_module(self):
        base = self.alias_reference_fixture()
        head = self.remove_shadow_candidate()

        plan = self.plan(base, head)

        self.assertIn("shadow_candidate", plan.changed_symbols)
        by_module = {item.module: item for item in plan.selected}
        self.assertIn("test_shadow_alias", by_module)
        self.assertIn("shadow_candidate", by_module["test_shadow_alias"].symbols)
        self.assertEqual(
            [item.module for item in plan.additions], ["test_shadow_alias"])


class RetryPipelineRecomputationTest(NativeGraphCase):
    """Every guarded verification attempt recomputes impacted additions
    under the CURRENT selector -- retry_pipeline never replays a prior
    attempt's selection. Uses the documented lightweight-double pattern:
    MissionService._verify_and_review_inner called unbound on a
    SimpleNamespace pipeline double, against a real git repository so
    plan_test_impact does real inspection. Each attempt drives its own
    Mission on the disposable PostgreSQL project."""

    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Retry Recompute Test")
        self.git("config", "user.email", "retry@example.invalid")

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo, check=True, capture_output=True,
            text=True,
        ).stdout.strip()

    def write(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def fixture(self):
        self.write("tools/test_gate.py", "# stub gate script for test_impact fixtures\n")
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [["test_service_loop", "test_workflow_reducer"]],
            "hermetic_modules": ["test_service_loop", "test_workflow_reducer"],
        }))
        self.write("candidate/target.py", """
class Target:
    def start(self):
        return self._admission_blocker()

    def _admission_blocker(self):
        return None

    def _admission_assessment(self):
        return None
""")
        self.write("tests/test_service_loop.py", """
def test_start(service):
    service._admission_blocker()
""")
        self.write("tests/test_workflow_reducer.py", """
def test_start(service):
    service._admission_blocker()
""")
        return self.commit("base")

    def replace_call_target(self):
        path = self.repo / "candidate/target.py"
        path.write_text(path.read_text().replace(
            "return self._admission_blocker()",
            "return self._admission_assessment()",
        ))
        return self.commit("replace call target")

    def run_attempt(self, base, head, hazardous, verify_trigger):
        """Drive one _verify_and_review_inner attempt and return the
        executed command argvs plus the emitted selection event detail."""
        graph = self.graph
        mission = self.mission(
            f"recompute-{verify_trigger}-{len(hazardous)}", goal="recompute retry",
            payload={"engine": "codex", "verification_commands": [["true"]]})
        run = graph.put_node(
            "Run", {"engine": "codex", "run_dir": str(self.repo / "run")},
            {"creator": "test"})
        graph.put_edge(mission.id, run.id, "executed_as")
        events = []
        service = SimpleNamespace(
            graph=graph, _observe=mock.Mock(), _command=mock.Mock(),
            _event=mock.Mock(side_effect=lambda run_id, kind, detail:
                              events.append((kind, detail))),
            _review_transports=mock.Mock(return_value=[]),
            _deliver=mock.Mock(), _fail_or_fix=mock.Mock(),
            _record_inspection_failure=mock.Mock(),
            _shadow_review=mock.Mock(),
        )
        manager = mock.Mock()
        manager.observe_head.return_value = head
        manager.is_dirty.return_value = False
        manager.observe_diff_stats.return_value = {}
        manager.observe_candidate_stats.return_value = {}
        allocation = SimpleNamespace(
            worktree_path=str(self.repo), base_commit=base)
        runner = mock.Mock()

        def observe(*, argv, **_kwargs):
            return SimpleNamespace(to_dict=lambda: {
                "argv": list(argv), "exit_code": 1, "timed_out": False,
                "stdout_tail": "", "stderr_tail": "",
            })
        runner.run.side_effect = observe
        guarded = {"workflow_mode": "guarded",
                   "provenance": {"source": "test"}}
        with mock.patch("agentos.runner.verify.VerificationRunner",
                         return_value=runner), \
                mock.patch.object(MissionService, "_recorded_lane",
                                  return_value=guarded), \
                mock.patch.object(
                    test_impact_mod.verification_preflight,
                    "hazardous_test_modules",
                    return_value=set(hazardous)):
            MissionService._verify_and_review_inner(
                service, mission.id, run, allocation, manager,
                verify_trigger=verify_trigger)
        executed = [list(call.kwargs["argv"])
                    for call in runner.run.call_args_list]
        kind, detail = next(
            (kind, detail) for kind, detail in events
            if kind in ("verification.test_impact_selected",
                        "verification.test_impact_blocked"))
        service._fail_or_fix.assert_called_once()
        return executed, kind, detail

    def test_selector_change_between_attempts_changes_additions_not_declared_prefix(self):
        base = self.fixture()
        head = self.replace_call_target()

        # S1: the shared hazard inventory still marks test_workflow_reducer
        # non-hermetic -- only test_service_loop is added.
        first_executed, first_kind, first_event = self.run_attempt(
            base, head, hazardous={"test_workflow_reducer"},
            verify_trigger="verify_begin")

        # S2: a selector machinery fix deploys while the mission was parked
        # -- test_workflow_reducer is no longer excluded.
        second_executed, second_kind, second_event = self.run_attempt(
            base, head, hazardous=set(), verify_trigger="retry_pipeline")

        self.assertEqual(first_kind, "verification.test_impact_selected")
        self.assertEqual(second_kind, "verification.test_impact_selected")

        self.assertEqual(first_event["added_modules"], ["test_service_loop"])
        self.assertEqual(
            second_event["added_modules"],
            ["test_service_loop", "test_workflow_reducer"],
        )
        self.assertNotEqual(first_event["added_modules"],
                            second_event["added_modules"])

        # The declared, digest-bound command stays a byte-identical prefix
        # on both attempts, in payload order.
        self.assertEqual(first_executed[0], ["true"])
        self.assertEqual(second_executed[0], ["true"])
        self.assertEqual(first_executed[0], second_executed[0])

        # Recomputation only ever changes the appended additions.
        self.assertEqual(len(first_executed), 2)
        self.assertEqual(len(second_executed), 3)

        # Every emitted selection event records the recomputation fact and
        # the triggering attempt's verify_trigger.
        self.assertTrue(first_event["recomputed"])
        self.assertEqual(first_event["verify_trigger"], "verify_begin")
        self.assertTrue(second_event["recomputed"])
        self.assertEqual(second_event["verify_trigger"], "retry_pipeline")


#: [F] fixtures: (case name, source, expected hit). Every RESPIN CATCH
#: assignment context (subscript store, AnnAssign/AugAssign target, del,
#: tuple/list destructuring, chained assignment) and every NEW RECORDED
#: CATCH patch.dict argument-passing form (positional, values=, **kwargs,
#: direct keyword) gets both a positive and a negative case.
FAMILY_F_CASES = (
    ("plain_subscript_store", 'os.environ["AGENTOS_X"] = "1"\n', True),
    ("plain_subscript_store_negative", 'os.environ["OTHER_KEY"] = "1"\n', False),
    ("annassign_target", 'os.environ["AGENTOS_X"]: str = "1"\n', True),
    ("augassign_target", 'os.environ["AGENTOS_X"] += "1"\n', True),
    ("delete_target", 'del os.environ["AGENTOS_X"]\n', True),
    ("tuple_destructuring_store",
     'os.environ["AGENTOS_X"], other = "1", 2\n', True),
    ("list_destructuring_store", '[os.environ["AGENTOS_X"]] = ["1"]\n', True),
    ("chained_assignment_store", 'x = os.environ["AGENTOS_X"] = "1"\n', True),
    ("setdefault_agentos_key",
     'os.environ.setdefault("AGENTOS_X", "1")\n', True),
    ("setdefault_other_key_negative",
     'os.environ.setdefault("OTHER_KEY", "1")\n', False),
    ("pop_agentos_key", 'os.environ.pop("AGENTOS_X")\n', True),
    ("pop_other_key_negative", 'os.environ.pop("OTHER_KEY")\n', False),
    ("update_dict_literal", 'os.environ.update({"AGENTOS_X": "1"})\n', True),
    ("update_dict_literal_negative",
     'os.environ.update({"OTHER_KEY": "1"})\n', False),
    ("update_kwarg", 'os.environ.update(AGENTOS_X="1")\n', True),
    ("update_kwarg_negative", 'os.environ.update(OTHER_KEY="1")\n', False),
    ("os_putenv", 'os.putenv("AGENTOS_X", "1")\n', True),
    ("os_putenv_negative", 'os.putenv("OTHER_KEY", "1")\n', False),
    ("bare_imported_putenv",
     'from os import putenv\nputenv("AGENTOS_X", "1")\n', True),
    ("bare_imported_putenv_negative",
     'from os import putenv\nputenv("OTHER_KEY", "1")\n', False),
    ("os_unsetenv", 'os.unsetenv("AGENTOS_X")\n', True),
    ("os_delenv", 'monkeypatch.delenv("AGENTOS_X")\n', True),
    ("patch_dict_positional",
     'mock.patch.dict("os.environ", {"AGENTOS_X": "1"})\n', True),
    ("patch_dict_positional_negative",
     'mock.patch.dict("os.environ", {"OTHER_KEY": "1"})\n', False),
    ("patch_dict_values_keyword",
     'mock.patch.dict("os.environ", values={"AGENTOS_X": "1"})\n', True),
    ("patch_dict_values_keyword_negative",
     'mock.patch.dict("os.environ", values={"OTHER_KEY": "1"})\n', False),
    ("patch_dict_kwargs_expansion",
     'mock.patch.dict("os.environ", **{"AGENTOS_X": "1"})\n', True),
    ("patch_dict_kwargs_expansion_negative",
     'mock.patch.dict("os.environ", **{"OTHER_KEY": "1"})\n', False),
    ("patch_dict_direct_keyword",
     'patch.dict(os.environ, AGENTOS_X="1")\n', True),
    ("patch_dict_direct_keyword_negative",
     'patch.dict(os.environ, OTHER_KEY="1")\n', False),
    ("patch_dict_unrelated_target_negative",
     'mock.patch.dict("some.other.mapping", {"AGENTOS_X": "1"})\n', False),
)

#: [E] fixtures: (case name, source, expected hit). Covers every banned
#: dotted path, the urllib.parse/http/http.cookies exemptions, and a plain
#: benign from-import negative (the import family must not flag a
#: from-import that never spawns or reaches a banned module).
FAMILY_E_CASES = (
    ("import_requests", "import requests\n", True),
    ("import_ssl", "import ssl\n", True),
    ("import_pty", "import pty\n", True),
    ("import_socketserver", "import socketserver\n", True),
    ("import_websockets", "import websockets\n", True),
    ("bare_urllib_import", "import urllib\n", True),
    ("bare_urllib_from_import", "from urllib import request\n", True),
    ("urllib_parse_member_is_exempt", "from urllib import parse\n", False),
    ("urllib_parse_is_exempt", "from urllib.parse import urlencode\n", False),
    ("http_is_exempt", "import http\n", False),
    ("http_cookies_is_exempt", "from http import cookies\n", False),
    ("plain_unrelated_from_import_negative", "from os import path\n", False),
    ("relative_import_negative", "from . import helpers\n", False),
)


class MarkerScanFamilyScannerTest(unittest.TestCase):
    """Positive and negative fixtures for the [E]/[F] AST-based marker-scan
    families, per the RESPIN CATCH (family F must catch every AGENTOS_-keyed
    os.environ assignment context, not only Assign.targets[0]) and the NEW
    RECORDED CATCH (destructuring/nested/chained stores; a negative fixture
    for every patch.dict argument-passing form with a positive)."""

    def test_family_f_cases(self):
        for name, source, expected in FAMILY_F_CASES:
            with self.subTest(name):
                self.assertEqual(
                    _family_f_hit(ast.parse(source)), expected, source)

    def test_family_e_cases(self):
        for name, source, expected in FAMILY_E_CASES:
            with self.subTest(name):
                self.assertEqual(
                    _family_e_hit(ast.parse(source)), expected, source)


class MarkerScanCodeOnlySubstringFamiliesTest(unittest.TestCase):
    """Families [A]-[D] match code only: a comment or docstring mention is
    not a hit, while real imports, calls and code string literals are."""

    def test_docstring_and_comment_mentions_score_zero(self):
        source = (
            '"""A socket-free git runner."""\n'
            "\n"
            "\n"
            "def run():\n"
            '    """Never opens a socket."""\n'
            "    return 1  # no socket here\n"
        )
        self.assertEqual(_scan_forbidden_markers("fixture_module", source), 0)

    def test_class_docstring_mention_scores_zero(self):
        source = (
            "class Runner:\n"
            '    """Runs without subprocess or /tmp."""\n'
        )
        self.assertEqual(_scan_forbidden_markers("fixture_module", source), 0)

    def test_real_socket_use_is_a_family_c_hit(self):
        cases = (
            ("import_socket", "import socket\n"),
            ("create_connection",
             'conn = socket.create_connection(("h", 1))\n'),
        )
        for name, source in cases:
            with self.subTest(name):
                code = _code_without_comments_or_docstrings(source)
                self.assertTrue(
                    any(marker in code for marker in _MARKER_FAMILY_C), code)
                self.assertEqual(
                    _scan_forbidden_markers("fixture_module", source), 1)

    def test_code_string_literals_still_hit(self):
        cases = (
            ("family_a_path_literal", 'p = Path("/tmp/x")\n',
             _MARKER_FAMILY_A),
            ("family_d_patch_target", 'm = mock.patch("subprocess.run")\n',
             _MARKER_FAMILY_D),
            ("family_d_shebang_literal", 'header = "#!/bin/sh"\n',
             _MARKER_FAMILY_D),
        )
        for name, source, family in cases:
            with self.subTest(name):
                code = _code_without_comments_or_docstrings(source)
                self.assertTrue(
                    any(marker in code for marker in family), code)
                self.assertGreaterEqual(
                    _scan_forbidden_markers("fixture_module", source), 1)

    def test_subprocess_run_call_is_a_family_d_hit(self):
        source = 'subprocess.run(["true"])\n'
        self.assertEqual(_scan_forbidden_markers("fixture_module", source), 1)


class HermeticModulesMarkerScanRegressionTest(unittest.TestCase):
    """Every tests/gate_manifest.json hermetic_modules member is registered in
    canonical_lanes. A member that gains a forbidden marker is not a red gate:
    the impact planner scans the candidate and defers it
    (test_listed_module_that_gains_a_marker_is_deferred_not_failed)."""

    def test_every_hermetic_module_is_registered(self):
        repo_root = Path(__file__).resolve().parents[1]
        manifest = json.loads(
            (repo_root / "tests" / "gate_manifest.json").read_text())
        registered = {module for lane in manifest["canonical_lanes"] for module in lane}
        self.assertEqual(
            [module for module in manifest["hermetic_modules"] if module not in registered], [])

    def test_the_scan_still_counts_each_marker_family(self):
        self.assertEqual(_scan_forbidden_markers("test_fixture", "VALUE = 1\n"), 0)
        self.assertEqual(_scan_forbidden_markers("test_fixture", 'PATH = "/tmp/x"\n'), 1)
        self.assertEqual(_scan_forbidden_markers(
            "test_fixture", 'import subprocess\nPATH = "/tmp/x"\n'), 2)

    def test_reporting_cases_are_selectable_but_execution_suites_are_not(self):
        root = Path(__file__).resolve().parents[1]
        manifest = json.loads((root / "tests/gate_manifest.json").read_text())
        selected = set(manifest["hermetic_modules"])
        self.assertIn("test_factory_analytics", selected)
        self.assertFalse({"test_service_loop", "test_service_loop_macos",
                          "test_verification_policy_portable"} & selected)
        self.assertNotIn("test_factory_analytics",
                         verification_preflight.hazardous_test_modules(str(root)))


class ProofReachTest(unittest.TestCase):
    """A storage change selects every database proof that reaches it (2026-11-03:
    the cutover proof reached push_registry through agentos/push.py, was not
    selected at landing, and failed the release)."""

    def test_a_proof_reaching_storage_through_helpers_is_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {
                "tests/gate_manifest.json": json.dumps(
                    {"disposable_command_proofs": ["tools/postgres_thing_proof.py"]}),
                "tools/postgres_thing_proof.py": "from tools import postgres_thing_checks\n",
                "tools/postgres_thing_checks.py": (
                    "from agentos import push\n\n"
                    "def run():\n    from agentos.storage import lazy\n"),
                "agentos/__init__.py": "",
                "agentos/push.py": "from .storage import push_registry\n",
                "agentos/storage/__init__.py": "",
                "agentos/storage/push_registry.py": "",
                "agentos/storage/lazy.py": "",
            }
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            references = test_impact_mod.test_references(root)
            self.assertIn("tools/postgres_thing_proof.py", test_impact_mod.native_checks(
                root, references, "agentos/storage/push_registry.py"))
            self.assertNotIn("tools/postgres_thing_proof.py", test_impact_mod.native_checks(
                root, references, "agentos/storage/lazy.py"),
                "an import inside a function does not select the proof")


class PathReaderSelectionTest(unittest.TestCase):
    """A test reading a changed agentos file by path runs with the change
    (2026-11-23: tests/test_transitions.py reads ROOT / "agentos" / "service.py"
    and a service.py change did not select it)."""

    REPOSITORY = Path(__file__).resolve().parents[1]

    def obligations(self, root: Path, path: str) -> set[str]:
        return test_impact_mod.file_obligations(
            root, test_impact_mod.test_references(root), path, support={})

    def test_a_joined_path_reader_in_this_repository_is_selected(self):
        source = (self.REPOSITORY / "tests" / "test_transitions.py").read_text()
        self.assertIn('ROOT / "agentos" / "service.py"', source)
        self.assertNotIn('"agentos/service.py"', source)
        self.assertIn("test_transitions", self.obligations(self.REPOSITORY, "agentos/service.py"))

    def test_an_agentos_file_the_test_does_not_read_by_path_selects_nothing(self):
        self.assertNotIn("test_transitions", self.obligations(self.REPOSITORY, "agentos/transitions.py"),
                         "an import is not a read by path")

    def test_a_single_literal_reader_is_selected_and_native_checks_are_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {
                "tests/gate_manifest.json": json.dumps(
                    {"disposable_command_proofs": ["tools/postgres_thing_proof.py"]}),
                "tools/postgres_thing_proof.py": "from agentos.storage import thing\n",
                "tests/test_literal.py": (
                    "from pathlib import Path\n"
                    "SOURCE = Path(__file__).parents[1] / 'agentos/storage/thing.py'\n"),
                "tests/test_joined.py": (
                    "from pathlib import Path\n"
                    "ROOT = Path(__file__).parents[1]\n"
                    "SOURCE = (ROOT / 'agentos' / 'storage' / 'thing.py').read_text()\n"),
                "tests/test_walk.py": (
                    "from pathlib import Path\n"
                    "ROOT = Path(__file__).parents[1]\n"
                    "SOURCES = sorted((ROOT / 'agentos' / 'storage').rglob('*.py'))\n"
                    "OTHER = ROOT / 'agentos' / 'storage' / 'other.py'\n"),
                "agentos/__init__.py": "",
                "agentos/storage/__init__.py": "",
                "agentos/storage/thing.py": "",
                "agentos/storage/other.py": "",
            }
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            self.assertEqual(self.obligations(root, "agentos/storage/thing.py"),
                             {"test_literal", "test_joined", "tools/postgres_thing_proof.py"})
            self.assertEqual(self.obligations(root, "agentos/storage/other.py"), {"test_walk"},
                             "a directory walk does not read every file")


class SymbolBindingPrecisionTest(unittest.TestCase):
    """A bare-name match counts only when the test can reach the changed file.

    2026-09-26: a two-function change to tools/fastlane.py failed contained
    verification because 271 tests named `main` (every `unittest.main()`).
    """

    setUp = ChangedSymbolTestImpactTest.setUp
    tearDown = ChangedSymbolTestImpactTest.tearDown
    git = ChangedSymbolTestImpactTest.git
    write = ChangedSymbolTestImpactTest.write
    commit = ChangedSymbolTestImpactTest.commit
    plan = ChangedSymbolTestImpactTest.plan

    def registry(self, *modules):
        self.write("tools/test_gate.py", "# stub gate script\n")
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [list(modules)], "hermetic_modules": list(modules)}))

    def symbol_selected(self, plan):
        return {item.module: set(item.symbols) for item in plan.selected
                if item.symbols and not any(
                    reason.endswith("architecture_map_focus") for reason in item.reasons)}

    def hub_fixture(self, unrelated=6):
        names = [f"test_unrelated_{index}" for index in range(unrelated)]
        self.registry("test_hub_tool", "test_hub_cli", *names)
        self.write("agentos/__init__.py", "")
        self.write("agentos/core.py", "def helper():\n    return 1\n")
        self.write("tools/hub.py", (
            "def ship(request):\n    return request\n\n\n"
            "def main(argv=None):\n    return ship(argv)\n"))
        self.write("tests/test_hub_tool.py", (
            "import importlib.util\nimport unittest\nfrom pathlib import Path\n\n"
            "ROOT = Path(__file__).resolve().parents[1]\n"
            "spec = importlib.util.spec_from_file_location('hub', ROOT / 'tools/hub.py')\n"
            "hub = importlib.util.module_from_spec(spec)\n\n\n"
            "class HubTest(unittest.TestCase):\n"
            "    def test_ship(self):\n        hub.ship({})\n\n\n"
            "if __name__ == '__main__':\n    unittest.main()\n"))
        self.write("tests/test_hub_cli.py", (
            "import subprocess\nimport unittest\n\n\n"
            "class HubCliTest(unittest.TestCase):\n"
            "    def test_cli(self):\n"
            "        subprocess.run(['python3', 'tools/hub.py', 'ship'])\n"))
        for name in names:
            self.write(f"tests/{name}.py", (
                "import unittest\nfrom agentos.core import helper\n\n\n"
                "class UnrelatedTest(unittest.TestCase):\n"
                "    def test_helper(self):\n"
                "        self.assertEqual(helper(), 1)\n        self.ship = None\n\n\n"
                "if __name__ == '__main__':\n    unittest.main()\n"))
        base = self.commit("hub base")
        self.write("tools/hub.py", (
            "def _active_duplicate(request):\n    return None\n\n\n"
            "def ship(request, allow_duplicate=False):\n"
            "    return None if _active_duplicate(request) else request\n\n\n"
            "def main(argv=None):\n    return ship(argv)\n"))
        return base, self.commit("refuse duplicate ships")

    def test_hub_tool_change_selects_only_tests_that_load_the_tool(self):
        base, head = self.hub_fixture()
        lexical = [path for path in (self.repo / "tests").glob("test_*.py")
                   if "ship" in path.read_text()]
        self.assertEqual(len(lexical), 8)  # the old bare-name rule exceeds the cap of 3

        with mock.patch.object(test_impact_mod, "MAX_REFERENCE_CANDIDATES", 3):
            plan = self.plan(base, head)

        self.assertEqual(self.symbol_selected(plan), {
            "test_hub_tool": {"ship"}, "test_hub_cli": {"ship"}})
        self.assertIn("test_hub_tool", [item.module for item in plan.additions])

    def test_precise_closure_above_the_cap_without_gate_selection_refuses(self):
        # The fixture has no architecture map, so the composition gate's
        # selection is blocked; verification names that cause and the fanout.
        base, head = self.hub_fixture(unrelated=1)

        with mock.patch.object(test_impact_mod, "MAX_REFERENCE_CANDIDATES", 1), \
                self.assertRaises(TestImpactError) as caught:
            self.plan(base, head)

        fanout = ("2 registered modules statically match changed symbols; inspection cap is 1; "
                  "widest changed symbols: ship in tools/hub.py: 2 modules")
        self.assertEqual(caught.exception.code, "test_impact.reference_fanout_fallback_unavailable")
        self.assertTrue(caught.exception.detail.startswith(
            "composition-gate fallback selection failed (impact_classification_unavailable: "))
        self.assertTrue(caught.exception.detail.endswith("); " + fanout))
        event = caught.exception.to_event()
        self.assertEqual(event["selection_cause"]["reason"], "impact_classification_unavailable")
        self.assertEqual(event["fanout"]["detail"], fanout)
        self.assertEqual(event["fanout"]["reference_candidates"], 2)
        self.assertEqual(event["fanout"]["cap"], 1)

    def test_deleted_tool_binds_bare_names_in_the_base_tree(self):
        # 2026-11-08: deleting tools/epoch.py matched 422 modules through unittest.main.
        _, base = self.hub_fixture()
        for path in ("tools/hub.py", "tests/test_hub_tool.py", "tests/test_hub_cli.py"):
            (self.repo / path).unlink()
        head = self.commit("delete the hub tool and its tests")
        lexical = [path for path in (self.repo / "tests").glob("test_*.py")
                   if "main" in path.read_text()]
        self.assertEqual(len(lexical), 6)  # every unittest.main() names the deleted main

        with mock.patch.object(test_impact_mod, "MAX_REFERENCE_CANDIDATES", 3):
            plan = self.plan(base, head)

        self.assertEqual(self.symbol_selected(plan), {})

    def test_a_test_that_imported_the_deleted_tool_still_binds(self):
        _, base = self.hub_fixture(unrelated=0)
        self.write("tests/test_hub_import.py", (
            "import unittest\nfrom agentos.core import helper\nfrom tools.hub import ship\n\n\n"
            "class ImportTest(unittest.TestCase):\n"
            "    def test_ship(self):\n        ship(helper())\n"))
        self.registry("test_hub_tool", "test_hub_cli", "test_hub_import")
        base = self.commit("import the hub tool")
        (self.repo / "tools/hub.py").unlink()
        head = self.commit("delete the hub tool only")

        plan = self.plan(base, head)

        self.assertEqual(self.symbol_selected(plan).get("test_hub_import"), {"ship"})

    def test_a_test_next_to_an_opaque_loader_keeps_the_lexical_rule(self):
        _, base = self.hub_fixture(unrelated=1)
        self.write("tests/test_unrelated_0.py", (
            "import importlib\nimport unittest\nfrom agentos.core import helper\n\n\n"
            "class UnrelatedTest(unittest.TestCase):\n"
            "    def test_helper(self):\n"
            "        self.ship = importlib.import_module(self.name)\n        helper()\n"))
        (self.repo / "tools/hub.py").unlink()
        head = self.commit("delete the hub tool next to an opaque loader")

        plan = self.plan(base, head)

        self.assertEqual(self.symbol_selected(plan).get("test_unrelated_0"), {"ship"})

    def test_a_test_new_in_the_head_tree_keeps_the_lexical_rule(self):
        _, base = self.hub_fixture(unrelated=0)
        (self.repo / "tools/hub.py").unlink()
        self.write("tests/test_hub_new.py", (
            "import unittest\nfrom agentos.core import helper\n\n\n"
            "class NewTest(unittest.TestCase):\n"
            "    def test_ship(self):\n        self.ship = helper()\n"))
        self.registry("test_hub_tool", "test_hub_cli", "test_hub_new")
        head = self.commit("delete the hub tool and add a test")

        plan = self.plan(base, head)

        self.assertEqual(self.symbol_selected(plan).get("test_hub_new"), {"ship"})

    def fanout_error(self, symbols, references):
        """Raise reference_fanout over modules naming lexically bound symbols."""
        index = {"files": [
            {"path": f"tests/test_m{number}.py", "module": f"tests.test_m{number}",
             "references": [{"name": name} for name in names]}
            for number, names in enumerate(references)]}
        reasons = {name: {f"{path}:callable_changed:{name}"}
                   for name, path in symbols.items()}
        with mock.patch.object(test_impact_mod, "MAX_REFERENCE_CANDIDATES", 1), \
                self.assertRaises(TestImpactError) as caught:
            test_impact_mod._index_reference_candidates(
                index, reasons, sorted(set(symbols.values())),
                frozenset(f"test_m{number}" for number in range(len(references))))
        self.assertEqual(caught.exception.code, "test_impact.reference_fanout")
        return caught.exception.detail

    def test_reference_fanout_names_the_five_widest_symbols(self):
        symbols = {"beta": "agentos/b.py", "alpha": "agentos/a.py", "gamma": "tools/g.py",
                   "delta": "agentos/d.py", "eps": "agentos/e.py", "zeta": "agentos/z.py"}
        detail = self.fanout_error(symbols, [
            ["alpha", "beta", "gamma", "delta", "eps"], ["alpha", "beta", "gamma", "delta"],
            ["alpha", "beta", "gamma"], ["beta"], ["beta"], ["zeta"]])

        self.assertEqual(detail, (
            "6 registered modules statically match changed symbols; inspection cap is 1; "
            "widest changed symbols: beta in agentos/b.py: 5 modules; "
            "alpha in agentos/a.py: 3 modules; gamma in tools/g.py: 3 modules; "
            "delta in agentos/d.py: 2 modules; eps in agentos/e.py: 1 modules"))

    def test_reference_fanout_detail_drops_whole_entries_past_500_characters(self):
        names = [f"{letter}_{'x' * 120}" for letter in "abcde"]
        detail = self.fanout_error({name: "agentos/wide.py" for name in names},
                                   [names[:5 - number] for number in range(5)])
        entries = [f"{name} in agentos/wide.py: {5 - number} modules"
                   for number, name in enumerate(names)]
        prefix = ("5 registered modules statically match changed symbols; "
                  "inspection cap is 1; widest changed symbols: ")

        self.assertLessEqual(len(detail), 500)
        self.assertEqual(detail, prefix + "; ".join(entries[:2]))
        self.assertGreater(len(detail) + len("; " + entries[2]), 500)

    def test_core_module_change_selects_every_real_importer(self):
        self.registry("test_direct", "test_module_alias", "test_reexport",
                      "test_patch_string", "test_other_helper")
        self.write("agentos/__init__.py", "from .core import helper\n")
        self.write("agentos/core.py", "def helper():\n    return 1\n")
        self.write("tools/other.py", "def helper():\n    return 2\n")
        self.write("agentos/host.py", "from agentos import core as core_mod\n")
        self.write("tests/test_direct.py", "from agentos.core import helper\nhelper()\n")
        self.write("tests/test_module_alias.py", "from agentos import core\ncore.helper()\n")
        self.write("tests/test_reexport.py", "from agentos import helper\nhelper()\n")
        self.write("tests/test_patch_string.py", (
            "from unittest import mock\n"
            "mock.patch('agentos.host.core_mod.helper')\n"))
        self.write("tests/test_other_helper.py", "from tools.other import helper\nhelper()\n")
        base = self.commit("core base")
        self.write("agentos/core.py", "def helper():\n    return 3\n")
        head = self.commit("change core helper")

        selected = self.symbol_selected(self.plan(base, head))

        self.assertEqual(set(selected), {
            "test_direct", "test_module_alias", "test_reexport", "test_patch_string"})

    def test_method_reached_through_another_module_stays_selected(self):
        # The test never imports the changed module; the object flows from
        # a factory. Old and new rules both select it, plus the lexical
        # fallbacks for a test with no static provenance or an opaque loader.
        self.registry("test_factory", "test_no_imports", "test_opaque_loader",
                      "test_unreachable")
        self.write("agentos/__init__.py", "")
        self.write("agentos/model.py", "class Engine:\n    def run(self):\n        return 1\n")
        self.write("agentos/factory.py", "from agentos.model import Engine\n\ndef make():\n    return Engine()\n")
        self.write("agentos/plain.py", "def other():\n    return 0\n")
        self.write("tools/loader.py", "import importlib\n\ndef load(name):\n    return importlib.import_module(name)\n")
        self.write("tests/test_factory.py", "from agentos.factory import make\nmake().run()\n")
        self.write("tests/test_no_imports.py", "def test_run(engine):\n    engine.run()\n")
        self.write("tests/test_opaque_loader.py", "from tools.loader import load\nload(NAME).run()\n")
        self.write("tests/test_unreachable.py", "from agentos.plain import other\nother().run()\n")
        base = self.commit("method base")
        self.write("agentos/model.py", "class Engine:\n    def run(self):\n        return 2\n")
        head = self.commit("change method")
        manifest = generate_manifest(self.repo, base, head)
        _, reasons = test_impact_mod._changed_symbols(self.repo, base, head, manifest.entries)
        lexical = {name for name in ("test_factory", "test_no_imports",
                                     "test_opaque_loader", "test_unreachable")
                   if "run" in (self.repo / f"tests/{name}.py").read_text()}

        selected = set(self.symbol_selected(self.plan(base, head)))

        self.assertEqual(set(reasons), {"run"})
        self.assertEqual(selected, {"test_factory", "test_no_imports", "test_opaque_loader"})
        self.assertLessEqual(selected, lexical)

    def loop_fixture(self, *modules):
        """Change Loop.run in agentos/server.py; tests reach it three ways."""
        self.registry("test_server_module", "test_loop_import", "test_transitive_run",
                      *modules)
        self.write("agentos/__init__.py", "")
        self.write("agentos/server.py", (
            "class Loop:\n    def run(self):\n        return 1\n\n\n"
            "def serve():\n    return Loop()\n"))
        self.write("agentos/client.py", (
            "from agentos.server import serve\n\n\ndef connect():\n    return serve()\n"))
        self.write("tests/test_server_module.py", "import agentos.server\nagentos.server.Loop().run()\n")
        self.write("tests/test_loop_import.py", "from agentos.server import Loop\nLoop().run()\n")
        self.write("tests/test_transitive_run.py", "from agentos.client import connect\nconnect().run()\n")
        base = self.commit("loop base")
        self.write("agentos/server.py", (
            "class Loop:\n    def run(self):\n        return 2\n\n\n"
            "def serve():\n    return Loop()\n"))
        return base

    def test_method_change_selects_only_tests_that_import_its_module_or_class(self):
        base = self.loop_fixture()
        head = self.commit("change Loop.run")
        reach = test_impact_mod._ReachIndex(test_impact_mod.build_repository_index(
            self.repo, head, reference_names=("run",)))

        selected = self.symbol_selected(self.plan(base, head))

        self.assertIn("agentos/server.py", reach.deep("tests/test_transitive_run.py"))
        self.assertEqual(selected, {"test_server_module": {"run"}, "test_loop_import": {"run"}})

    def test_module_function_change_skips_a_same_named_function_elsewhere(self):
        self.registry("test_jobs_run", "test_other_run")
        self.write("agentos/__init__.py", "")
        self.write("agentos/jobs.py", "def run():\n    return 1\n")
        self.write("tools/other.py", "def run():\n    return 0\n")
        self.write("tests/test_jobs_run.py", "from agentos.jobs import run\nrun()\n")
        self.write("tests/test_other_run.py", "from tools.other import run\nrun()\n")
        base = self.commit("jobs base")
        self.write("agentos/jobs.py", "def run():\n    return 2\n")
        head = self.commit("change jobs.run")

        selected = self.symbol_selected(self.plan(base, head))

        self.assertEqual(selected, {"test_jobs_run": {"run"}})

    def callable_collision_fixture(self, symbol="main", *, unrelated=1, consumers=1):
        """Commit one changed callable, local namesakes and bound consumers."""
        holder = "Entry" if symbol == "__init__" else symbol
        suffix = ".__init__" if symbol == "__init__" else ""

        def definition(value):
            if suffix:
                return f"class Entry:\n    def __init__(self):\n        self.value = {value}\n"
            return f"def {symbol}(value=None):\n    return {value}\n"

        tests = {
            "test_direct": f"from agentos.entry import {holder}\n{holder}{suffix}(None)\n",
            "test_alias": f"from agentos.entry import {holder} as launch\nlaunch{suffix}(None)\n",
            "test_module": f"import agentos.entry\nagentos.entry.{holder}{suffix}(None)\n",
            "test_module_alias": f"import agentos.entry as target\ntarget.{holder}{suffix}(None)\n",
            "test_from_module": f"from agentos import entry as target\ntarget.{holder}{suffix}(None)\n",
            "test_reexport": f"from agentos.api import {holder}\n{holder}{suffix}(None)\n",
            "test_patch": f"from unittest.mock import patch\npatch('agentos.entry.{holder}{suffix}')\n",
        }
        for number in range(consumers):
            tests[f"test_bound_{number}"] = tests["test_direct"]
        bound = set(tests)
        for number in range(unrelated):
            tests[f"test_local_{number}"] = definition(0) + f"{holder}{suffix}(None)\n"
        tests["test_other_member"] = (
            "from agentos.entry import helper\n" + definition(0)
            + f"{holder}{suffix}(None)\nhelper()\n")
        tests["test_other_module"] = (
            f"from tools.other import {holder} as other\nother{suffix}(None)\n")
        self.registry(*sorted(tests))
        self.write("agentos/__init__.py", "")
        self.write("agentos/api.py", f"from agentos.entry import {holder}\n")
        self.write("tools/other.py", definition(0))
        helper = "\ndef helper():\n    return 0\n"
        self.write("agentos/entry.py", definition(1) + helper)
        for name, source in tests.items():
            self.write(f"tests/{name}.py", source)
        base = self.commit(f"{symbol} collision base")
        self.write("agentos/entry.py", definition(2) + helper)
        return base, self.commit(f"change entry {symbol}"), bound

    def test_colliding_callables_require_the_changed_module_binding(self):
        for symbol in ("main", "run", "__init__"):
            with self.subTest(symbol=symbol):
                base, head, bound = self.callable_collision_fixture(symbol)

                plan = self.plan(base, head)

                self.assertEqual(self.symbol_selected(plan), {name: {symbol} for name in bound})
                self.assertIsNone(plan.gate_fallback)

    def test_local_name_collisions_above_the_cap_do_not_trigger_fallback(self):
        base, head, bound = self.callable_collision_fixture(unrelated=257)
        with mock.patch.object(test_impact_mod, "plan_release_impact") as release:
            plan = self.plan(base, head)

        # Asked once, as the shared selection, never as a fanout fallback.
        release.assert_called_once_with(self.repo, base, head)
        self.assertIsNone(plan.gate_fallback)
        self.assertEqual(set(self.symbol_selected(plan)), bound)

    def test_unique_callable_with_no_static_provenance_keeps_conservative_matching(self):
        self.registry("test_fixture")
        self.write("agentos/entry.py", "def unique_entry():\n    return 1\n")
        self.write("tests/test_fixture.py", "def test_entry(obj):\n    obj.unique_entry()\n")
        base = self.commit("unique callable base")
        self.write("agentos/entry.py", "def unique_entry():\n    return 2\n")
        head = self.commit("change unique callable")

        self.assertEqual(self.symbol_selected(self.plan(base, head)),
                         {"test_fixture": {"unique_entry"}})

    def test_reexported_class_binds_its_changed_method(self):
        self.registry("test_reexport_loop")
        self.write("agentos/__init__.py", "from agentos.server import Loop\n")
        self.write("agentos/server.py", "class Loop:\n    def run(self):\n        return 1\n")
        self.write("tests/test_reexport_loop.py", "from agentos import Loop\nLoop().run()\n")
        base = self.commit("reexport base")
        self.write("agentos/server.py", "class Loop:\n    def run(self):\n        return 2\n")
        head = self.commit("change Loop.run")

        self.assertEqual(self.symbol_selected(self.plan(base, head)),
                         {"test_reexport_loop": {"run"}})

    def test_removed_call_target_binds_through_every_same_file_definition(self):
        self.registry("test_tick_loop", "test_tick_transitive")
        self.write("agentos/__init__.py", "")
        self.write("agentos/server.py", (
            "class Loop:\n    def run(self):\n        self._tick()\n        return 1\n\n"
            "    def _tick(self):\n        return 0\n\n\n"
            "class Idle:\n    def _tick(self):\n        return 0\n\n\n"
            "def serve():\n    return Loop()\n"))
        self.write("agentos/client.py", "from agentos.server import serve\n")
        self.write("agentos/api.py", "from agentos.server import Idle\n")
        self.write("tests/test_tick_loop.py", "from agentos.api import Idle\nIdle()._tick()\n")
        self.write("tests/test_tick_transitive.py", "from agentos.client import serve\nserve()._tick()\n")
        base = self.commit("tick base")
        source = self.repo / "agentos/server.py"
        source.write_text(source.read_text().replace("        self._tick()\n", ""))
        head = self.commit("stop ticking")
        manifest = generate_manifest(self.repo, base, head)
        _, reasons, definitions = test_impact_mod._changed_definitions(
            self.repo, base, head, manifest.entries)

        selected = self.symbol_selected(self.plan(base, head))

        self.assertEqual(reasons["_tick"], {"agentos/server.py:call_target_removed:Loop.run"})
        self.assertEqual(definitions["_tick"], {
            ("agentos/server.py", "Loop._tick"), ("agentos/server.py", "Idle._tick")})
        self.assertEqual(selected, {"test_tick_loop": {"_tick"}})

    def test_reference_fanout_names_each_widest_definition_with_its_file(self):
        base = self.loop_fixture("test_worker_run")
        self.write("agentos/worker.py", "class Worker:\n    def run(self):\n        return 3\n")
        self.write("tests/test_worker_run.py", "from agentos.worker import Worker\nWorker().run()\n")
        head = self.commit("add Worker.run")

        with mock.patch.object(test_impact_mod, "MAX_REFERENCE_CANDIDATES", 1), \
                self.assertRaises(TestImpactError) as caught:
            self.plan(base, head)

        self.assertEqual(caught.exception.code, "test_impact.reference_fanout_fallback_unavailable")
        self.assertEqual(caught.exception.evidence["fanout"]["detail"], (
            "3 registered modules statically match changed symbols; inspection cap is 1; "
            "widest changed symbols: Loop.run in agentos/server.py and "
            "Worker.run in agentos/worker.py: 3 modules; Worker in agentos/worker.py: 1 modules"))


class ReferenceFanoutGateFallbackTest(unittest.TestCase):
    """Above the reference cap, verification runs the composition gate's checks."""

    setUp = ChangedSymbolTestImpactTest.setUp
    tearDown = ChangedSymbolTestImpactTest.tearDown
    git = ChangedSymbolTestImpactTest.git
    write = ChangedSymbolTestImpactTest.write
    commit = ChangedSymbolTestImpactTest.commit
    plan = ChangedSymbolTestImpactTest.plan
    registry = SymbolBindingPrecisionTest.registry
    hub_fixture = SymbolBindingPrecisionTest.hub_fixture
    callable_collision_fixture = SymbolBindingPrecisionTest.callable_collision_fixture
    authored = (("python3", "-m", "unittest", "tests.test_hub_tool"),)
    lanes = [["test_hub_tool", "test_sandbox"],
             ["test_hub_cli", "test_unrelated_0", "test_brain_browser_native"],
             ["test_idle"]]
    weights = {"test_hub_tool": 400.0}
    selection = ["test_hub_tool", "test_hub_cli", "test_unrelated_0", "test_sandbox",
                 "test_brain_browser_native", "test_hub_tool.HubTest.test_ship",
                 "test_unregistered.Case", "test_unregistered.Case.test_one",
                 "tools/postgres_service_proof.py"]

    def gate_fixture(self):
        """The hub change, gated by three lanes with a pinned and a browser module."""
        base, _ = self.hub_fixture(unrelated=1)
        for name in ("test_sandbox", "test_brain_browser_native", "test_idle"):
            self.write(f"tests/{name}.py", "import unittest\n")
        self.write("tests/test_unrelated_0.py", "from tests.native_case import NativeCase\n"
                   + (self.repo / "tests/test_unrelated_0.py").read_text())
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": self.lanes, "hermetic_modules": [],
            "fly_module_weights_seconds": self.weights}))
        return base, self.commit("gate lanes")

    def scope(self, head, **overrides):
        return {"kind": "focused", "reason": "declared_behavior_checks",
                "modules": list(self.selection), "manifest_digest": "sha256:" + "d" * 64,
                **overrides}

    def fallback_plan(self, base, head, cap=1):
        from agentos import proof_stages
        with mock.patch.object(test_impact_mod, "MAX_REFERENCE_CANDIDATES", cap), \
                mock.patch.object(proof_stages, "host_contains_verification", return_value=True), \
                mock.patch.object(test_impact_mod, "plan_release_impact",
                                  return_value=self.scope(head)) as release:
            plan = self.plan(base, head, self.authored)
        return plan, release

    def test_the_cap_stays_256(self):
        self.assertEqual(test_impact_mod.MAX_REFERENCE_CANDIDATES, 256)

    def test_genuinely_bound_collision_overflow_keeps_fallback_and_refusal(self):
        base, head, bound = self.callable_collision_fixture(consumers=257)
        with mock.patch.object(test_impact_mod, "plan_release_impact", return_value={
                "kind": "focused", "reason": "declared_behavior_checks",
                "modules": sorted(bound)}) as release:
            plan = self.plan(base, head)

        release.assert_called_once_with(self.repo, base, head)
        self.assertEqual(plan.gate_fallback.fanout["reference_candidates"], len(bound))
        self.assertEqual(plan.gate_fallback.fanout["cap"], 256)
        self.assertEqual(set(plan.gate_fallback.selected_checks), bound)
        self.assertEqual({name for shard in plan.gate_fallback.shards for name in shard.checks}, bound)
        with mock.patch.object(test_impact_mod, "plan_release_impact", return_value={
                "kind": "blocked", "reason": "focused_proof_missing"}), \
                self.assertRaises(TestImpactError) as caught:
            self.plan(base, head)
        self.assertEqual(caught.exception.code, test_impact_mod.REFERENCE_FANOUT_FALLBACK_UNAVAILABLE)
        self.assertEqual(caught.exception.evidence["fanout"]["reference_candidates"], len(bound))

    def test_at_the_cap_selection_and_authored_commands_are_unchanged(self):
        base, head = self.gate_fixture()
        with mock.patch.object(test_impact_mod, "MAX_REFERENCE_CANDIDATES", 2), \
                mock.patch.object(test_impact_mod, "plan_release_impact") as release:
            plan = self.plan(base, head, self.authored)

        # Asked once, as the shared selection, never as a fanout fallback.
        release.assert_called_once_with(self.repo, base, head)
        self.assertIsNone(plan.gate_fallback)
        self.assertNotIn("gate_fallback", plan.to_event())
        self.assertEqual({item.module for item in plan.selected if item.symbols},
                         {"test_hub_tool", "test_hub_cli"})
        self.assertEqual(plan.commands, self.authored + tuple(
            item.command for item in plan.additions))

    def test_above_the_cap_runs_the_gate_selection_with_its_dispatch_placement(self):
        from agentos.runner import fly_gate
        base, head = self.gate_fixture()

        plan, release = self.fallback_plan(base, head)

        release.assert_called_once_with(self.repo, base, head)
        fallback = plan.gate_fallback
        self.assertEqual((plan.selected, plan.additions), ((), ()))
        self.assertEqual(fallback.selected_checks, tuple(self.selection))
        # The composition gate's own Fly dispatch for the same lanes.
        config = fly_gate.FlyGateConfig(
            candidate=head, image="registry/gate@sha256:" + "0" * 64, app="gate",
            region="iad", module_weights=self.weights,
            native_modules=frozenset({"test_unrelated_0"}))
        whole = set(self.selection)
        dispatches, local = fly_gate.dispatch_plan(
            config, [[name for name in lane if name in whole] for lane in self.lanes])
        expected = sorted(
            [(item.shard, "linux", item.modules,
              fly_gate.GATE_ENTRYPOINT + tuple(item.machine_config["init"]["cmd"]))
             for item in dispatches]
            + [(item.shard, "macos", item.modules, fly_gate.GATE_ENTRYPOINT + tuple(
                fly_gate.shard_worker_args(item.shard, item.modules))) for item in local])
        placed = [(item.shard, item.platform, item.checks, item.command)
                  for item in fallback.shards if item.shard is not None]
        # The authored command runs test_hub_tool whole, so its Linux shard
        # leaves it out (and, holding nothing else, is not run).
        self.assertEqual(expected[0][:3], (1, "linux", ("test_hub_tool",)))
        self.assertEqual(placed, [row for row in expected if row[2] != ("test_hub_tool",)])
        self.assertEqual([item.to_dict() for item in fallback.declared_cover], [{
            "label": "declared:test_hub_tool", "check": "test_hub_tool", "checks": ["test_hub_tool"],
            "shard": "linux:1", "command_index": 0, "command": list(self.authored[0])}])
        self.assertIn((1, "macos", ("test_sandbox",)), [row[:3] for row in placed])
        self.assertEqual(
            [(item.label, item.command) for item in fallback.shards if item.shard is None],
            [("pool:test_unregistered.Case",
              ("python3", "-B", "-P", "tools/release_gate.py", "--worker", "test_unregistered.Case")),
             ("pool:tools/postgres_service_proof.py",
              ("python3", "-B", "-P", "tools/release_gate.py", "--worker",
               "tools/postgres_service_proof.py"))])
        self.assertEqual([item.to_dict() for item in plan.deferred_modules],
                         [{"module": "test_brain_browser_native", "reason": "browser_proof"}])
        self.assertEqual(plan.commands[:1], self.authored)
        self.assertEqual(plan.commands[1:], tuple(item.command for item in fallback.shards))

    def test_fallback_evidence_binds_the_candidate_fanout_and_selection(self):
        base, head = self.gate_fixture()

        event = self.fallback_plan(base, head)[0].to_event()["gate_fallback"]

        self.assertEqual(event["candidate"], {
            "base_commit": base, "head_commit": head,
            "manifest_digest": "sha256:" + "d" * 64})
        self.assertEqual((event["reference_candidates"], event["cap"]), (2, 1))
        self.assertEqual(event["detail"], (
            "2 registered modules statically match changed symbols; inspection cap is 1; "
            "widest changed symbols: ship in tools/hub.py: 2 modules"))
        self.assertEqual(event["widest_symbols"], [{"symbol": "ship", "modules": 2, "definitions": [
            {"qualified": "ship", "paths": ["tools/hub.py"]}]}])
        self.assertEqual(event["selection"]["checks"], self.selection)
        self.assertEqual([shard["label"] for shard in event["shards"]][-2:],
                         ["pool:test_unregistered.Case", "pool:tools/postgres_service_proof.py"])

    def test_uncomputable_gate_selection_refuses_with_cause_and_fanout(self):
        base, head = self.gate_fixture()
        blocked = {"kind": "blocked", "reason": "focused_proof_missing",
                   "missing": ["tools/hub.py"], "remedy": "Declare focused_test_modules",
                   "change_requirements": {"large": "advisory"}}
        manifest = generate_manifest(self.repo, base, head)

        with mock.patch.object(test_impact_mod, "MAX_REFERENCE_CANDIDATES", 1), \
                mock.patch.object(test_impact_mod, "plan_release_impact", return_value=blocked):
            execution = test_impact_mod.execute_impacted_verification(
                mock.Mock(), repository=self.repo, changed_manifest=manifest,
                manifest_payload={}, payload={"verification_commands": list(self.authored)})

        self.assertFalse(execution.ok)
        self.assertEqual(execution.observations, [])
        self.assertEqual(execution.event_kind, "verification.test_impact_blocked")
        self.assertEqual(execution.event["code"], test_impact_mod.REFERENCE_FANOUT_FALLBACK_UNAVAILABLE)
        self.assertIn("focused_proof_missing: tools/hub.py", execution.event["detail"])
        self.assertIn("2 registered modules statically match", execution.event["detail"])
        self.assertEqual(execution.event["selection_cause"], {
            "kind": "blocked", "reason": "focused_proof_missing",
            "missing": ["tools/hub.py"], "remedy": "Declare focused_test_modules"})
        self.assertEqual(execution.event["fanout"]["reference_candidates"], 2)
        self.assertIn("focused_proof_missing", execution.blocked)

    def execute(self, plan, host, codes=None):
        """Run the plan with a runner whose exit codes are keyed by command."""
        calls = []

        class Runner:
            def run(self, **kwargs):
                calls.append(tuple(kwargs["argv"]))
                code, timed_out = (codes or {}).get(tuple(kwargs["argv"]), (0, False))
                return SimpleNamespace(to_dict=lambda: {
                    "argv": kwargs["argv"], "exit_code": code, "timed_out": timed_out,
                    "stdout_tail": "", "stderr_tail": ""})

        manifest = SimpleNamespace(base_commit="base", head_commit="head", entries=(), digest="digest")
        with mock.patch.object(test_impact_mod, "plan_test_impact", return_value=plan), \
                mock.patch.object(test_impact_mod, "_verification_platform", return_value=host), \
                mock.patch.object(test_impact_mod, "verification_seal", return_value={}):
            execution = test_impact_mod.execute_impacted_verification(
                Runner(), repository="/repo", changed_manifest=manifest,
                manifest_payload={}, payload={})
        return execution, calls

    def test_complete_successful_shards_pass_and_are_recorded(self):
        base, head = self.gate_fixture()
        plan = self.fallback_plan(base, head)[0]

        execution, calls = self.execute(plan, "macos")

        self.assertTrue(execution.ok)
        self.assertEqual(tuple(calls), plan.commands)
        event = execution.event["gate_fallback"]
        self.assertEqual((event["complete"], event["passed"], event["verification_host"]),
                         (True, True, "macos"))
        self.assertEqual([row["label"] for row in event["results"]],
                         [shard.label for shard in plan.gate_fallback.shards]
                         + ["declared:test_hub_tool"])
        self.assertTrue(all(row["status"] == "passed" and row["exit_code"] == 0
                            for row in event["results"]))

    def test_failed_or_timed_out_shards_cannot_pass(self):
        base, head = self.gate_fixture()
        plan = self.fallback_plan(base, head)[0]
        first, last = plan.gate_fallback.shards[0], plan.gate_fallback.shards[-1]

        for outcome in ((1, False), (0, True)):
            with self.subTest(outcome=outcome):
                execution, _ = self.execute(plan, "macos", {first.command: outcome})
                self.assertFalse(execution.ok)
                self.assertEqual(execution.blocked,
                                 f"reference-fanout composition-gate fallback failed: {first.label} failed")
                self.assertFalse(execution.event["gate_fallback"]["passed"])
        execution, _ = self.execute(plan, "macos", {last.command: (2, False)})
        self.assertIn(f"{last.label} failed", execution.blocked)

    def test_a_macos_shard_on_a_linux_host_is_advisory(self):
        from agentos.runner import fly_gate
        base, head = self.gate_fixture()
        plan = self.fallback_plan(base, head)[0]
        pinned = next(shard for shard in plan.gate_fallback.shards if shard.platform == "macos")

        with mock.patch.object(fly_gate, "MACOS_RESULTS_ADVISORY", True):
            execution, calls = self.execute(plan, "linux")

        self.assertTrue(execution.ok, execution.blocked)
        self.assertNotIn(pinned.command, calls)
        event = execution.event["gate_fallback"]
        self.assertEqual((event["complete"], event["passed"]), (True, True))
        row = next(row for row in event["results"] if row["label"] == pinned.label)
        self.assertEqual(row["status"], "advisory")
        self.assertIn("platform_unavailable", row["reason"])
        # Review admission requires a receipt for exactly the commands this
        # host ran, never for the advisory Mac shard (brief 15, 2026-11-17).
        from agentos import service as service_mod
        manifest = SimpleNamespace(base_commit="base", head_commit="head", entries=())
        with mock.patch.object(service_mod, "plan_test_impact", return_value=plan), \
                mock.patch.object(service_mod.manifest_mod, "generate_manifest", return_value=manifest), \
                mock.patch.object(service_mod, "_verification_platform", return_value="linux"):
            review = MissionService._narrowed_verification_commands(
                None, SimpleNamespace(worktree_path="/repo", base_commit="base"), "head", self.authored)
        self.assertEqual([tuple(command) for command in review], calls)

    def test_a_macos_shard_on_a_linux_host_is_incomplete(self):
        from agentos.runner import fly_gate
        base, head = self.gate_fixture()
        plan = self.fallback_plan(base, head)[0]
        pinned = next(shard for shard in plan.gate_fallback.shards if shard.platform == "macos")

        with mock.patch.object(fly_gate, "MACOS_RESULTS_ADVISORY", False):
            execution, calls = self.execute(plan, "linux")

        self.assertFalse(execution.ok)
        self.assertNotIn(pinned.command, calls)
        self.assertEqual(tuple(calls), plan.commands_on("linux"))
        event = execution.event["gate_fallback"]
        self.assertEqual((event["complete"], event["passed"]), (False, False))
        self.assertEqual(execution.blocked,
                         f"reference-fanout composition-gate fallback incomplete: {pinned.label} not_run")
        self.assertIn("platform_unavailable", execution.failure_evidence)

    def test_a_failed_authored_command_fails_the_module_it_covers(self):
        base, head = self.gate_fixture()
        plan = self.fallback_plan(base, head)[0]

        execution, calls = self.execute(plan, "macos", {self.authored[0]: (1, False)})

        self.assertEqual(calls[0], self.authored[0])
        self.assertFalse(execution.ok)
        self.assertFalse(execution.event["gate_fallback"]["passed"])
        self.assertEqual(execution.blocked,
                         "reference-fanout composition-gate fallback failed: declared:test_hub_tool failed")


class ContainedProofFallbackTest(unittest.TestCase):
    """Synthetic selections and runner results preserve proof placement and failures."""

    execute = ReferenceFanoutGateFallbackTest.execute
    proof = "tools/postgres_pipeline_choices_proof.py"
    ordinary = "tools/postgres_load_proof.py"
    authored = (("python3", "-m", "unittest", "tests.test_fixture"),)

    def pool(self, name):
        return (*test_impact_mod.GATE_POOL_WORKER, name)

    def fallback_plan(self, *, contains=False, checks=None):
        from agentos import proof_stages
        selection = checks if checks is not None else [
            "test_fixture", "test_brain_browser_native", self.proof, self.ordinary,
            "test_unregistered.Case", "test_unregistered.Case.test_one"]
        fanout = test_impact_mod.ReferenceFanoutError(
            {"test_fixture": ("ship",)}, {"ship": {("tools/hub.py", "ship")}})
        with mock.patch.object(proof_stages, "host_contains_verification", return_value=contains), \
                mock.patch.object(test_impact_mod, "plan_release_impact", return_value={
                    "kind": "focused", "reason": "fixture", "modules": selection}), \
                mock.patch.object(test_impact_mod, "_gate_lanes", return_value=(
                    [["test_fixture", "test_brain_browser_native"]], {})), \
                mock.patch.object(test_impact_mod, "_show", return_value=""):
            fallback, deferred = test_impact_mod._gate_fallback(Path("/repo"), "base", "head", fanout)
        return test_impact_mod.TestImpactPlan(
            source_paths=(), changed_symbols=(), selected=(), covered=(), additions=(),
            deferred_modules=deferred, declared_commands=self.authored, gate_fallback=fallback)

    def test_unsupported_proof_is_selected_but_deferred_to_a_qualified_gate(self):
        plan = self.fallback_plan()
        event = plan.to_event()
        fallback = event["gate_fallback"]
        self.assertIn(self.proof, fallback["selection"]["checks"])
        [proof] = fallback["deferred"]
        self.assertEqual((proof["check"], proof["reason"], proof["destination"]),
                         (self.proof, "contained_verification", "deploy_gate:configured_mac"))
        self.assertIn("verification_containment_unavailable", proof["detail"])
        self.assertNotIn(self.pool(self.proof), plan.commands)
        self.assertIn({"module": self.proof, "reason": "contained_verification"},
                      event["deferred_to_deploy_gate"])
        self.assertIn({"module": "test_brain_browser_native", "reason": "browser_proof"},
                      event["deferred_to_deploy_gate"])

    def test_mixed_fallback_passes_without_inventing_a_proof_verdict(self):
        plan = self.fallback_plan()
        execution, calls = self.execute(plan, "linux")
        self.assertTrue(execution.ok, execution.blocked)
        self.assertEqual(tuple(calls), plan.commands_on("linux"))
        self.assertIn(self.pool(self.ordinary), calls)
        self.assertIn(self.pool("test_unregistered.Case"), calls)
        self.assertNotIn(self.pool(self.proof), calls)
        evidence = execution.event["gate_fallback"]
        self.assertTrue(evidence["complete"] and evidence["passed"])
        row = next(row for row in evidence["results"] if row.get("check") == self.proof)
        self.assertEqual(row, {"label": f"pool:{self.proof}", "status": "deferred",
                               **evidence["deferred"][0]})
        self.assertNotIn("exit_code", row)
        self.assertNotIn("executed_on", row)

    def test_deferral_never_hides_other_failures_timeouts_or_missing_results(self):
        plan = self.fallback_plan()
        for command in (self.pool(self.ordinary), self.pool("test_unregistered.Case"), self.authored[0]):
            for outcome in ((1, False), (0, True)):
                with self.subTest(command=command, outcome=outcome):
                    execution, _ = self.execute(plan, "linux", {command: outcome})
                    self.assertFalse(execution.ok)
                    evidence = execution.event["gate_fallback"]
                    self.assertIn(self.proof, evidence["selection"]["checks"])
                    self.assertEqual(evidence["results"][-1]["status"], "deferred")
                    self.assertEqual(evidence["passed"], command == self.authored[0])
        rows, complete, passed = test_impact_mod._gate_fallback_results(plan.gate_fallback, [], "linux")
        self.assertFalse(complete or passed)
        self.assertEqual(rows[-1]["status"], "deferred")

    def test_capable_host_keeps_execution_eligible_and_proof_failure_fails(self):
        plan = self.fallback_plan(contains=True)
        self.assertEqual(plan.gate_fallback.deferred, ())
        self.assertIn(self.pool(self.proof), plan.commands_on("macos"))
        execution, calls = self.execute(plan, "macos", {self.pool(self.proof): (1, False)})
        self.assertIn(self.pool(self.proof), calls)
        self.assertFalse(execution.ok)
        self.assertIn(f"pool:{self.proof} failed", execution.blocked)

    def test_inventory_defers_only_containment_proofs_and_preserves_browser_scripts(self):
        from agentos.proof_stages import BROWSER_PROOF_CHECKS, CONTAINED_VERIFICATION_CHECKS
        selection = sorted(CONTAINED_VERIFICATION_CHECKS) + list(BROWSER_PROOF_CHECKS) + [self.ordinary]
        for contains in (False, True):
            with self.subTest(contains=contains):
                plan = self.fallback_plan(contains=contains, checks=selection)
                deferred = {item.check for item in plan.gate_fallback.deferred}
                self.assertEqual(deferred, set() if contains else CONTAINED_VERIFICATION_CHECKS)
                self.assertEqual(plan.gate_fallback.selected_checks, tuple(selection))
                for name in BROWSER_PROOF_CHECKS + (self.ordinary,):
                    self.assertIn(self.pool(name), plan.commands)

    def test_only_deferred_proofs_still_run_and_respect_authored_checks(self):
        plan = self.fallback_plan(checks=[self.proof])
        self.assertEqual(plan.gate_fallback.shards, ())
        for code in (0, 1):
            execution, calls = self.execute(plan, "linux", {self.authored[0]: (code, False)})
            self.assertEqual(tuple(calls), self.authored)
            self.assertEqual(execution.ok, code == 0)
            self.assertTrue(execution.event["gate_fallback"]["passed"])


class DeclaredDuplicateFallbackTest(unittest.TestCase):
    """A Linux shard leaves out a module an authored command already runs whole.

    Shaped on Build 01M85CJ30S (2026-11-24): 33 authored unittest commands
    named modules that fallback shards also ran, 1,055 s of 5,020 s.
    """

    execute = ReferenceFanoutGateFallbackTest.execute
    declared = (
        ("python3", "-m", "unittest", "tests.test_policy", "-v"),
        ("git", "diff", "--check"),
        ("python3", "-m", "unittest", "tests.test_acp_engine"),
        ("python3", "-m", "unittest", "tests.test_brain_autopilot"),
        ("python3", "-m", "unittest", "tests.test_planning_jobs"),
        ("python3", "-m", "agentos.invariants", "--help"),
        ("python3", "-m", "unittest", "tests.test_brain_maintenance_native", "-v"),
        ("python3", "-m", "unittest", "tests.test_cooccurrence_recovery_native"),
        # Each of these runs less than the whole module, so the shard keeps it.
        ("python3", "-m", "unittest", "tests.test_release_gate.ReleaseGateTest"),
        ("python3", "-O", "-m", "unittest", "tests.test_builds_api"),
        ("python3", "-m", "unittest", "-k", "fast", "tests.test_continuous_deploy"),
        # A macOS parity group keeps its checks.
        ("python3", "-m", "unittest", "tests.test_sandbox"),
    )
    placed = [(1, "macos", ("test_sandbox",)),
              (2, "linux", ("test_brain_planning_native",)),
              (5, "linux", ("test_brain_maintenance_native", "test_continuous_deploy", "test_release_gate")),
              (6, "linux", ("test_planning_jobs", "test_builds_api")),
              (9, "linux", ("test_brain_autopilot", "test_acp_engine")),
              (10, "linux", ("test_cooccurrence_recovery_native",))]
    covered = {"test_acp_engine": ("linux:9", 2), "test_brain_autopilot": ("linux:9", 3),
               "test_planning_jobs": ("linux:6", 4), "test_brain_maintenance_native": ("linux:5", 6),
               "test_cooccurrence_recovery_native": ("linux:10", 7)}

    def fallback_plan(self, declared):
        from agentos import proof_stages
        from agentos.runner import fly_gate
        modules = [name for _, _, names in self.placed for name in names]
        fanout = test_impact_mod.ReferenceFanoutError(
            {name: ("ship",) for name in modules}, {"ship": {("agentos/hub.py", "ship")}})
        with mock.patch.object(proof_stages, "host_contains_verification", return_value=True), \
                mock.patch.object(test_impact_mod, "_gate_lanes", return_value=([modules], {})), \
                mock.patch.object(test_impact_mod, "_show", return_value=""), \
                mock.patch.object(fly_gate, "placement", return_value=self.placed):
            fallback, deferred = test_impact_mod._gate_fallback(
                Path("/repo"), "base", "head", fanout, declared=declared,
                scope={"kind": "focused", "reason": "fixture", "modules": modules})
        return test_impact_mod.TestImpactPlan(
            source_paths=(), changed_symbols=(), selected=(), covered=(), additions=(),
            deferred_modules=deferred, declared_commands=tuple(declared), gate_fallback=fallback)

    def test_duplicate_shard_runs_are_left_out_and_attributed(self):
        before = self.fallback_plan(())
        plan = self.fallback_plan(self.declared)

        self.assertEqual(len(before.gate_fallback.shards), 6)
        # Every authored command stays, first and in order.
        self.assertEqual(plan.commands[:len(self.declared)], self.declared)
        self.assertEqual([(item.label, item.checks) for item in plan.gate_fallback.shards], [
            ("macos:1", ("test_sandbox",)), ("linux:2", ("test_brain_planning_native",)),
            ("linux:5", ("test_continuous_deploy", "test_release_gate")),
            ("linux:6", ("test_builds_api",))])
        self.assertEqual(len(plan.commands), len(self.declared) + 4)
        self.assertEqual(len(plan.commands), len(self.declared) + len(before.commands) - 2)
        self.assertEqual({item.check: (item.shard, item.command_index)
                          for item in plan.gate_fallback.declared_cover}, self.covered)
        cover = plan.to_event()["gate_fallback"]["declared_cover"]
        self.assertIn({"label": "declared:test_planning_jobs", "check": "test_planning_jobs",
                       "checks": ["test_planning_jobs"], "shard": "linux:6", "command_index": 4,
                       "command": list(self.declared[4])}, cover)
        # Selection and deferrals are unchanged; nothing moved to the deploy gate.
        self.assertEqual(plan.gate_fallback.selected_checks, before.gate_fallback.selected_checks)
        self.assertEqual(plan.deferred_modules, before.deferred_modules)
        # Each Linux-placed module now runs exactly once.
        whole = test_impact_mod._declared_whole_modules(self.declared)
        for _, platform, modules in self.placed:
            for name in modules if platform == "linux" else ():
                runs = (name in whole) + sum(name in shard.checks for shard in plan.gate_fallback.shards)
                self.assertEqual(runs, 1, name)

    def test_partial_or_altered_authored_commands_do_not_cover(self):
        whole = test_impact_mod._declared_whole_modules(self.declared)
        for name in ("test_release_gate", "test_builds_api", "test_continuous_deploy"):
            self.assertNotIn(name, whole)
        self.assertEqual(test_impact_mod._declared_whole_modules([
            ("python3", "-m", "unittest", "discover", "-s", "tests"),
            ("python3", "-m", "pytest", "tests/test_acp_engine.py"),
            ("python3", "tools/run.py", "-m", "unittest", "tests.test_acp_engine"),
            ("env", "X=1", "python3", "-m", "unittest", "tests.test_acp_engine"),
            ("python3", "-m", "unittest")]), {})
        self.assertEqual(test_impact_mod._declared_whole_modules([
            ("python3", "-B", "-m", "unittest", "-v", "tests.test_a", "tests.test_b"),
            ("uv", "run", "python", "-m", "unittest", "tests.test_c"),
            ("python3", "-m", "unittest", "tests.test_a")]), {"test_a": 0, "test_b": 0, "test_c": 1})

    def test_a_failed_timed_out_or_missing_authored_result_never_covers(self):
        from agentos import verdict_reuse
        plan = self.fallback_plan(self.declared)
        for outcome in ((1, False), (0, True)):
            with self.subTest(outcome=outcome):
                execution, calls = self.execute(plan, "linux", {self.declared[4]: outcome})
                self.assertIn(self.declared[4], calls)
                self.assertFalse(execution.ok)
                event = execution.event["gate_fallback"]
                self.assertFalse(event["passed"])
                row = next(row for row in event["results"] if row["label"] == "declared:test_planning_jobs")
                self.assertEqual((row["status"], row["shard"]), ("failed", "linux:6"))
                self.assertIn("declared:test_planning_jobs failed", execution.blocked)
                self.assertNotIn("test_planning_jobs", verdict_reuse.covered_checks(execution.event))
        shards_green = [{"exit_code": 0} for _ in plan.gate_fallback.shards]
        for declared_observations in ([], [{"exit_code": 0}] * 5):
            with self.subTest(observed=len(declared_observations)):
                rows, complete, passed = test_impact_mod._gate_fallback_results(
                    plan.gate_fallback, shards_green, "macos", declared_observations)
                self.assertFalse(complete or passed)
                missing = {row["label"] for row in rows if row["status"] == "not_run"}
                self.assertIn("declared:test_brain_maintenance_native", missing)
                self.assertEqual("declared:test_planning_jobs" in missing, not declared_observations)

    def test_a_passed_verification_is_reused_and_review_needs_the_same_commands(self):
        from agentos import service as service_mod, verdict_reuse
        from agentos.runner import fly_gate
        plan = self.fallback_plan(self.declared)
        with mock.patch.object(fly_gate, "MACOS_RESULTS_ADVISORY", True):
            execution, calls = self.execute(plan, "linux")

        self.assertTrue(execution.ok, execution.blocked)
        self.assertEqual(tuple(calls), plan.commands_on("linux"))
        self.assertNotIn(plan.gate_fallback.shards[0].command, calls)
        covered = verdict_reuse.covered_checks(execution.event)
        linux = {name for _, platform, names in self.placed if platform == "linux" for name in names}
        self.assertEqual(covered, linux)
        decision = verdict_reuse.decide(
            candidate="c", candidate_tree="t", verified={"head_commit": "c", "base_commit": "b",
                                                          "covered": sorted(covered)},
            verified_tree="t", current_base="b", change_checks=sorted(linux | {"test_sandbox"}),
            base_checks=[])
        self.assertEqual(decision["run"], ["test_sandbox"])
        manifest = SimpleNamespace(base_commit="base", head_commit="head", entries=())
        with mock.patch.object(service_mod, "plan_test_impact", return_value=plan), \
                mock.patch.object(service_mod.manifest_mod, "generate_manifest", return_value=manifest), \
                mock.patch.object(service_mod, "_verification_platform", return_value="linux"):
            review = MissionService._narrowed_verification_commands(
                None, SimpleNamespace(worktree_path="/repo", base_commit="base"), "head", self.declared)
        self.assertEqual([tuple(command) for command in review], calls)


class VerificationBudgetTest(unittest.TestCase):
    """The receipt records the mission's limits.timeout_seconds, not 600."""

    def execute(self, payload):
        calls = []

        class Runner:
            def run(self, **kwargs):
                calls.append(kwargs)
                return SimpleNamespace(to_dict=lambda: {"exit_code": 0, "timed_out": False})

        plan = test_impact_mod.TestImpactPlan(
            source_paths=(), changed_symbols=(), selected=(), covered=(), additions=(),
            deferred_modules=(), declared_commands=(("/usr/bin/true",),))
        manifest = SimpleNamespace(base_commit="base", head_commit="head", entries=(), digest="digest")
        with mock.patch.object(test_impact_mod, "plan_test_impact", return_value=plan):
            execution = test_impact_mod.execute_impacted_verification(
                Runner(), repository="/repo", changed_manifest=manifest,
                manifest_payload={}, payload=payload)
        self.assertTrue(execution.ok)
        return [call["timeout_seconds"] for call in calls]

    def test_each_command_receives_the_mission_budget(self):
        self.assertEqual(self.execute({"verification_commands": [["/usr/bin/true"]],
                                       "limits": {"timeout_seconds": 5400}}), [5400.0])
        self.assertEqual(self.execute({"verification_commands": [["/usr/bin/true"]]}), [3600.0])

    def test_receipts_from_before_the_budget_was_passed_stay_reusable(self):
        mission = {"limits": {"timeout_seconds": 5400}}
        legacy = {"binding": {"timeout_seconds": 600.0}}
        current = {"binding": {"timeout_seconds": 5400.0}}
        self.assertEqual(test_impact_mod.receipt_timeout_seconds(legacy, mission), 600.0)
        self.assertEqual(test_impact_mod.receipt_timeout_seconds(current, mission), 5400.0)
        self.assertEqual(test_impact_mod.receipt_timeout_seconds({}, mission), 5400.0)
        self.assertEqual(test_impact_mod.receipt_timeout_seconds({}, {}), 3600.0)
        self.assertEqual(test_impact_mod.receipt_timeout_seconds(
            {"binding": {"timeout_seconds": 1.0}}, mission), 5400.0)


if __name__ == "__main__":
    unittest.main()


def test_impact_mod_root():
    return Path(__file__).resolve().parents[1]


class HermeticMarkerScanReleaseSelectionTest(unittest.TestCase):
    """A changed hermetic test module selects the marker scan, nothing more."""

    def plan(self, changed, *, hermetic=("test_sealed",), require_focused=True):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            stubs = {path.stem for path in (test_impact_mod_root() / "tests").glob("test_*.py")}
            for name in stubs | {"test_sealed", "test_leaky"}:
                (root / "tests" / f"{name}.py").write_text("import unittest\n")
            (root / "tests" / "gate_manifest.json").write_text(json.dumps({
                "canonical_lanes": [["test_sealed", "test_leaky", "test_test_impact"]],
                "hermetic_modules": list(hermetic)}))
            (root / "README.md").write_text("disposable\n")
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "add", "-A"], cwd=root, check=True)
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                            "commit", "-qm", "seed"], cwd=root, check=True)
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True,
                                  capture_output=True, text=True).stdout.strip()
            manifest = SimpleNamespace(
                entries=[path if isinstance(path, dict) else
                         {"old_path": path, "new_path": path, "change_kind": "modified"}
                         for path in changed], digest="fixture-manifest")
            real_map = test_impact_mod.load_architecture_module_map(test_impact_mod_root())
            with mock.patch.object(test_impact_mod, "generate_manifest", return_value=manifest), \
                    mock.patch.object(test_impact_mod, "load_architecture_module_map",
                                      return_value=real_map):
                scope = test_impact_mod.plan_release_impact(root, head, head)
        if require_focused:
            self.assertEqual(scope.get("kind"), "focused", scope)
        return scope.get("modules", [])

    WIDE = set(test_impact_mod.RELEASE_WIDE_MODULES)

    def test_hermetic_change_adds_only_the_marker_scan(self):
        self.assertEqual(set(self.plan(["tests/test_sealed.py"], hermetic=())),
                         self.WIDE | {"test_sealed", "test_test_liveness"})
        self.assertEqual(set(self.plan(["tests/test_sealed.py"])),
                         self.WIDE | {"test_sealed", "test_test_liveness", "test_test_impact"})

    def test_non_hermetic_change_adds_nothing(self):
        self.assertEqual(set(self.plan(["tests/test_leaky.py"])),
                         self.WIDE | {"test_leaky", "test_test_liveness"})

    def test_unrelated_change_adds_nothing(self):
        self.assertEqual(set(self.plan(["README.md"])),
                         self.WIDE | {"test_invariants", "test_repository_observation"})

    def test_scanner_already_selected_is_selected_once(self):
        changed = ["tests/test_sealed.py", "tests/test_test_impact.py"]
        without = self.plan(changed, hermetic=())
        modules = self.plan(changed, hermetic=("test_sealed", "test_test_impact"))
        self.assertEqual(modules.count("test_test_impact"), 1)
        self.assertEqual(modules, without)

    def test_a_tool_deleted_with_its_only_suite_needs_no_proof(self):
        # PR 1716: the merge gate blocked the delete of tools/epoch.py as unproven.
        deleted = [{"old_path": "tools/retired_fixture.py", "new_path": None, "change_kind": "deleted"},
                   {"old_path": "tests/test_retired_fixture.py", "new_path": None, "change_kind": "deleted"}]
        declared = {"tools/retired_fixture.py": ("test_retired_fixture",)}
        for support in ({}, declared):
            with self.subTest(declared=bool(support)), \
                    mock.patch.object(test_impact_mod, "merged_support_checks", return_value=support):
                self.assertNotIn("test_retired_fixture", self.plan(deleted))

    def test_a_deleted_tool_keeps_a_check_that_still_exists(self):
        deleted = [{"old_path": "tools/retired_fixture.py", "new_path": None, "change_kind": "deleted"}]
        with mock.patch.object(test_impact_mod, "merged_support_checks",
                               return_value={"tools/retired_fixture.py": ("test_leaky",)}):
            self.assertIn("test_leaky", self.plan(deleted))

    def test_an_edited_tool_without_a_check_stays_blocked(self):
        with mock.patch.object(test_impact_mod, "merged_support_checks", return_value={}), \
                self.assertRaises(AssertionError) as caught:
            self.plan(["tools/retired_fixture.py"])
        self.assertIn("focused_proof_missing", str(caught.exception))

    def test_corpus_documents_add_only_corpus_check(self):
        # Build paths so the artifact-reference scan does not select this test.
        for name in ("impact-selection-source.md", "research/nested/source.md"):
            path = "/".join(("corpus", name))
            with self.subTest(path=path):
                self.assertEqual(set(self.plan([path])), self.WIDE | {"test_corpus"})

    def test_corpus_document_additions_deletions_and_renames(self):
        for old, new, kind in (
                (None, "/".join(('corpus', 'new.md')), "added"),
                ("/".join(('corpus', 'deleted.md')), None, "deleted"),
                ("/".join(('corpus', 'old.md')), "/".join(('corpus', 'new.md')), "renamed"),
                ("/".join(('corpus', 'old.md')), "/".join(('docs', 'moved.md')), "renamed"),
                ("/".join(('docs', 'old.md')), "/".join(('corpus', 'moved.md')), "renamed"),
                ("/".join(('corpus', 'old.md')), "/".join(('corpus', 'new.txt')), "renamed"),
                ("/".join(('corpus', 'old.txt')), "/".join(('corpus', 'new.md')), "renamed")):
            with self.subTest(old=old, new=new, kind=kind):
                self.assertEqual(set(self.plan([
                    {"old_path": old, "new_path": new, "change_kind": kind}])),
                    self.WIDE | {"test_corpus"})

    def test_docs_and_claude_skill_documents_add_corpus_check(self):
        for parts in (("docs", "impact-selection-example.md"),
                      ("docs", "nested", "example.md"),
                      (".claude", "skills", "example", "SKILL.md")):
            path = "/".join(parts)
            with self.subTest(path=path):
                self.assertEqual(set(self.plan([path])), self.WIDE | {"test_corpus"})

    def test_docs_and_claude_skill_additions_deletions_and_renames(self):
        doc = "/".join(("docs", "impact-selection-example.md"))
        skill = "/".join((".claude", "skills", "example", "SKILL.md"))
        for old, new, kind in (
                (None, doc, "added"), (doc, None, "deleted"),
                (None, skill, "added"), (skill, None, "deleted"),
                (doc, "/".join(("docs", "impact-selection-example.txt")), "renamed"),
                ("/".join(("docs", "impact-selection-example.txt")), skill, "renamed")):
            with self.subTest(old=old, new=new, kind=kind):
                self.assertEqual(set(self.plan([
                    {"old_path": old, "new_path": new, "change_kind": kind}])),
                    self.WIDE | {"test_corpus"})

    def test_runbook_document_adds_runbook_and_corpus_checks(self):
        path = "/".join(("docs", "runbooks", "example.md"))
        self.assertEqual(set(self.plan([path])),
                         self.WIDE | {"test_runbooks", "test_corpus"})

    def test_non_corpus_documents_and_ignored_files_add_nothing(self):
        for parts in (("docs", "example.txt"), ("docs", "example.MD"),
                      (".agents", "skills", "example", "SKILL.md"),
                      ("corpus", "example.txt"), ("corpus", "example.MD"),
                      ("corpus", "image.png")):
            path = "/".join(parts)
            with self.subTest(path=path):
                self.assertEqual(set(self.plan([path])), self.WIDE)
        for path in ("README.md", "AGENTS.md", "/".join((".claude", "settings.json"))):
            with self.subTest(path=path):
                self.assertNotIn("test_corpus", self.plan([path], require_focused=False))

    def test_corpus_document_preserves_ordinary_change_selection(self):
        self.assertEqual(set(self.plan(["/".join(('corpus', 'new.md')), "tests/test_leaky.py"])),
                         self.WIDE | {"test_corpus", "test_leaky", "test_test_liveness"})


class DirectImportOverflowSelectionTest(unittest.TestCase):
    """A widely imported module still selects a bounded, named set of importers."""

    PATH = "agentos/changed.py"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "candidate"
        self.driver = Path(directory.name) / "driver"
        for root in (self.root, self.driver):
            (root / "agentos").mkdir(parents=True)
            (root / "tests").mkdir()
            (root / "agentos" / "__init__.py").write_text("")
            (root / "agentos" / "changed.py").write_text("")
        (self.driver / test_impact_mod.GATE_MANIFEST).write_text(
            json.dumps({"disposable_command_proofs": []}))
        for module in (*test_impact_mod.RELEASE_WIDE_MODULES, "test_existing"):
            (self.root / "tests" / f"{module}.py").write_text("")

    def importers(self, names, source="from agentos import changed\n"):
        names = list(names)
        for name in names:
            (self.driver / "tests" / f"{name}.py").write_text(source)
            (self.root / "tests" / f"{name}.py").write_text("")
        return names

    def plan(self):
        manifest = SimpleNamespace(
            entries=[{"old_path": self.PATH, "new_path": self.PATH, "change_kind": "modified"}],
            digest="fixture-manifest")
        mapping = {"modules": [{"path": self.PATH, "focused_test_modules": ["test_existing"]}]}
        with mock.patch("agentos.release_checks.DRIVER_ROOT", self.driver), \
                mock.patch.object(test_impact_mod, "generate_manifest", return_value=manifest), \
                mock.patch.object(test_impact_mod, "load_architecture_module_map", return_value=mapping), \
                mock.patch.object(test_impact_mod, "merged_support_checks", return_value={}), \
                mock.patch.object(test_impact_mod, "file_obligations", return_value=set()):
            scope = test_impact_mod.plan_release_impact(self.root, "base", "candidate")
        self.assertEqual(scope["kind"], "focused", scope)
        return scope

    def expected(self, *importers):
        return sorted({*test_impact_mod.RELEASE_WIDE_MODULES, "test_existing", *importers})

    def test_sixteen_or_fewer_importers_keep_prior_selection_and_empty_overflow(self):
        scope = self.plan()
        self.assertEqual(scope["modules"], self.expected())
        self.assertEqual(scope["direct_import_overflow"], {})
        readers = self.importers(f"test_reader_{number:02}" for number in range(16))
        scope = self.plan()
        self.assertEqual(scope["modules"], self.expected(*readers))
        self.assertEqual(scope["direct_import_overflow"], {})

    def test_seventeen_to_thirty_two_importers_are_all_selected(self):
        lazy = self.importers(["test_lazy_reader"], "def check():\n    import agentos.changed\n")
        readers = self.importers(f"test_reader_{number:02}" for number in range(16))
        scope = self.plan()
        self.assertIn("test_lazy_reader", scope["modules"])
        self.assertEqual(scope["modules"], self.expected(*lazy, *readers))
        self.assertEqual(scope["direct_import_overflow"],
                         {self.PATH: {"importers": 17, "omitted": []}})
        readers += self.importers(f"test_reader_{number:02}" for number in range(16, 31))
        scope = self.plan()
        self.assertEqual(scope["modules"], self.expected(*lazy, *readers))
        self.assertEqual(scope["direct_import_overflow"],
                         {self.PATH: {"importers": 32, "omitted": []}})

    def test_more_than_thirty_two_importers_selects_first_sorted_and_names_the_rest(self):
        readers = self.importers(f"test_reader_{number:02}" for number in reversed(range(40)))
        ordered = sorted(readers)
        scope = self.plan()
        self.assertEqual(test_impact_mod.MAX_OVERFLOW_IMPORTERS, 32)
        self.assertEqual(scope["modules"], self.expected(*ordered[:32]))
        self.assertEqual(scope["direct_import_overflow"],
                         {self.PATH: {"importers": 40, "omitted": ordered[32:]}})
        self.assertEqual(ordered[32:], [f"test_reader_{number}" for number in range(32, 40)])
        self.assertFalse(set(ordered[32:]) & set(scope["modules"]))


class SharedFocusedProofCalculationTest(unittest.TestCase):
    """Planning readiness and the merge gate reach one verdict per added file."""

    AGREEING = (
        "tools/new_tool.py",  # nothing names it
        "apps/ios/AgentOS/Models/NewModel.swift",  # nothing names it
        "tools/declared_tool.py",  # the candidate's own SUPPORT_CHECKS entry
        "apps/ios/AgentOS/Models/Named.swift",  # a test names the file
        "apps/ios/AgentOS/conventional_asset.json",  # tests/test_conventional_asset.py
        "tools/conventional_tool.py",  # a same-named test never covers a tool
        "apps/ios/AgentOSUITests/NewFlowUITests.swift",  # UI tests run under the iOS suites
        "tools/slopcheck_new_rule.json",  # the structure ratchet reads it
        "docs/guide.txt",  # prose needs no focused proof
    )
    UNCOVERED = ["tools/new_tool.py", "apps/ios/AgentOS/Models/NewModel.swift",
                 "tools/conventional_tool.py"]

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "agentos").mkdir()
        (self.root / "tests").mkdir()
        # Read with ast, never executed; the agentos/ entry is not the candidate's to declare.
        (self.root / "agentos" / "release_checks.py").write_text(
            "raise SystemExit('candidate code must not run')\n"
            "SUPPORT_CHECKS = {'tools/declared_tool.py': ('test_declared_tool',),\n"
            "                  'agentos/sneaky.py': ('test_declared_tool',)}\n")
        self.mapping = {"modules": [{"path": "agentos/mapped.py", "focused_test_modules": ["test_mapped"]}]}
        (self.root / "agentos" / "architecture_modules.json").write_text(json.dumps(self.mapping))
        for module in (*test_impact_mod.RELEASE_WIDE_MODULES, "test_declared_tool", "test_conventional_asset",
                       "test_conventional_tool", "test_ios_theme", "test_ios_contract", "test_mapped"):
            (self.root / "tests" / f"{module}.py").write_text("import unittest\n")
        (self.root / "tests" / "test_named_asset.py").write_text(
            "MODEL = 'apps/ios/AgentOS/Models/Named.swift'\n")

    def gate_missing(self, paths):
        manifest = SimpleNamespace(
            entries=[{"old_path": None, "new_path": path, "change_kind": "added"} for path in paths],
            digest="fixture-manifest")
        with mock.patch("agentos.release_checks.DRIVER_ROOT", self.root), \
                mock.patch.object(test_impact_mod, "generate_manifest", return_value=manifest), \
                mock.patch.object(test_impact_mod, "load_architecture_module_map", return_value=self.mapping):
            scope = test_impact_mod.plan_release_impact(self.root, "base", "candidate")
        self.assertIn(scope["kind"], ("focused", "blocked"), scope)
        return sorted(path for path in scope.get("missing", []) if not path.startswith("missing check:"))

    def test_readiness_and_the_merge_gate_agree_path_by_path(self):
        self.assertEqual(sorted(test_impact_mod.undeclared_added_paths(self.root, self.AGREEING)),
                         sorted(self.UNCOVERED))
        self.assertEqual(self.gate_missing(self.AGREEING), sorted(self.UNCOVERED))
        for path in self.AGREEING:
            with self.subTest(path=path):
                self.assertEqual(test_impact_mod.undeclared_added_paths(self.root, [path]),
                                 self.gate_missing([path]))

    def test_both_callers_consume_the_shared_calculation(self):
        shared = test_impact_mod.focused_path_checks
        for call in (lambda: test_impact_mod.undeclared_added_paths(self.root, ["tools/new_tool.py"]),
                     lambda: self.gate_missing(["tools/new_tool.py"])):
            with self.subTest(call=call), mock.patch.object(
                    test_impact_mod, "focused_path_checks", wraps=shared) as spy:
                call()
                self.assertIn("tools/new_tool.py", [args[2] for args, _ in spy.call_args_list])

    def test_an_agentos_module_stays_with_its_architecture_declaration(self):
        # The candidate's SUPPORT_CHECKS entry for agentos/sneaky.py covers nothing at the gate,
        # and readiness never offers SUPPORT_CHECKS for an agentos/ module.
        self.assertEqual(test_impact_mod.undeclared_added_paths(
            self.root, ["agentos/sneaky.py", "agentos/mapped.py", "agentos/unmapped.py"]), [])
        self.assertIn("agentos/sneaky.py", self.gate_missing(["agentos/sneaky.py"]))
        self.assertNotIn("agentos/mapped.py", self.gate_missing(["agentos/mapped.py"]))
        self.assertFalse(test_impact_mod.support_declaration_eligible("agentos/sneaky.py"))
        self.assertNotIn("agentos/sneaky.py", test_impact_mod.merged_support_checks(self.root))

    def test_protected_and_test_paths_are_left_to_the_gate(self):
        self.assertFalse(test_impact_mod.support_declaration_eligible("tools/release_gate.py"))
        self.assertEqual(test_impact_mod.undeclared_added_paths(
            self.root, ["tools/release_gate.py", "tests/fixtures/new.json", "tests/test_new.py"]), [])

    def test_special_path_exemptions_are_shared(self):
        for path, reason in (("tests/test_new.py", "test_module"), ("docs/guide.txt", "prose"),
                             ("corpus/notes.md", "prose"), ("agentos/web/app.js", "web_asset"),
                             ("tools/new_tool.py", None), ("apps/ios/AgentOS/Models/New.swift", None)):
            with self.subTest(path=path):
                self.assertEqual(test_impact_mod.focused_proof_exemption(self.root, path), reason)
        self.assertIsNone(test_impact_mod.focused_proof_exemption(self.root, "docs/runbooks/run.sh"))
        (self.root / "tests" / "test_runbooks.py").write_text("import unittest\n")
        self.assertEqual(test_impact_mod.focused_proof_exemption(self.root, "docs/runbooks/run.sh"), "runbook")


class FileReferenceCacheTest(unittest.TestCase):
    def test_unchanged_content_is_parsed_once_and_changed_content_is_read_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test_cached_fixture.py"
            path.write_text("import json\nNAME = 'tools/first.py'\n")
            real = test_impact_mod._source_references
            with mock.patch.object(test_impact_mod, "_FILE_REFERENCES", {}), \
                    mock.patch.object(test_impact_mod, "_source_references", side_effect=real) as parse:
                first = test_impact_mod._file_references(path)
                first.add("caller mutation")
                self.assertEqual(test_impact_mod._file_references(path),
                                 {"import:json", "tools/first.py"})
                self.assertEqual(parse.call_count, 1)
                path.write_text("from os import path\nNAME = 'tools/second.py'\n")
                self.assertEqual(test_impact_mod._file_references(path),
                                 {"import:os.path", "tools/second.py"})
                self.assertEqual(parse.call_count, 2)


class RegistryCitationImpactTest(unittest.TestCase):
    """The rule, invariant and feature registries resolve the tests they cite
    by file and name; a change that renames or removes one fails the
    registry's own check, so verification and release must select it."""

    CHECKS = ("test_rule_registry", "test_invariants", "test_feature_registry")
    NEVER_IMPORTED = "raise RuntimeError('registries are read as data, never imported')\n"
    RULES = ("RULES = (\n"
             "    Rule(id='RULE-001', tests=('tests/test_cited.py::CitedTest.test_rule',)),\n"
             "    Rule(id='RULE-002', false_positive_tests=(\n"
             "        'tests/test_cited.py::CitedTest.test_rule_passes',)),\n"
             ")\n")
    INVARIANTS = ("INVARIANTS: tuple = (\n"
                  "    Invariant(id='INV-001',\n"
                  "              positive_tests=('tests/test_cited.py::CitedTest.test_invariant',),\n"
                  "              negative_tests=('tests/test_cited.py::CitedTest.test_inherited',)),\n"
                  ")\n")
    FEATURES = "FEATURES = (Feature(id='FEAT-001', tests=('test_featured',)),)\n"
    CITED = ("import unittest\n\n\n"
             "class BaseCase:\n"
             "    def test_inherited(self):\n        self.assertTrue(True)\n\n\n"
             "class CitedTest(BaseCase, unittest.TestCase):\n"
             "    def test_rule(self):\n        self.assertTrue(True)\n\n"
             "    def test_rule_passes(self):\n        self.assertTrue(True)\n\n"
             "    def test_invariant(self):\n        self.assertTrue(True)\n\n"
             "    def test_uncited(self):\n        self.assertTrue(True)\n")
    # Same class and test names as the cited file: a different test.
    OTHER = CITED.replace("BaseCase", "OtherBase")
    FEATURED = ("import unittest\n\n\n"
                "class FeaturedTest(unittest.TestCase):\n"
                "    def test_feature(self):\n        self.assertTrue(True)\n")
    UNCITED = FEATURED.replace("FeaturedTest", "UncitedTest")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Impact Test")
        self.git("config", "user.email", "impact@example.invalid")
        modules = [*self.CHECKS, "test_cited", "test_other", "test_featured", "test_uncited"]
        self.write("tools/test_gate.py", "# stub gate script for test_impact fixtures\n")
        self.write("tests/gate_manifest.json", json.dumps({
            "canonical_lanes": [modules], "hermetic_modules": modules}))
        for module in self.CHECKS:
            self.write(f"tests/{module}.py", "import unittest\n")
        self.write("agentos/rule_registry.py", self.NEVER_IMPORTED + self.RULES)
        self.write("agentos/invariants.py", self.NEVER_IMPORTED + self.INVARIANTS)
        self.write("agentos/feature_registry.py", self.NEVER_IMPORTED + self.FEATURES)
        for path, text in (("tests/test_cited.py", self.CITED), ("tests/test_other.py", self.OTHER),
                           ("tests/test_featured.py", self.FEATURED),
                           ("tests/test_uncited.py", self.UNCITED)):
            self.write(path, text)
        self.base = self.commit("seed")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    def write(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def edit(self, path, old, new):
        text = (self.repo / path).read_text(encoding="utf-8")
        self.assertIn(old, text)
        self.write(path, text.replace(old, new))

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def candidate(self, change):
        self.git("reset", "-q", "--hard", self.base)
        change()
        return self.commit("candidate")

    def verification(self, head):
        manifest = generate_manifest(self.repo, self.base, head)
        plan = plan_test_impact(self.repo, self.base, head, manifest.entries, [])
        added = {item.module for item in plan.additions}
        selected = {item.module for item in plan.selected}
        # Registry checks are hermetic and well under the cap: selected means run.
        self.assertEqual(selected & set(self.CHECKS), added & set(self.CHECKS))
        return selected

    def release(self, head):
        # The release plan reads the driver's tests and demands each selected
        # check exist, so every driver test module gets an untracked stub.
        stubs = [path.name for path in (test_impact_mod_root() / "tests").glob("test_*.py")
                 if not (self.repo / "tests" / path.name).exists()]
        with (self.repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as ignored:
            ignored.writelines(f"/tests/{name}\n" for name in stubs)
        for name in stubs:
            (self.repo / "tests" / name).write_text("import unittest\n")
        real_map = test_impact_mod.load_architecture_module_map(test_impact_mod_root())
        with mock.patch.object(test_impact_mod, "load_architecture_module_map", return_value=real_map), \
                mock.patch.object(test_impact_mod, "_with_change_requirements",
                                  side_effect=lambda root, manifest, scope: scope):
            scope = test_impact_mod.plan_release_impact(self.repo, self.base, head)
        self.assertEqual(scope.get("kind"), "focused", scope)
        return set(scope["modules"])

    def assert_selects(self, head, expected):
        for label, modules in (("verification", self.verification(head)),
                               ("release", self.release(head))):
            with self.subTest(impact=label):
                self.assertEqual(modules & set(self.CHECKS), set(expected))

    def test_changing_renaming_or_removing_a_cited_test_selects_its_registry_check(self):
        cited, featured = "tests/test_cited.py", "tests/test_featured.py"
        body = "        self.assertTrue(True)\n"
        cases = (
            ("rule changed", ["test_rule_registry"], lambda: self.edit(
                cited, "def test_rule(self):\n" + body, "def test_rule(self):\n        self.assertFalse(False)\n")),
            ("rule renamed", ["test_rule_registry"], lambda: self.edit(
                cited, "def test_rule(self):", "def test_rule_renamed(self):")),
            ("rule removed", ["test_rule_registry"], lambda: self.edit(
                cited, "    def test_rule(self):\n" + body + "\n", "")),
            ("false-positive test removed", ["test_rule_registry"], lambda: self.edit(
                cited, "    def test_rule_passes(self):\n" + body + "\n", "")),
            ("invariant changed", ["test_invariants"], lambda: self.edit(
                cited, "def test_invariant(self):\n" + body,
                "def test_invariant(self):\n        self.assertFalse(False)\n")),
            ("invariant renamed", ["test_invariants"], lambda: self.edit(
                cited, "def test_invariant(self):", "def test_invariant_renamed(self):")),
            ("inherited invariant removed", ["test_invariants"], lambda: self.edit(
                cited, "    def test_inherited(self):\n" + body, "    pass\n")),
            ("feature changed", ["test_feature_registry"], lambda: self.edit(
                featured, body, "        self.assertFalse(False)\n")),
            ("feature module renamed", ["test_feature_registry"], lambda: self.git(
                "mv", featured, "tests/test_featured_renamed.py")),
            ("feature module removed", ["test_feature_registry"], lambda: self.git("rm", "-q", featured)),
            ("cited module renamed", ["test_rule_registry", "test_invariants"], lambda: self.git(
                "mv", cited, "tests/test_cited_renamed.py")),
            ("cited module removed", ["test_rule_registry", "test_invariants"], lambda: self.git(
                "rm", "-q", cited)),
        )
        for label, expected, change in cases:
            with self.subTest(case=label):
                self.assert_selects(self.candidate(change), expected)

    def test_citation_removed_from_candidate_registry_still_selects_base_obligation(self):
        # The candidate drops the test and its citation together; the base
        # registry's citation still obligates the registry's check.
        body = "        self.assertTrue(True)\n"
        cases = (
            ("test_rule_registry", "agentos/rule_registry.py", self.RULES,
             "    Rule(id='RULE-001', tests=('tests/test_cited.py::CitedTest.test_rule',)),\n",
             lambda: self.edit("tests/test_cited.py", "    def test_rule(self):\n" + body + "\n", "")),
            ("test_invariants", "agentos/invariants.py", self.INVARIANTS,
             "'tests/test_cited.py::CitedTest.test_invariant',", lambda: self.edit(
                 "tests/test_cited.py", "    def test_invariant(self):\n" + body + "\n", "")),
            ("test_feature_registry", "agentos/feature_registry.py", self.FEATURES,
             "'test_featured',", lambda: self.git("rm", "-q", "tests/test_featured.py")),
        )
        for module, registry, text, citation, remove_test in cases:
            with self.subTest(registry=registry):
                def change():
                    remove_test()
                    self.assertIn(citation, text)
                    self.write(registry, self.NEVER_IMPORTED + text.replace(citation, ""))
                head = self.candidate(change)
                self.assertNotIn(citation, self.git("show", f"{head}:{registry}"))
                self.assertIn(module, self.verification(head))
                self.assertIn(module, self.release(head))

    def test_uncited_changes_and_same_named_tests_in_other_files_select_no_registry_check(self):
        body = "        self.assertTrue(True)\n"
        cases = (
            ("same-named test in another file changed", lambda: self.edit(
                "tests/test_other.py", "def test_rule(self):\n" + body,
                "def test_rule(self):\n        self.assertFalse(False)\n")),
            ("same-named test in another file removed", lambda: self.edit(
                "tests/test_other.py", "    def test_invariant(self):\n" + body + "\n", "")),
            ("uncited test in a cited file renamed", lambda: self.edit(
                "tests/test_cited.py", "def test_uncited(self):", "def test_uncited_renamed(self):")),
            ("comment in a cited file", lambda: self.edit(
                "tests/test_cited.py", "import unittest\n", "import unittest  # unchanged tests\n")),
            ("uncited module removed", lambda: self.git("rm", "-q", "tests/test_uncited.py")),
        )
        for label, change in cases:
            with self.subTest(case=label):
                self.assert_selects(self.candidate(change), [])

    def test_identities_are_qualified_by_file_and_test(self):
        rules = test_impact_mod.TEST_CITATION_REGISTRIES[0]
        features = test_impact_mod.TEST_CITATION_REGISTRIES[2]
        citations = {rules: {("tests/test_a.py", "A.test_x")}, features: {("tests/test_b.py", None)}}
        decide = test_impact_mod.citing_registries
        self.assertEqual(decide(citations, [("tests/test_a.py", "A.test_x")]), {rules: {"tests/test_a.py"}})
        self.assertEqual(decide(citations, [("tests/test_b.py", "B.test_y")]), {features: {"tests/test_b.py"}})
        self.assertEqual(decide(citations, [("tests/", None)]),
                         {rules: {"tests/test_a.py"}, features: {"tests/test_b.py"}})
        for changed in ([("tests/test_c.py", "A.test_x")], [("tests/test_a.py", "A.test_y")],
                        [("tests/test_a.py", "B.test_x")], [("tests/test_ab.py", None)],
                        [("agentos/", None)], []):
            with self.subTest(changed=changed):
                self.assertEqual(decide(citations, changed), {})

    def test_registry_sources_are_read_as_declared_fields_only(self):
        rules = test_impact_mod.TEST_CITATION_REGISTRIES[0]
        source = (self.NEVER_IMPORTED + self.RULES
                  + "OTHER = (Rule(id='RULE-X', tests=('tests/test_a.py::A.test_other',)),)\n"
                  + "RULES += (Rule(id='RULE-Y', enforced_by=('tests/test_b.py::B.test_y',)),)\n")
        self.assertEqual(test_impact_mod.registry_test_citations(rules, source), {
            ("tests/test_cited.py", "CitedTest.test_rule"),
            ("tests/test_cited.py", "CitedTest.test_rule_passes")})

    def test_a_repository_without_registries_or_test_changes_reads_nothing(self):
        entries = [{"old_path": "tests/test_cited.py", "new_path": "tests/test_cited.py"}]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(test_impact_mod, "_git", side_effect=AssertionError("no git read")):
            self.assertEqual(test_impact_mod.citation_registry_checks(Path(tmp), "base", "head", entries), {})
            self.assertEqual(test_impact_mod.citation_registry_checks(
                self.repo, "base", "head", [{"old_path": "agentos/x.py", "new_path": "agentos/x.py"}]), {})


class ComponentRegistrySelectionTest(unittest.TestCase):
    """2026-11-20: removing a SQLite branch from agentos/service.py dropped the
    last spelling of an INV-007 code from its named components, and nothing
    selected test_invariants, so main went red."""

    REGISTRY = (
        "from dataclasses import dataclass\n"
        "INVARIANTS = (\n"
        "    Invariant(id='INV-1', codes=('x.done',),\n"
        "              components=('agentos/a.py:A.run', 'agentos/b.py:helper'),\n"
        "              positive_tests=('tests/test_a.py::A.test_x',)),\n"
        ")\n"
        "OTHER = (Invariant(components=('agentos/c.py:C',)),)\n")

    def git(self, root, *args):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    def test_component_paths_are_read_from_the_declared_field_only(self):
        self.assertEqual(test_impact_mod.registry_component_paths(
            self.REGISTRY, "INVARIANTS", "components"), {"agentos/a.py", "agentos/b.py"})

    def test_a_change_to_a_named_component_selects_the_registry_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.git(root, "init", "-q")
            self.git(root, "config", "user.email", "t@example.invalid")
            self.git(root, "config", "user.name", "t")
            (root / "agentos").mkdir()
            (root / "agentos/invariants.py").write_text(self.REGISTRY)
            for name in ("a", "b", "c", "d"):
                (root / f"agentos/{name}.py").write_text("x = 1\n")
            self.git(root, "add", "-A")
            self.git(root, "commit", "-qm", "base")
            base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True,
                                  capture_output=True, text=True).stdout.strip()
            select = test_impact_mod.component_registry_checks
            def entries(*paths):
                return [{"old_path": path, "new_path": path} for path in paths]
            self.assertEqual(select(root, base, base, entries("agentos/a.py")),
                             {"test_invariants": {"agentos/a.py"}})
            self.assertEqual(select(root, base, base, entries("agentos/b.py", "agentos/d.py")),
                             {"test_invariants": {"agentos/b.py"}})
            for paths in (("agentos/c.py",), ("agentos/d.py",), ()):
                with self.subTest(paths=paths):
                    self.assertEqual(select(root, base, base, entries(*paths)), {})


class TestModuleImporterSelectionTest(unittest.TestCase):
    """2026-11-19: a Build removed a class from tests/test_auto_merge.py that
    tests/test_graph_projection.py imported; planning never selected it."""

    def test_a_change_to_a_test_module_selects_the_modules_that_import_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            sources = {
                "test_a": "class Helper:\n    pass\n",
                "test_b": "from tests.test_a import Helper\n",
                "test_c": "from tests import test_a\n",
                "test_d": "import tests.test_a\n",
                "test_e": "NAME = 'tests.test_a is named here, not imported'\n",
            }
            for name, source in sources.items():
                (root / "tests" / f"{name}.py").write_text(source)
            self.assertEqual(test_impact_mod.test_module_importers(root, ["tests/test_a.py"]), {
                "test_b": "tests/test_a.py", "test_c": "tests/test_a.py", "test_d": "tests/test_a.py"})
            self.assertEqual(test_impact_mod.test_module_importers(root, ["tests/test_b.py"]), {})
            self.assertEqual(test_impact_mod.test_module_importers(root, ["agentos/x.py"]), {})


class OneSelectionTest(unittest.TestCase):
    """Verification, the merge gate and the release gate select through one function."""

    ROOT = Path(__file__).resolve().parents[1]

    def setUp(self):
        # The selection rules and the release scope are fixtures, so the commits
        # only need to exist. The gate checks out the candidate without its
        # parent, so both ends are HEAD (HEAD~1 failed every gated landing).
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.ROOT, text=True).strip()
        self.base, self.head = head, head
        self.entries = generate_manifest(self.ROOT, self.base, self.head).entries
        self.rules = test_impact_mod.VerificationRules(
            source_paths=("agentos/verdict_reuse.py",), changed_symbols=("decide",),
            selected={"test_verdict_reuse": test_impact_mod.ImpactedTest(
                "test_verdict_reuse", "tests/test_verdict_reuse.py", ("decide",), ("symbol",))},
            gate_modules=frozenset(), architecture_map=None)

    def stages(self, release_scope):
        from agentos.release_checks import candidate_scope
        import tools.release_gate as release_gate
        with mock.patch.object(test_impact_mod, "verification_rules", return_value=self.rules), \
                mock.patch.object(test_impact_mod, "plan_release_impact", return_value=release_scope), \
                mock.patch.object(release_gate, "host_inapplicable_checks", return_value={}):
            plan = test_impact_mod.plan_test_impact(self.ROOT, self.base, self.head, self.entries, [])
            gate = candidate_scope(self.ROOT, self.base, self.head)
            release = release_gate.release_plan(self.base, self.head)["scope"]
        return {item.module for item in plan.selected}, gate, release

    def test_the_three_stages_select_identically(self):
        release_scope = {"kind": "focused", "reason": "fixture", "base_commit": self.base,
                         "paths": ["agentos/verdict_reuse.py"],
                         "modules": ["test_release_gate", "test_service_loop.ServiceLoopTest.test_wrong_digest_refused",
                                     "tools/postgres_core_proof.py"]}
        verify, gate, release = self.stages(release_scope)
        expected = {"test_verdict_reuse", "test_release_gate",
                    "test_service_loop.ServiceLoopTest.test_wrong_digest_refused", "tools/postgres_core_proof.py"}
        self.assertEqual(verify, expected)
        self.assertEqual(set(gate["modules"]), expected)
        self.assertEqual(set(release["modules"]), expected)
        self.assertEqual(gate["verification_rules"]["added"], {"test_verdict_reuse": ["symbol"]})

    def test_a_blocked_release_plan_blocks_both_gates_alike(self):
        blocked = {"kind": "blocked", "reason": "focused_proof_missing", "missing": ["agentos/x.py"]}
        verify, gate, release = self.stages(blocked)
        self.assertEqual(gate, blocked)
        self.assertEqual(release, blocked)
        # Verification still runs its own rules; the merge gate then refuses the change.
        self.assertEqual(verify, {"test_verdict_reuse"})

    def test_the_shared_selection_skips_a_too_wide_reference_closure(self):
        with mock.patch.object(test_impact_mod, "MAX_CHANGED_SYMBOLS", 1), \
                mock.patch.object(test_impact_mod, "_changed_definitions",
                                  return_value=(["agentos/x.py"], {"a": {"r"}, "b": {"r"}}, {})), \
                mock.patch.object(test_impact_mod, "build_repository_index", return_value={}) as index, \
                mock.patch.object(test_impact_mod, "repository_gates", return_value={}):
            rules = test_impact_mod.verification_rules(self.ROOT, self.base, self.head, [], set(), strict=False)
            self.assertTrue(rules.symbol_cap_exceeded)
            self.assertEqual(index.call_args.kwargs["reference_names"], ())
            with self.assertRaises(TestImpactError):
                test_impact_mod.verification_rules(self.ROOT, self.base, self.head, [], set())
