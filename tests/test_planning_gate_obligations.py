"""Hermetic replays of added-file planning obligations (E19, C06 and E17),
generated-rule documentation and retained-candidate re-plan sizing (WS2 and WS3).

Committed-tree and dependency inventory inspection and the separate change-
requirements advisory are replaced at their boundaries. Readiness, declaration
parsing, focused coverage and lane decisions use disposable files, no processes.
The retained-candidate replays read disposable local Git histories only.
"""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import gate_reissue, git_inspection, spec_gate, test_impact
from agentos.review_threads import REVISION_REQUESTED
from agentos.rule_registry import render_document
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support import git


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ObligationFixture(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.mapping = {"modules": []}
        self.write("agentos/architecture_modules.json", json.dumps(self.mapping))
        self.write(spec_gate.SUPPORT_REGISTRY,
                   "raise RuntimeError('candidate declarations must never execute')\n"
                   "SUPPORT_CHECKS = {}\n")
        self.lanes = [["test_existing"], list(test_impact.RELEASE_WIDE_MODULES)]
        self.manifest()
        for name in {name for lane in self.lanes for name in lane}:
            self.write(f"tests/{name}.py", "VALUE = 1\n")
        self.enterContext(mock.patch("subprocess.run", side_effect=AssertionError(
            "added-file regression must not launch a process")))
        self.enterContext(mock.patch("agentos.runner.executor.git", return_value=b""))

    def write(self, path, content):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def manifest(self):
        self.write(test_impact.GATE_MANIFEST, json.dumps({
            "canonical_lanes": self.lanes, "hermetic_modules": []}))

    def spec(self, paths, **extra):
        return {
            "goal": "Add a mission report", "outcome": "Mission fields are reported.",
            "included_scope": ["Implement the report."],
            "success_criteria": ["The report includes the mission status."],
            "excluded_scope": ["Leave adapter behavior unchanged."],
            "writable_paths": list(paths),
            "verification_commands": [["git", "diff", "--check"]],
            "limits": {"max_files": 8, "max_diff_lines": 400},
            "repository": {"root": str(self.root), "base_commit": ""},
            **extra,
        }


class PlanningGateObligationsTest(ObligationFixture):
    TOOL = "tools/mission_report.py"
    MODEL = "apps/ios/AgentOS/Models/MissionSummary.swift"
    TEST = "tests/test_mission_report.py"
    MODULE = "test_mission_report"

    def gate(self, paths):
        manifest = SimpleNamespace(digest="synthetic-added-files", entries=[
            {"old_path": None, "new_path": path, "change_kind": "added"}
            for path in paths])
        with mock.patch.object(test_impact, "generate_manifest", return_value=manifest), \
                mock.patch.object(test_impact, "load_architecture_module_map", return_value=self.mapping), \
                mock.patch("agentos.release_checks.DRIVER_ROOT", self.root), \
                mock.patch.object(test_impact, "_hermetic_modules", return_value=frozenset()), \
                mock.patch.object(test_impact, "_with_change_requirements",
                                  side_effect=lambda root, manifest, scope: scope):
            return test_impact.plan_release_impact(self.root, "base", "candidate")

    def test_e19_and_c06_receive_the_focused_support_repairs_the_gate_requires(self):
        for case, path, paths in (
                ("E19", self.TOOL, [self.TOOL]),
                ("C06", self.MODEL, ["apps/ios/AgentOS/Models/"])):
            with self.subTest(case=case):
                original = self.spec(paths, included_scope=[f"Add {path}."])
                snapshot = deepcopy(original)
                closed, repairs = spec_gate.close_planning_requirements(original)
                self.assertEqual(original, snapshot)
                self.assertIn(spec_gate.SUPPORT_REGISTRY, closed["writable_paths"])
                self.assertIn(spec_gate.support_declaration_clause(path), closed["included_scope"])
                self.assertEqual([row["support_declarations"] for row in repairs
                                  if row["check"] == "added_file_support"], [[path]])
                scope = self.gate([path])
                self.assertEqual(scope["reason"], "focused_proof_missing", scope)
                self.assertIn(path, scope["missing"])
                self.write(spec_gate.SUPPORT_REGISTRY,
                           f"SUPPORT_CHECKS = {{{path!r}: ('test_existing',)}}\n")
                self.assertEqual(self.gate([path])["kind"], "focused")
                self.assertEqual(test_impact.added_file_obligations(
                    self.root, [path])["support_declarations"], [])

    def test_e17_registers_exactly_once_in_an_existing_lane_even_with_manifest_access(self):
        for access in ([], [test_impact.GATE_MANIFEST], ["tests/"]):
            with self.subTest(access=access):
                closed, repairs = spec_gate.close_planning_requirements(self.spec([self.TEST, *access]))
                self.assertTrue(spec_gate._writable(closed["writable_paths"], test_impact.GATE_MANIFEST))
                clause = spec_gate.LANE_REGISTRATION_CLAUSE + self.MODULE + "."
                self.assertIn(clause, closed["included_scope"])
                self.assertIn(clause, closed["success_criteria"])
                self.assertTrue(spec_gate.harness_clause(clause))
                self.assertIn("exactly once", clause)
                self.assertIn("existing lane", clause)
                self.assertNotIn(spec_gate.SUPPORT_REGISTRY, closed["writable_paths"])
                self.assertEqual([row["modules"] for row in repairs
                                  if row["check"] == "test_lane_registration"], [[self.MODULE]])

    def test_named_new_test_under_a_writable_prefix_receives_registration(self):
        closed, repairs = spec_gate.close_planning_requirements(self.spec(
            ["tests/"], included_scope=[f"Add {self.TEST} to exercise the report."]))
        clause = spec_gate.LANE_REGISTRATION_CLAUSE + self.MODULE + "."
        self.assertIn(clause, closed["included_scope"])
        self.assertEqual([row["modules"] for row in repairs
                          if row["check"] == "test_lane_registration"], [[self.MODULE]])
        again, repairs = spec_gate.close_planning_requirements(closed)
        self.assertEqual(again, closed)
        self.assertEqual(repairs, [])

    def test_repeated_readiness_preserves_fields_without_duplicate_repairs(self):
        original = self.spec([self.TOOL, self.TEST], included_scope=[f"Add {self.MODEL}."],
                             outcome="Report the mission status.")
        original["writable_paths"].append("apps/ios/AgentOS/Models/")
        closed, _ = spec_gate.close_planning_requirements(original)
        again, repairs = spec_gate.close_planning_requirements(closed)
        self.assertEqual(again, closed)
        self.assertEqual(repairs, [])
        for field in ("writable_paths", "included_scope", "success_criteria"):
            self.assertEqual(len(again[field]), len(set(again[field])))
        for field in ("goal", "outcome", "excluded_scope"):
            self.assertEqual(again[field], original[field])

    def test_existing_registration_needs_no_registration_repair(self):
        self.lanes[0].append(self.MODULE)
        self.manifest()
        for path in (self.TEST, "tests/test_existing.py"):
            closed, repairs = spec_gate.close_planning_requirements(self.spec([path]))
            self.assertNotIn(test_impact.GATE_MANIFEST, closed["writable_paths"])
            self.assertFalse(any(row["check"] == "test_lane_registration" for row in repairs))
            self.assertFalse(any(line.startswith(spec_gate.LANE_REGISTRATION_CLAUSE)
                                 for line in closed["included_scope"]))

    def test_readiness_and_release_validation_use_the_shared_decision(self):
        shared = test_impact.added_file_obligations
        for call in (lambda: spec_gate.close_planning_requirements(self.spec([self.TEST])),
                     lambda: spec_gate._test_lanes(self.spec([self.TEST]), str(self.root)),
                     lambda: self.gate([self.TEST])):
            with mock.patch.object(test_impact, "added_file_obligations", wraps=shared) as decision:
                call()
                self.assertTrue(any(self.TEST in args[1] for args, _ in decision.call_args_list))

    def test_missing_and_duplicate_membership_remain_rejected(self):
        self.write(self.TEST, "VALUE = 2\n")
        self.assertEqual(self.gate([self.TEST])["reason"], "test_lane_registration")
        self.assertEqual(spec_gate._test_lanes(self.spec([self.TEST]), str(self.root))["status"], "blocked")
        self.lanes[0].append(self.MODULE)
        self.manifest()
        self.assertEqual(self.gate([self.TEST])["kind"], "focused")
        for lane in (0, 1):
            self.lanes[lane].append(self.MODULE)
            self.manifest()
            with self.assertRaisesRegex(ValueError, "duplicate"):
                test_impact.added_file_obligations(self.root, [self.TEST])
            self.assertEqual(self.gate([self.TEST])["kind"], "blocked")
            self.assertEqual(spec_gate._test_lanes(self.spec([self.TEST]), str(self.root))["severity"], "blocking")
            self.lanes[lane].pop()

    def test_manifest_exclusion_is_respected(self):
        closed, repairs = spec_gate.close_planning_requirements(self.spec(
            [self.TEST], excluded_scope=[f"Do not edit {test_impact.GATE_MANIFEST}."]))
        self.assertNotIn(test_impact.GATE_MANIFEST, closed["writable_paths"])
        self.assertFalse(any(row["check"] == "test_lane_registration" for row in repairs))


class GeneratedDocumentReadinessTest(ObligationFixture):
    SOURCE = "agentos/rule_registry.py"
    DOCUMENT = "docs/RULES.md"
    INSTRUCTION = "regenerate: python3 -m agentos.rule_registry --write-doc"

    def setUp(self):
        super().setUp()
        self.write(self.SOURCE, "raise RuntimeError('candidate sources must never execute')\n")
        self.write(self.DOCUMENT, "# Learned rules\n")

    def rule_spec(self, access=(), **extra):
        return self.spec(
            [self.SOURCE, *access], goal="Record the readiness rule in the learned-rule registry",
            outcome="The registry describes the readiness rule and its enforcing proof.",
            included_scope=[f"Update the readiness rule in {self.SOURCE}."], **extra)

    def document_repairs(self, repairs):
        return [row for row in repairs if row["check"] == "generated_document_dependency"]

    def test_readiness_rule_change_gets_document_access_and_existing_regeneration_instruction(self):
        original = self.rule_spec()
        snapshot = deepcopy(original)
        closed, repairs = spec_gate.close_planning_requirements(original)
        self.assertEqual(original, snapshot)
        self.assertIn(self.DOCUMENT, closed["writable_paths"])
        [clause] = [line for line in closed["included_scope"] if self.INSTRUCTION in line]
        self.assertIn(self.DOCUMENT, clause)
        self.assertTrue(spec_gate.harness_clause(clause))
        self.assertEqual(self.document_repairs(repairs), [{
            "check": "generated_document_dependency", "added_writable_path": self.DOCUMENT,
            "generated_document": self.DOCUMENT, "regeneration_instruction": self.INSTRUCTION}])
        again, repairs = spec_gate.close_planning_requirements(closed)
        self.assertEqual((again, repairs), (closed, []))
        for field in ("writable_paths", "included_scope", "success_criteria"):
            self.assertEqual(len(again[field]), len(set(again[field])))
        for field in ("goal", "outcome", "excluded_scope"):
            self.assertEqual(again[field], original[field])

    def test_existing_document_access_still_gets_the_instruction_once(self):
        for access in ([self.DOCUMENT], ["docs/"], ["agentos/", "docs/"]):
            with self.subTest(access=access):
                closed, repairs = spec_gate.close_planning_requirements(self.rule_spec(access))
                [repair] = self.document_repairs(repairs)
                self.assertNotIn("added_writable_path", repair)
                self.assertEqual(sum(self.INSTRUCTION in line for line in closed["included_scope"]), 1)
                self.assertEqual(spec_gate.close_planning_requirements(closed), (closed, []))

    def test_planning_and_rendered_content_contract_use_the_shared_decision(self):
        from tests.test_rule_registry import RegistryTest
        shared = test_impact.generated_document_dependencies
        for call in (lambda: spec_gate.close_planning_requirements(self.rule_spec()),
                     RegistryTest("test_the_doc_is_rendered_from_the_registry").test_the_doc_is_rendered_from_the_registry):
            with mock.patch.object(test_impact, "generated_document_dependencies", wraps=shared) as decision:
                call()
                self.assertTrue(any(self.SOURCE in args[0] for args, _ in decision.call_args_list))

    def test_unrelated_sources_and_document_only_access_add_no_document_repair(self):
        for path in ("agentos/spec_gate.py", "agentos/rule_registry_extra.py", self.DOCUMENT,
                     "agentos/feature_registry.py"):
            with self.subTest(path=path):
                closed, repairs = spec_gate.close_planning_requirements(self.spec([path]))
                self.assertEqual(self.document_repairs(repairs), [])
                self.assertFalse(any(self.INSTRUCTION in line for line in closed["included_scope"]))
                if path != self.DOCUMENT:
                    self.assertNotIn(self.DOCUMENT, closed["writable_paths"])

    def test_document_exclusion_is_respected_even_with_existing_access(self):
        for access in ([], [self.DOCUMENT], ["docs/"]):
            with self.subTest(access=access):
                original = self.rule_spec(access, excluded_scope=[f"Do not edit {self.DOCUMENT}."])
                closed, repairs = spec_gate.close_planning_requirements(original)
                self.assertEqual(self.document_repairs(repairs), [])
                self.assertEqual(closed["excluded_scope"], original["excluded_scope"])
                self.assertFalse(any(self.INSTRUCTION in line for line in closed["included_scope"]))
                if not access:
                    self.assertNotIn(self.DOCUMENT, closed["writable_paths"])

    def test_foreign_repository_does_not_get_the_contract(self):
        (self.root / self.SOURCE).unlink()
        closed, repairs = spec_gate.close_planning_requirements(self.rule_spec())
        self.assertEqual(self.document_repairs(repairs), [])
        self.assertNotIn(self.DOCUMENT, closed["writable_paths"])


class WorkBuildMatrixReadinessTest(ObligationFixture):
    """A change to a client source the Work and Build matrix reads gets the
    page and its regeneration command; the renderer marks the contract."""

    RENDERER = "agentos/work_contract_matrix.py"
    DOCUMENT = "docs/WORK_BUILD_CAPABILITIES.md"
    INSTRUCTION = "regenerate: python3 -m agentos.work_contract_matrix --write"
    SOURCES = ("agentos/web/work-api.js", "apps/ios/AgentOS/Screens/ConsumerViews.swift",
               "agentos/server.py", "agentos/work_cli.py", RENDERER)

    def setUp(self):
        super().setUp()
        for path in self.SOURCES:
            self.write(path, "raise RuntimeError('candidate sources must never execute')\n")
        self.write(self.DOCUMENT, "# Work and Build capabilities\n")

    def repairs(self, rows):
        return [row for row in rows if row["check"] == "generated_document_dependency"]

    def test_each_client_source_gets_the_page_and_its_command_once(self):
        for source in self.SOURCES:
            with self.subTest(source=source):
                closed, repairs = spec_gate.close_planning_requirements(self.spec([source]))
                self.assertIn(self.DOCUMENT, closed["writable_paths"])
                [clause] = [line for line in closed["included_scope"] if self.INSTRUCTION in line]
                self.assertIn(self.DOCUMENT, clause)
                self.assertEqual(self.repairs(repairs), [{
                    "check": "generated_document_dependency", "added_writable_path": self.DOCUMENT,
                    "generated_document": self.DOCUMENT, "regeneration_instruction": self.INSTRUCTION}])
                self.assertEqual(spec_gate.close_planning_requirements(closed), (closed, []))

    def test_unlisted_files_and_exclusions_add_no_page(self):
        for paths, extra in ((["agentos/web/app.js"], {}), (["apps/ios/AgentOS/Screens/WorkView.swift"], {}),
                             ([self.DOCUMENT], {}),
                             (["agentos/web/work-api.js"], {"excluded_scope": [f"Do not edit {self.DOCUMENT}."]})):
            with self.subTest(paths=paths, extra=extra):
                closed, repairs = spec_gate.close_planning_requirements(self.spec(paths, **extra))
                self.assertEqual(self.repairs(repairs), [])
                self.assertFalse(any(self.INSTRUCTION in line for line in closed["included_scope"]))

    def test_a_repository_without_the_renderer_gets_nothing(self):
        (self.root / self.RENDERER).unlink()
        for source in self.SOURCES[:-1]:
            with self.subTest(source=source):
                closed, repairs = spec_gate.close_planning_requirements(self.spec([source]))
                self.assertEqual(self.repairs(repairs), [])
                self.assertNotIn(self.DOCUMENT, closed["writable_paths"])


class PinnedValueReadinessTest(ObligationFixture):
    """A count pin outside writable paths stopped 59 Builds in 30 days with a
    mechanical repair; closure grants the pinned file and its command."""

    CASES = (("agentos/mcp.py", "docs/MCP.md", "regenerate: python3 -m agentos.mcp --write-doc"),
             ("agentos/report_cache.py", "agentos/architecture_modules.json",
              "regenerate: python3 -m agentos.architecture_contract --write-module-map,"))

    def setUp(self):
        super().setUp()
        for path in ("agentos/mcp.py", "agentos/architecture_contract.py", "agentos/report.py"):
            self.write(path, "raise RuntimeError('candidate sources must never execute')\n")
        self.write("docs/MCP.md", "## Tools\n")

    def pinned(self, repairs):
        return [row for row in repairs if row["check"] == "generated_document_dependency"]

    def test_a_change_that_moves_a_pin_gets_the_file_and_its_command_once(self):
        for source, document, instruction in self.CASES:
            with self.subTest(document=document):
                closed, repairs = spec_gate.close_planning_requirements(self.spec([source]))
                self.assertIn(document, closed["writable_paths"])
                [clause] = [line for line in closed["included_scope"] if instruction in line]
                self.assertIn(document, clause)
                self.assertTrue(spec_gate.harness_clause(clause))
                [repair] = self.pinned(repairs)
                self.assertTrue(repair.pop("regeneration_instruction").startswith(instruction))
                self.assertEqual(repair, {"check": "generated_document_dependency",
                                          "added_writable_path": document, "generated_document": document})
                again, more = spec_gate.close_planning_requirements(closed)
                self.assertEqual((again, more), (closed, []))
                for field in ("writable_paths", "included_scope"):
                    self.assertEqual(len(again[field]), len(set(again[field])))

    def test_a_module_named_only_in_scope_under_directory_access_gets_the_command(self):
        closed, repairs = spec_gate.close_planning_requirements(self.spec(
            ["agentos/runner/"], included_scope=["Add agentos/runner/report_host.py."]))
        [repair] = self.pinned(repairs)
        self.assertEqual(repair["generated_document"], "agentos/architecture_modules.json")
        self.assertEqual(repair["added_writable_path"], "agentos/architecture_modules.json")
        self.assertEqual(spec_gate.close_planning_requirements(closed), (closed, []))

    def test_unrelated_changes_and_exclusions_add_no_pinned_file(self):
        for paths, extra in ((["agentos/report.py"], {}), (["docs/MCP.md"], {}),
                             (["tests/test_existing.py", "tools/new_report.py"], {}),
                             (["agentos/mcp.py"], {"excluded_scope": ["Do not edit docs/MCP.md."]}),
                             (["agentos/report_cache.py"], {"excluded_scope": [
                                 "Do not edit agentos/architecture_modules.json."]})):
            with self.subTest(paths=paths, extra=extra):
                closed, repairs = spec_gate.close_planning_requirements(self.spec(paths, **extra))
                self.assertEqual(self.pinned(repairs), [])
                self.assertFalse(any("regenerate:" in line for line in closed["included_scope"]))

    def test_foreign_repository_without_the_renderers_gets_nothing(self):
        for _, document, _ in self.CASES:
            (self.root / {"docs/MCP.md": "agentos/mcp.py"}.get(document, "agentos/architecture_contract.py")).unlink()
        for source, _, _ in self.CASES:
            closed, repairs = spec_gate.close_planning_requirements(self.spec([source]))
            self.assertEqual(self.pinned(repairs), [])


class RenderedDocumentReadinessTest(ObligationFixture):
    """docs/INVARIANTS.md (with its fail-closed inventory) and docs/FEATURES.md
    are rendered byte-for-byte from their registries; a registry edit without
    the document writable cannot land green."""

    CASES = (("agentos/invariants.py", "docs/INVARIANTS.md",
              "regenerate: python3 -m agentos.invariants --write-doc"),
             ("agentos/feature_registry.py", "docs/FEATURES.md",
              "regenerate: python3 -m agentos.feature_registry --write-doc"))

    def setUp(self):
        super().setUp()
        for source, document, _ in self.CASES:
            self.write(source, "raise RuntimeError('candidate sources must never execute')\n")
            self.write(document, "# Rendered\n")
        self.write("agentos/policy.py", "VALUE = 1\n")

    def document_repairs(self, repairs):
        return [row for row in repairs if row["check"] == "generated_document_dependency"]

    def contracts(self):
        from tests.test_feature_registry import RegistryTest
        from tests.test_gate_fail_closed import InventoryReferencesTest
        from tests.test_invariants import DocumentTest
        DocumentTest.setUpClass()
        return (("agentos/invariants.py",
                 DocumentTest("test_doc_is_exactly_rendered_from_the_registry")),
                ("agentos/invariants.py", InventoryReferencesTest("test_doc_renders_the_inventory")),
                ("agentos/feature_registry.py", RegistryTest("test_the_doc_is_rendered_from_the_registry")))

    def test_every_document_render_contract_is_a_shared_dependency(self):
        found = test_impact.GENERATED_DOCUMENT_DEPENDENCIES
        self.assertEqual([(item.source_paths, item.document_path, item.regeneration_instruction)
                          for item in found], [
            (("agentos/rule_registry.py",), "docs/RULES.md",
             "regenerate: python3 -m agentos.rule_registry --write-doc"),
            (("agentos/mcp.py",), "docs/MCP.md", "regenerate: python3 -m agentos.mcp --write-doc"),
            *(((source,), document, instruction) for source, document, instruction in self.CASES),
            (test_impact.WORK_BUILD_MATRIX_SOURCES, "docs/WORK_BUILD_CAPABILITIES.md",
             "regenerate: python3 -m agentos.work_contract_matrix --write")])
        for source, (document, command) in test_impact.verification_preflight.GENERATED_COPIES.items():
            with self.subTest(source=source):
                [dependency] = test_impact.generated_document_dependencies([source])
                self.assertEqual((dependency.document_path, dependency.regeneration_instruction),
                                 (document, f"regenerate: {command}"))

    def test_enforcing_contracts_and_planning_agree_on_the_shared_decision(self):
        shared = test_impact.generated_document_dependencies
        for source, contract in self.contracts():
            with self.subTest(contract=contract.id()):
                with mock.patch.object(test_impact, "generated_document_dependencies",
                                       wraps=shared) as decision:
                    getattr(contract, contract._testMethodName)()
                [(args, _)] = decision.call_args_list
                self.assertEqual(args[0], [source])
                [enforced] = shared(args[0])
                with mock.patch.object(test_impact, "generated_document_dependencies",
                                       wraps=shared) as decision:
                    _, repairs = spec_gate.close_planning_requirements(self.spec([source]))
                self.assertTrue(any(source in args[0] for args, _ in decision.call_args_list))
                [repair] = self.document_repairs(repairs)
                self.assertEqual((repair["generated_document"], repair["regeneration_instruction"]),
                                 (enforced.document_path, enforced.regeneration_instruction))

    def test_a_registry_change_gets_the_document_and_its_existing_instruction_once(self):
        for source, document, instruction in self.CASES:
            with self.subTest(source=source):
                original = self.spec([source], included_scope=[f"Update the registry in {source}."])
                snapshot = deepcopy(original)
                closed, repairs = spec_gate.close_planning_requirements(original)
                self.assertEqual(original, snapshot)
                self.assertIn(document, closed["writable_paths"])
                [clause] = [line for line in closed["included_scope"] if instruction in line]
                self.assertIn(f"`{document}`", clause)
                self.assertTrue(spec_gate.harness_clause(clause))
                self.assertEqual(self.document_repairs(repairs), [{
                    "check": "generated_document_dependency", "added_writable_path": document,
                    "generated_document": document, "regeneration_instruction": instruction}])
                again, more = spec_gate.close_planning_requirements(closed)
                self.assertEqual((again, more), (closed, []))
                for field in ("writable_paths", "included_scope", "success_criteria"):
                    self.assertEqual(len(again[field]), len(set(again[field])))
                for field in ("goal", "outcome", "excluded_scope"):
                    self.assertEqual(again[field], original[field])

    def test_existing_document_access_still_gets_the_instruction_once(self):
        for source, document, instruction in self.CASES:
            for access in ([document], ["docs/"], ["agentos/", "docs/"]):
                with self.subTest(source=source, access=access):
                    closed, repairs = spec_gate.close_planning_requirements(self.spec([source, *access]))
                    [repair] = [row for row in self.document_repairs(repairs)
                                if row["generated_document"] == document]
                    self.assertNotIn("added_writable_path", repair)
                    self.assertEqual(sum(instruction in line for line in closed["included_scope"]), 1)
                    self.assertEqual(spec_gate.close_planning_requirements(closed), (closed, []))

    def test_both_registries_under_one_prefix_get_each_document_once(self):
        closed, repairs = spec_gate.close_planning_requirements(self.spec(["agentos/"]))
        self.assertEqual([row["generated_document"] for row in self.document_repairs(repairs)],
                         [document for _, document, _ in self.CASES])
        for _, document, instruction in self.CASES:
            self.assertEqual(closed["writable_paths"].count(document), 1)
            self.assertEqual(sum(instruction in line for line in closed["included_scope"]), 1)
        self.assertEqual(spec_gate.close_planning_requirements(closed), (closed, []))

    def test_unrelated_sources_and_document_only_access_add_no_document_repair(self):
        for path in ("agentos/policy.py", "agentos/invariants_extra.py",
                     "agentos/feature_registry_extra.py", "docs/INVARIANTS.md", "docs/FEATURES.md",
                     "tests/test_invariants.py", "tests/test_feature_registry.py"):
            with self.subTest(path=path):
                closed, repairs = spec_gate.close_planning_requirements(self.spec([path]))
                self.assertEqual(self.document_repairs(repairs), [])
                self.assertFalse(any("regenerate:" in line for line in closed["included_scope"]))
                for _, document, _ in self.CASES:
                    if path != document:
                        self.assertNotIn(document, closed["writable_paths"])

    def test_document_exclusion_is_respected_even_with_existing_access(self):
        for source, document, instruction in self.CASES:
            for access in ([], [document], ["docs/"]):
                with self.subTest(source=source, access=access):
                    original = self.spec([source, *access],
                                         excluded_scope=[f"Do not edit {document}."])
                    closed, repairs = spec_gate.close_planning_requirements(original)
                    self.assertEqual(self.document_repairs(repairs), [])
                    self.assertEqual(closed["excluded_scope"], original["excluded_scope"])
                    self.assertFalse(any(instruction in line for line in closed["included_scope"]))
                    if not access:
                        self.assertNotIn(document, closed["writable_paths"])

    def test_foreign_repository_does_not_get_the_contract(self):
        for source, document, _ in self.CASES:
            (self.root / source).unlink()
            closed, repairs = spec_gate.close_planning_requirements(self.spec([source]))
            self.assertEqual(self.document_repairs(repairs), [])
            self.assertNotIn(document, closed["writable_paths"])


class CitedTestRegistryReadinessTest(ObligationFixture):
    """A plan that may rename or remove a test the rule, invariant or feature
    registry cites gets the registry, its rendered document and regeneration
    instruction before approval; no candidate exists yet to narrow it."""

    NEVER_IMPORTED = "raise RuntimeError('registries are read as data, never imported')\n"
    REGISTRIES = (
        ("agentos/rule_registry.py", "docs/RULES.md", "regenerate: python3 -m agentos.rule_registry --write-doc",
         "test_rule_registry",
         "RULES = (Rule(id='RULE-001', tests=('tests/test_cited.py::CitedTest.test_rule',)),)\n"),
        ("agentos/invariants.py", "docs/INVARIANTS.md", "regenerate: python3 -m agentos.invariants --write-doc",
         "test_invariants",
         "INVARIANTS: tuple = (Invariant(id='INV-001', positive_tests=(\n"
         "    'tests/test_cited.py::CitedTest.test_invariant',), negative_tests=()),)\n"),
        ("agentos/feature_registry.py", "docs/FEATURES.md",
         "regenerate: python3 -m agentos.feature_registry --write-doc", "test_feature_registry",
         "FEATURES = (Feature(id='FEAT-001', tests=('test_featured',)),)\n"),
    )
    RULES, INVARIANTS, FEATURES = (row[0] for row in REGISTRIES)

    def setUp(self):
        super().setUp()
        for source, document, _, _, declaration in self.REGISTRIES:
            self.write(source, self.NEVER_IMPORTED + declaration)
            self.write(document, "# Rendered\n")
        for module in ("test_cited", "test_featured", "test_uncited"):
            self.write(f"tests/{module}.py", "import unittest\n")
            self.lanes[0].append(module)
        self.manifest()

    def citation_repairs(self, repairs):
        return [row for row in repairs if row["check"] == test_impact.TEST_CITATION_REPAIR]

    def assert_closes(self, original, registries):
        snapshot = deepcopy(original)
        closed, repairs = spec_gate.close_planning_requirements(original)
        self.assertEqual(original, snapshot)
        expected = [row for row in self.REGISTRIES if row[0] in registries]
        self.assertEqual(sorted(row["registry"] for row in self.citation_repairs(repairs)),
                         sorted(row[0] for row in expected))
        for source, document, instruction, module, _ in expected:
            self.assertEqual(sum(spec_gate._covers(path, source) for path in closed["writable_paths"]), 1)
            self.assertEqual(sum(spec_gate._covers(path, document) for path in closed["writable_paths"]), 1)
            clause = spec_gate.citation_registry_clause(source, module)
            self.assertEqual(closed["included_scope"].count(clause), 1)
            self.assertTrue(spec_gate.harness_clause(clause))
            self.assertEqual(sum(instruction in line for line in closed["included_scope"]), 1)
        for source, document, instruction, _, _ in self.REGISTRIES:
            if source not in registries and not spec_gate._writable(original["writable_paths"], source):
                self.assertNotIn(source, closed["writable_paths"])
                self.assertNotIn(document, closed["writable_paths"])
                self.assertFalse(any(instruction in line for line in closed["included_scope"]))
        again, more = spec_gate.close_planning_requirements(closed)
        self.assertEqual((again, more), (closed, []))
        for field in ("goal", "outcome", "excluded_scope"):
            self.assertEqual(closed[field], original[field])
        return closed, repairs

    def test_each_citing_registry_gets_its_source_document_and_instruction_once(self):
        for paths, registries in ((["tests/test_cited.py"], {self.RULES, self.INVARIANTS}),
                                  (["tests/test_featured.py"], {self.FEATURES}),
                                  (["tests/"], {self.RULES, self.INVARIANTS, self.FEATURES})):
            with self.subTest(paths=paths):
                _, repairs = self.assert_closes(self.spec(paths), registries)
                for row in self.citation_repairs(repairs):
                    self.assertEqual(row["added_writable_path"], row["registry"])
                    self.assertTrue(set(row["cited_test_files"]) <= {
                        "tests/test_cited.py", "tests/test_featured.py"})

    def test_existing_registry_access_still_gets_the_obligations_once(self):
        for access in ([self.RULES], ["agentos/"], [self.RULES, "docs/"]):
            with self.subTest(access=access):
                closed, repairs = self.assert_closes(
                    self.spec(["tests/test_cited.py", *access]), {self.RULES, self.INVARIANTS})
                [repair] = [row for row in self.citation_repairs(repairs) if row["registry"] == self.RULES]
                self.assertNotIn("added_writable_path", repair)

    def test_planning_consumes_the_shared_citation_decision(self):
        shared = test_impact.citing_registries
        with mock.patch.object(test_impact, "citing_registries", wraps=shared) as decision:
            spec_gate.close_planning_requirements(self.spec(["tests/test_cited.py"]))
        [(args, _)] = decision.call_args_list
        self.assertEqual(args[1], [("tests/test_cited.py", None)])

    def test_uncited_test_files_and_other_paths_add_no_registry(self):
        self.write("tests/test_cited_extra.py", "import unittest\n")
        for paths in (["tests/test_uncited.py"], ["tests/test_cited_extra.py"], ["tools/report.py"],
                      ["docs/RULES.md"], ["tests/support.py"]):
            with self.subTest(paths=paths):
                closed, repairs = spec_gate.close_planning_requirements(self.spec(paths))
                self.assertEqual(self.citation_repairs(repairs), [])
                self.assertFalse(any("regenerate:" in line for line in closed["included_scope"]))
                for source, document, _, _, _ in self.REGISTRIES:
                    self.assertNotIn(source, closed["writable_paths"])
                    if document not in paths:
                        self.assertNotIn(document, closed["writable_paths"])

    def test_explicit_exclusions_remain_effective(self):
        closed, repairs = self.assert_closes(self.spec(
            ["tests/test_cited.py"], excluded_scope=[f"Do not edit {self.RULES}."]), {self.INVARIANTS})
        closed, repairs = spec_gate.close_planning_requirements(self.spec(
            ["tests/test_cited.py"], excluded_scope=["Do not edit docs/RULES.md."]))
        self.assertIn(self.RULES, closed["writable_paths"])
        self.assertNotIn("docs/RULES.md", closed["writable_paths"])
        self.assertFalse(any("agentos.rule_registry --write-doc" in line for line in closed["included_scope"]))
        self.assertEqual(spec_gate.close_planning_requirements(closed), (closed, []))

    def test_unreadable_or_absent_registries_grant_nothing(self):
        (self.root / self.RULES).write_text("RULES = (\n", encoding="utf-8")
        _, repairs = spec_gate.close_planning_requirements(self.spec(["tests/test_cited.py"]))
        self.assertEqual(self.citation_repairs(repairs), [])
        for source, _, _, _, _ in self.REGISTRIES:
            (self.root / source).unlink()
        closed, repairs = spec_gate.close_planning_requirements(self.spec(["tests/"]))
        self.assertEqual(self.citation_repairs(repairs), [])
        self.assertFalse(any(path.startswith(("agentos/", "docs/")) for path in closed["writable_paths"]))


class AdapterConsumerReadinessTest(ObligationFixture):
    """E02: tests/test_linux_launch.py began importing HermesAdapter, and the
    architecture contract refused the undeclared consumer after execution."""

    HERMES = "agentos/runner/hermes.py"
    CONSUMER = "test_linux_launch"
    CONSUMER_PATH = "tests/test_linux_launch.py"
    E02_SCOPE = "Launch the Hermes adapter through the Linux cell in tests/test_linux_launch.py."
    IMPORT = "from agentos.runner.hermes import HermesAdapter\n"

    def setUp(self):
        super().setUp()
        never = "raise RuntimeError('candidate Python must never execute')\n"
        self.write(self.HERMES, never + "class HermesAdapter:\n    def prepare_run(self, context): pass\n")
        self.write("agentos/runner/claude.py",
                   never + "class ClaudeAdapter:\n    def prepare_run(self, context): pass\n")
        self.write("agentos/runner/executor.py", never + "def git(*argv): pass\n")
        self.lanes[0].extend([self.CONSUMER, "test_hermes"])
        self.manifest()
        self.write(self.CONSUMER_PATH, never)
        self.write("tests/test_hermes.py", never + self.IMPORT)
        self.declare(["test_hermes"])

    def declare(self, hermes):
        self.mapping = {"modules": [
            {"path": self.HERMES, "focused_test_modules": hermes},
            {"path": "agentos/runner/claude.py", "focused_test_modules": [self.CONSUMER]},
            {"path": "agentos/runner/executor.py", "focused_test_modules": []}]}
        self.write(spec_gate.ARCHITECTURE_MAP, json.dumps(self.mapping))

    def consumer_repairs(self, repairs):
        return [row for row in repairs if "consumer_declarations" in row]

    def contract(self, **intended):
        manifest = json.loads((self.root / test_impact.GATE_MANIFEST).read_text(encoding="utf-8"))
        return test_impact.undeclared_adapter_consumers(
            self.root, manifest, self.mapping, intended=intended or None)

    def assert_e02_repair(self, closed, repairs):
        clause = spec_gate.consumer_declaration_clause(self.HERMES, self.CONSUMER)
        self.assertIn(spec_gate.ARCHITECTURE_MAP, closed["writable_paths"])
        self.assertEqual(closed["included_scope"].count(clause), 1)
        self.assertIn(self.HERMES, clause)
        self.assertIn(f"`{self.CONSUMER}`", clause)
        self.assertTrue(spec_gate.harness_clause(clause))
        self.assertEqual(self.consumer_repairs(repairs), [{
            "check": "added_file_support",
            "added_writable_path": spec_gate.ARCHITECTURE_MAP,
            "consumer_declarations": {self.HERMES: [self.CONSUMER]}}])
        [notice] = spec_gate.repair_notices(self.consumer_repairs(repairs))
        self.assertIn(f"{self.HERMES}: {self.CONSUMER}", notice["message"])

    def test_e02_relationship_is_predicted_before_and_detected_after_the_import(self):
        original = self.spec([self.CONSUMER_PATH], included_scope=[self.E02_SCOPE])
        snapshot = deepcopy(original)
        closed, repairs = spec_gate.close_planning_requirements(original)
        self.assertEqual(original, snapshot)
        self.assert_e02_repair(closed, repairs)
        self.assertEqual(self.contract(), {})
        self.assertEqual(self.contract(**{self.HERMES: [self.CONSUMER]}), {self.HERMES: [self.CONSUMER]})

        self.write(self.CONSUMER_PATH, "raise RuntimeError('never')\n" + self.IMPORT)
        for scope in ([self.E02_SCOPE], ["Exercise the Linux launch."]):
            with self.subTest(scope=scope):
                closed, repairs = spec_gate.close_planning_requirements(
                    self.spec([self.CONSUMER_PATH], included_scope=scope))
                self.assert_e02_repair(closed, repairs)
        self.assertEqual(self.contract(), {self.HERMES: [self.CONSUMER]})

    def test_planning_and_contract_share_the_decision_and_agree_once_declared(self):
        shared = test_impact.undeclared_adapter_consumers
        spec = self.spec([self.CONSUMER_PATH], included_scope=[self.E02_SCOPE])
        with mock.patch.object(test_impact, "undeclared_adapter_consumers", wraps=shared) as decision:
            spec_gate.close_planning_requirements(spec)
        self.assertEqual(decision.call_count, 1)
        self.assertEqual(decision.call_args.kwargs["intended"], {self.HERMES: {self.CONSUMER}})
        self.write(self.CONSUMER_PATH, self.IMPORT)
        self.declare(["test_hermes", self.CONSUMER])
        for scope in ([self.E02_SCOPE], ["Exercise the Linux launch."]):
            with self.subTest(scope=scope):
                closed, repairs = spec_gate.close_planning_requirements(
                    self.spec([self.CONSUMER_PATH], included_scope=scope))
                self.assertEqual(self.consumer_repairs(repairs), [])
                self.assertNotIn(spec_gate.ARCHITECTURE_MAP, closed["writable_paths"])
        self.assertEqual(self.contract(), {})
        self.assertEqual(self.contract(**{self.HERMES: [self.CONSUMER]}), {})

    def test_declared_and_unrelated_relationships_add_no_consumer_repair(self):
        for paths, scope in (
                ([self.CONSUMER_PATH], "Launch the Claude adapter in tests/test_linux_launch.py."),
                ([self.CONSUMER_PATH], "Cover agentos/runner/executor.py in tests/test_linux_launch.py."),
                ([self.CONSUMER_PATH], "Exercise the Linux launch."),
                (["tests/test_existing.py"], self.E02_SCOPE),
                ([self.CONSUMER_PATH, "tests/test_hermes.py"], "Extend tests/test_hermes.py for HermesAdapter.")):
            with self.subTest(paths=paths, scope=scope):
                closed, repairs = spec_gate.close_planning_requirements(
                    self.spec(paths, included_scope=[scope]))
                self.assertEqual(self.consumer_repairs(repairs), [])
                self.assertNotIn(spec_gate.ARCHITECTURE_MAP, closed["writable_paths"])
                self.assertFalse(any(line.startswith(spec_gate.CONSUMER_DECLARATION_CLAUSE)
                                     for line in closed["included_scope"]))

    def test_new_registered_test_module_is_a_checked_consumer(self):
        path = "tests/test_hermes_launch.py"
        closed, repairs = spec_gate.close_planning_requirements(self.spec(
            [path], included_scope=[f"Add {path} exercising HermesAdapter."]))
        self.assertEqual([row["modules"] for row in repairs
                          if row["check"] == "test_lane_registration"], [["test_hermes_launch"]])
        self.assertEqual([row["consumer_declarations"] for row in self.consumer_repairs(repairs)],
                         [{self.HERMES: ["test_hermes_launch"]}])
        self.assertIn(spec_gate.consumer_declaration_clause(self.HERMES, "test_hermes_launch"),
                      closed["included_scope"])

    def test_repeated_closure_is_idempotent(self):
        for access in ([], [spec_gate.ARCHITECTURE_MAP]):
            with self.subTest(access=access):
                closed, repairs = spec_gate.close_planning_requirements(
                    self.spec([self.CONSUMER_PATH, *access], included_scope=[self.E02_SCOPE]))
                self.assertEqual(len(self.consumer_repairs(repairs)), 1)
                again, repairs = spec_gate.close_planning_requirements(closed)
                self.assertEqual(again, closed)
                self.assertEqual(repairs, [])
                for field in ("writable_paths", "included_scope"):
                    self.assertEqual(len(again[field]), len(set(again[field])))

    def test_exclusions_are_respected(self):
        for excluded, scope in (
                (f"Do not edit {spec_gate.ARCHITECTURE_MAP}.", self.E02_SCOPE),
                ("HermesAdapter stays out of tests/test_linux_launch.py.",
                 "Exercise the Linux launch in tests/test_linux_launch.py.")):
            with self.subTest(excluded=excluded):
                closed, repairs = spec_gate.close_planning_requirements(self.spec(
                    [self.CONSUMER_PATH], included_scope=[scope], excluded_scope=[excluded]))
                self.assertEqual(self.consumer_repairs(repairs), [])
                self.assertNotIn(spec_gate.ARCHITECTURE_MAP, closed["writable_paths"])


def numbered(name, count):
    return "".join(f"{name}_{index} = {index}\n" for index in range(count))


class RetainedCandidateEnvelopeTest(NativeGraphCase):
    """WS2 and WS3: retained-candidate re-plans sized only for their correction.

    Disposable Git histories replay both continuation entry paths, a gate
    re-issue reply marker and an Executor starting-point reply, into one
    readiness calculation from the bound base to the exact retained head.
    """

    STARTING_POINT = ("Corrective reply for Build M1: start from the retained candidate commit {head}.\n\n"
                      "Record that commit as the executor's starting point; check out its content before "
                      "making changes.")
    OWNER = {"execution_effort": "high", "execution_host": "studio", "integrate_upstream": False}
    PROOF = [["git", "diff", "--check"], ["python3", "-m", "unittest", "tests.test_mission_contract"],
             ["python3", "-m", "unittest", "tests.test_worker_release"]]
    CRITERIA = ["Delivery reports the worker release."]
    WS2_FILES = ["agentos/delivery.py", "agentos/legacy.py", "agentos/ws2_report.py", "assets/icon.bin",
                 "docs/new_name.md", "docs/old_name.md"]
    WS2_OWN = ["agentos/delivery.py", "agentos/delivery_hooks.py"]
    WS3_OWN = ["agentos/worker_release.py", "agentos/service_hooks.py"]

    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write("agentos/delivery.py", numbered("delivery", 200))
        self.write("agentos/legacy.py", numbered("legacy", 40))
        self.write("agentos/worker_release.py", numbered("release", 30))
        self.write("docs/old_name.md", numbered("note", 30))
        self.write("assets/icon.bin", b"\0\1\2icon")
        self.base = self.commit("base")
        # WS2: 653 additions and 40 removals, a deletion, a pure rename and a binary change.
        self.git("checkout", "-q", "-b", "ws2")
        self.write("agentos/ws2_report.py", numbered("report", 500))
        self.write("agentos/delivery.py", numbered("delivery", 200) + numbered("added", 153))
        (self.repo / "agentos/legacy.py").unlink()
        self.git("mv", "docs/old_name.md", "docs/new_name.md")
        self.write("assets/icon.bin", b"\0\3\4icon two")
        self.ws2 = self.commit("WS2 retained candidate")
        # WS3: the worker release and its new test, 25 changed lines.
        self.git("checkout", "-q", "-b", "ws3", self.base)
        self.write("agentos/worker_release.py", numbered("release", 35))
        self.write("tests/test_worker_release.py", numbered("check", 20))
        self.ws3 = self.commit("WS3 retained candidate")
        self.git("checkout", "-q", "main")

    def git(self, *args):
        return git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@local", *args)

    def write(self, path, content):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def spec(self, paths, max_files, max_diff_lines):
        return {
            "goal": "Finish the retained worker release", "outcome": "The worker release is reported.",
            "included_scope": ["Correct the retained candidate."], "success_criteria": list(self.CRITERIA),
            "excluded_scope": ["Leave adapter behavior unchanged."], "writable_paths": list(paths),
            "verification_commands": deepcopy(self.PROOF),
            "limits": {"timeout_seconds": 1800, "max_files": max_files, "max_diff_lines": max_diff_lines},
            "repository": {"root": str(self.repo), "base_commit": self.base}, **deepcopy(self.OWNER)}

    def conversation(self):
        return self.graph.put_node("Conversation", {}, {"creator": "fixture"})

    def marker(self, head, kind=gate_reissue.REQUESTED):
        """A predecessor Build whose gate reply job ``reply-job`` retained ``head``."""
        conversation = self.conversation()
        predecessor = self.graph.put_node("Mission", {}, {"creator": "fixture"})
        self.graph.put_edge(conversation.id, predecessor.id, "proposes")
        run = self.graph.put_node("Run", {}, {"creator": "fixture"})
        self.graph.put_edge(predecessor.id, run.id, "executed_as")
        field = "head" if kind == REVISION_REQUESTED else "reviewed_head"
        event = self.graph.put_node("Event", {"kind": kind, "job_id": "reply-job",
            "conversation_id": conversation.id, "mission_id": predecessor.id, "run_id": run.id,
            field: head}, {"creator": "fixture"})
        self.graph.put_edge(run.id, event.id, "produced")
        self.event = event
        return conversation

    def references(self, head):
        """The same retained head through both continuation entry paths."""
        return {
            "gate re-issue": gate_reissue.continuation_reference(
                self.graph, self.marker(head), planning_job_id="reply-job",
                texts=(gate_reissue.reply_message("M1", head),)),
            "starting point": gate_reissue.continuation_reference(
                self.graph, self.conversation(), planning_job_id="owner-job",
                texts=(self.STARTING_POINT.format(head=head),)),
        }

    def retained_repairs(self, repairs):
        return [row for row in repairs if row["check"] == spec_gate.RETAINED_CHECK]

    def assert_preserved(self, closed):
        self.assertEqual(closed["success_criteria"], self.CRITERIA)
        self.assertEqual(closed["verification_commands"], self.PROOF)
        self.assertNotIn("criterion_obligations", closed)
        self.assertEqual({key: closed[key] for key in self.OWNER}, self.OWNER)
        self.assertEqual(closed["limits"]["timeout_seconds"], 1800)

    def test_ws2_retained_lines_plus_correction_allowance_size_the_diff_limit(self):
        for entry, reference in self.references(self.ws2).items():
            with self.subTest(entry=entry):
                self.assertEqual(reference["head_commit"], self.ws2)
                self.assertNotIn("problem", reference)
                original = self.spec(self.WS2_OWN, 2, 200)
                snapshot = deepcopy(original)
                closed, repairs = spec_gate.close_planning_requirements(original, retained=reference)
                self.assertEqual(original, snapshot)
                self.assertGreaterEqual(closed["limits"]["max_diff_lines"], 893)
                for path in self.WS2_FILES:
                    self.assertTrue(spec_gate._writable(closed["writable_paths"], path), path)
                added = [path for path in self.WS2_FILES if path not in self.WS2_OWN]
                # Six retained files and two of the plan's own: agentos/delivery.py counts once.
                self.assertEqual(self.retained_repairs(repairs), [{
                    "check": spec_gate.RETAINED_CHECK, "source": reference["source"],
                    "base_commit": self.base, "head_commit": self.ws2, "merge_base": self.base,
                    "measurement": {"file_count": 6, "lines_added": 653, "lines_removed": 40,
                                    "diff_lines": 693, "binary_files": ["assets/icon.bin"]},
                    "correction_allowance": {"max_files": 2, "max_diff_lines": 200},
                    "added_writable_paths": added,
                    "before": {"writable_paths": self.WS2_OWN, "max_files": 2, "max_diff_lines": 200},
                    "after": {"writable_paths": self.WS2_OWN + added, "max_files": 7, "max_diff_lines": 893}}])
                self.assertEqual(closed["limits"]["max_files"], 7)
                self.assertEqual(closed["writable_paths"], self.WS2_OWN + added)
                binding = closed[spec_gate.RETAINED_FIELD]
                self.assertEqual(binding["measurement"]["files"], self.WS2_FILES)
                self.assertEqual(binding["correction_allowance"]["writable_paths"], self.WS2_OWN)
                self.assert_preserved(closed)
                self.assertEqual(spec_gate._retained_candidate_envelope(closed)["severity"], "none")
                [notice] = spec_gate.repair_notices(self.retained_repairs(repairs))
                self.assertIn("max_diff_lines 200 to 893", notice["message"])
                again, repairs = spec_gate.close_planning_requirements(closed, retained=reference)
                self.assertEqual(again, closed)
                self.assertEqual(repairs, [])

    def test_ws3_union_counts_overlap_once_and_respects_larger_supplied_limits(self):
        for entry, reference in self.references(self.ws3).items():
            # The 25 retained lines always join the plan's own allowance.
            for supplied, expected in (((1, 10), (3, 35)), ((12, 5000), (12, 5025))):
                with self.subTest(entry=entry, supplied=supplied):
                    closed, repairs = spec_gate.close_planning_requirements(
                        self.spec(self.WS3_OWN, *supplied), retained=reference)
                    self.assertIn("agentos/worker_release.py", closed["writable_paths"])
                    self.assertEqual(closed["writable_paths"], [*self.WS3_OWN, "tests/test_worker_release.py"])
                    self.assertGreaterEqual(closed["limits"]["max_files"], 3)
                    self.assertEqual((closed["limits"]["max_files"], closed["limits"]["max_diff_lines"]), expected)
                    [record] = self.retained_repairs(repairs)
                    self.assertEqual(record["added_writable_paths"], ["tests/test_worker_release.py"])
                    self.assertEqual(record["measurement"]["diff_lines"], 25)
                    self.assertEqual(record["correction_allowance"],
                                     {"max_files": supplied[0], "max_diff_lines": supplied[1]})
                    self.assertEqual((record["before"]["max_files"], record["after"]["max_files"]),
                                     (supplied[0], expected[0]))
                    self.assert_preserved(closed)
                    again, repairs = spec_gate.close_planning_requirements(closed, retained=reference)
                    self.assertEqual((again, repairs), (closed, []))

    def test_every_gate_reply_kind_and_its_follow_up_reach_the_same_head(self):
        for kind in (gate_reissue.REQUESTED, gate_reissue.CORRECTIVE_REQUESTED, REVISION_REQUESTED):
            with self.subTest(kind=kind):
                conversation = self.marker(self.ws3, kind)
                self.assertEqual(gate_reissue.continuation_reference(
                    self.graph, conversation, planning_job_id="reply-job"),
                    {"source": kind, "head_commit": self.ws3})
                original = self.event
                revision = self.conversation()
                self.graph.put_edge(revision.id, conversation.id, "supersedes")
                follow = self.graph.put_node("Event", {**original.payload, "job_id": "follow-job",
                    "conversation_id": revision.id, "follow_up_of": original.id}, {"creator": "fixture"})
                self.graph.put_edge(original.payload["run_id"], follow.id, "produced")
                self.assertEqual(gate_reissue.continuation_reference(
                    self.graph, revision, planning_job_id="follow-job")["head_commit"], self.ws3)

    def test_unusable_references_and_failed_observations_block_readiness(self):
        self.git("checkout", "-q", "--orphan", "lonely")
        self.git("rm", "-r", "-q", "-f", ".")
        self.write("lonely.txt", "unrelated\n")
        lonely = self.commit("unrelated history")
        absent = "f" * 40
        cases = {
            "starting point names no commit": (gate_reissue.continuation_reference(
                self.graph, self.conversation(), texts=("Use the executor's starting point.",)),
                "retained_reference_missing", "names no retained head commit"),
            "starting point names None": (gate_reissue.continuation_reference(
                self.graph, self.conversation(), texts=(self.STARTING_POINT.format(head=None),)),
                "retained_reference_invalid", "names 'None', not a full commit id"),
            "gate marker names a branch": (gate_reissue.continuation_reference(
                self.graph, self.marker("main"), planning_job_id="reply-job"),
                "retained_reference_invalid", "names 'main', not a full commit id"),
            "head absent from the object store": ({"source": "executor_starting_point", "head_commit": absent},
                "retained_head_missing", f"the retained head {absent} is not in the repository object store"),
            "unrelated history": ({"source": "executor_starting_point", "head_commit": lonely},
                "retained_history_unrelated", f"the retained head {lonely} shares no history"),
        }
        for name, (reference, code, reason) in cases.items():
            with self.subTest(case=name):
                self.assert_blocked(reference, code, reason)
        real = git_inspection.execute
        for name, failure in (("exit status", (128, "fatal: unable to read tree")),
                              ("degraded stderr", (0, "warning: inexact rename detection was skipped"))):
            def observe(argv, **options):
                if options["stage"] != "numstat":
                    return real(argv, **options)
                return SimpleNamespace(returncode=failure[0], stdout=b"", stderr=failure[1])
            with self.subTest(case=name), mock.patch.object(git_inspection, "execute", side_effect=observe):
                self.assert_blocked({"source": "executor_starting_point", "head_commit": self.ws2},
                                    "retained_diff_unobservable", failure[1])

    def assert_blocked(self, reference, code, reason):
        original = self.spec(self.WS2_OWN, 2, 200)
        closed, repairs = spec_gate.close_planning_requirements(original, retained=reference)
        self.assertEqual(self.retained_repairs(repairs), [])
        self.assertEqual((closed["writable_paths"], closed["limits"]), (original["writable_paths"], original["limits"]))
        self.assertEqual(closed[spec_gate.RETAINED_FIELD]["problem"]["code"], code)
        check = spec_gate._retained_candidate_envelope(closed)
        self.assertEqual((check["status"], check["severity"]), ("blocked", "blocking"))
        self.assertIn(reason, check["remedy"])
        again, repairs = spec_gate.close_planning_requirements(closed, retained=reference)
        self.assertEqual((again, self.retained_repairs(repairs)), (closed, []))

    def test_readiness_blocks_limits_paths_or_base_that_no_longer_fit_the_binding(self):
        closed, _ = spec_gate.close_planning_requirements(
            self.spec(self.WS2_OWN, 2, 200), retained=self.references(self.ws2)["starting point"])
        for change, reason in (
                ({"limits": {**closed["limits"], "max_diff_lines": 200}},
                 "max_diff_lines 200 is under the 693 retained lines plus the 200-line correction allowance"),
                ({"limits": {**closed["limits"], "max_files": 6}}, "max_files 6 is under the 7"),
                ({"writable_paths": self.WS2_OWN}, "do not cover the retained files agentos/legacy.py"),
                ({"repository": {**closed["repository"], "base_commit": self.ws3}},
                 f"measured from base {self.base}, not the bound base {self.ws3}")):
            with self.subTest(change=sorted(change)):
                check = spec_gate._retained_candidate_envelope({**closed, **change})
                self.assertEqual(check["severity"], "blocking")
                self.assertIn(reason, check["remedy"])

    def test_ordinary_plan_receives_no_retained_candidate_envelope_repair(self):
        conversation = self.marker(self.ws2)
        for job in ("owner-job", None):
            self.assertIsNone(gate_reissue.continuation_reference(
                self.graph, conversation, planning_job_id=job, texts=("Also cover the delivery hooks.",)))
        original = self.spec(self.WS2_OWN, 2, 200)
        closed, repairs = spec_gate.close_planning_requirements(original)
        self.assertNotIn(spec_gate.RETAINED_FIELD, closed)
        self.assertEqual(self.retained_repairs(repairs), [])
        self.assertEqual((closed["writable_paths"], closed["limits"]), (original["writable_paths"], original["limits"]))
        self.assertIsNone(spec_gate._retained_candidate_envelope(closed))
        self.assertEqual(spec_gate.close_retained_candidate(original, None), (original, []))

    def test_planner_sizes_a_model_proposal_from_the_replys_reference_only(self):
        from agentos.oracle.planner import Planner
        planner = Planner(self.graph, {}, execution_engines={"claude", "codex"})
        repository = {"root": str(self.repo), "slug": "fixture/repo", "base_branch": "main",
                      "base_commit": self.base}
        forged = {"head_commit": self.ws3, "correction_allowance": {"max_diff_lines": 10 ** 6}}
        for entry, reference in self.references(self.ws2).items():
            with self.subTest(entry=entry), \
                    mock.patch("agentos.oracle.planner._routing_history", return_value=({}, [], [])):
                conversation = self.graph.put_node("Conversation", {
                    "engine": "claude", "repository": repository, "turns": [],
                    "engine_mix": {"planning": "claude", "execution": "auto", "review": "auto"},
                    "available_execution_engines": ["claude", "codex"], "execution_role": None,
                    spec_gate.RETAINED_REFERENCE: reference}, {"creator": "oracle"})
                mission = {key: value for key, value in self.spec(self.WS2_OWN, 2, 200).items()
                           if key not in self.OWNER and key != "repository"}
                parsed = {"kind": "proposal", "text": "Correct the retained candidate.", "proposal_source": "model",
                          "mission": {**mission, spec_gate.RETAINED_FIELD: forged, "size_judgment": "small-code"}}
                payload = planner._canonical_mission(conversation, parsed)
                self.assertEqual(payload[spec_gate.RETAINED_FIELD]["head_commit"], self.ws2)
                self.assertEqual(payload["limits"]["max_diff_lines"], 893)
                self.assertEqual(payload["limits"]["max_files"], 7)
                self.assertEqual([row["check"] for row in payload["planning_readiness_repairs"]],
                                 [spec_gate.RETAINED_CHECK])
                self.assertEqual(payload["success_criteria"], self.CRITERIA)

    def test_a_new_bound_base_measures_the_retained_diff_again(self):
        from agentos.oracle.planner import _rebased_payload
        closed, _ = spec_gate.close_planning_requirements(
            self.spec(self.WS3_OWN, 1, 10), retained=self.references(self.ws3)["starting point"])
        self.write("docs/main.md", "main moved\n")
        moved = self.commit("main advanced")
        rebased = _rebased_payload(closed, {**closed["repository"], "base_commit": moved})
        binding = rebased[spec_gate.RETAINED_FIELD]
        self.assertEqual((binding["base_commit"], binding["merge_base"]), (moved, self.base))
        self.assertEqual(rebased["limits"], closed["limits"])
        self.assertEqual(spec_gate._retained_candidate_envelope(rebased)["severity"], "none")

    def test_reissue_wording_permits_only_the_mechanical_repair(self):
        red = {"disposition": "canonical_gate_failed", "failed_modules": ["tests.own"], "wedged_modules": [],
               "canonical_result": {"output": "FAIL: test_own"}}
        for message in (gate_reissue.reply_message("M1", self.ws2),
                        gate_reissue.conflict_message("M1", self.ws2, self.base, ["agentos/delivery.py"]),
                        gate_reissue.corrective_message("M1", self.ws2, [red], {"tests.own"})):
            self.assertIn(gate_reissue.RETAINED_ENVELOPE, message)
            self.assertIn("criterion, included scope, writable path, exclusion and limit unchanged", message)
        self.assertIn("keeping every criterion, proof command and owner execution choice",
                      gate_reissue.RETAINED_ENVELOPE)


class CandidateDeclarationsTest(unittest.TestCase):
    def test_regression_module_is_declared_and_rule_document_matches_renderer(self):
        root = Path(__file__).resolve().parents[1]
        name = Path(__file__).stem
        manifest = json.loads((root / test_impact.GATE_MANIFEST).read_text(encoding="utf-8"))
        self.assertEqual(sum(lane.count(name) for lane in manifest["canonical_lanes"]), 1)
        self.assertIn(name, manifest["hermetic_modules"])
        mapping = json.loads((root / "agentos/architecture_modules.json").read_text(encoding="utf-8"))
        for path in ("agentos/spec_gate.py", "agentos/test_impact.py"):
            self.assertIn(name, test_impact.declared_focus(mapping, path))
        self.assertEqual((root / "docs/RULES.md").read_text(encoding="utf-8"), render_document())
