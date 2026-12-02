"""Where the release gate reads a protected module's focused test modules.

The gate resolves a protected path's `focused_test_modules` from the deploy
driver's live architecture map, never from the candidate, so a candidate
cannot grant itself coverage for a boundary module. A module the candidate
*adds* can never be in that live map: the declaration would have to land
before the module it covers, so every commit that added a protected module
parked automatic deploys until a human ran a manual cycle (#1168 findings
26, 27 and 29). The gate now accepts the candidate's own declaration for an
added protected path the driver map does not know, and records each
acceptance under `candidate_declared_protected_modules` so the verdict shows
which map the selection came from.

Hermetic: one temporary Git repository per test, real commits inspected by
the real changed-file manifest, the driver map patched to the fixture base's
committed map. No network, no service, no runner supervisor.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agentos.architecture_contract import (
    MODULE_MAP_FIELDS, MODULE_MAP_PATH, MODULE_MAP_SCHEMA,
    load_architecture_module_map,
)
from agentos.manifest import generate_manifest
from agentos.test_impact import (GATE_MANIFEST, RELEASE_WIDE_MODULES, _candidate_proof_bytes, declared_focus,
                                 plan_release_impact)

#: Both fixture modules match the guarded pattern `agentos/governance*`, so
#: `release_checks.protected_path` holds for them.
LIVE_MODULE = "agentos/governance_fixture_live.py"
ADDED_MODULE = "agentos/governance_fixture_added.py"
DRIVER_FOCUS = ["test_driver_focus", "test_driver_boundary"]
CANDIDATE_FOCUS = ["test_candidate_focus"]
ADDED_FOCUS = ["test_added_focus"]
UNKNOWN_DECLARATION = {"status": "unknown"}
#: Empty stubs so the gate's "does this check exist?" pass can see every
#: module any fixture map declares, plus the lanes the gate always selects.
STUB_TESTS = (
    *RELEASE_WIDE_MODULES,
    *DRIVER_FOCUS, *CANDIDATE_FOCUS, *ADDED_FOCUS,
)


def module_row(path: str, focused: object) -> dict[str, object]:
    """One architecture map row carrying only the declaration under test."""
    row = {field: [] for field in MODULE_MAP_FIELDS}
    row.update({
        "path": path,
        "domain_owner": "fixture",
        "purpose": "gate scope fixture module",
        "allowed_dependency_direction": "leaf",
        "focused_test_modules": focused,
    })
    return row


class ProtectedDeclarationScopeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Gate Scope Test")
        self.git("config", "user.email", "gate-scope@example.invalid")
        for stub in STUB_TESTS:
            self.write(f"tests/{stub}.py", "")
        self.write(LIVE_MODULE, "VALUE = 1\n")
        self.write_map({LIVE_MODULE: list(DRIVER_FOCUS)})
        self.base = self.commit("base")
        # The deploy driver's map is the one committed at the gate's bound
        # base: it knows the live module and cannot know an added one.
        self.driver_map = json.loads(
            self.git("show", f"{self.base}:{MODULE_MAP_PATH}"))
        self.enterContext(mock.patch(
            "agentos.test_impact.load_architecture_module_map",
            side_effect=self.module_map))
        # The driver's own test-reference scan is irrelevant to declaration
        # resolution; an empty one keeps this module off the real repository.
        self.enterContext(mock.patch(
            "agentos.test_impact.test_references", return_value={}))

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.repo, check=True, capture_output=True,
        ).stdout.decode("utf-8").strip()

    def write(self, path: str, text: str) -> None:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self, message: str, *paths: str) -> str:
        self.git("add", *(paths or ("-A",)))
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def write_map(self, declarations: dict[str, object]) -> None:
        """Write the candidate checkout's architecture map.

        The gate loads the candidate's map from the checkout it is about to
        verify, so the fixtures below commit only the module they are
        testing and leave the map update in the working tree; the inspected
        base..candidate diff then carries nothing but that module.
        """
        self.write(MODULE_MAP_PATH, json.dumps({
            "schema": MODULE_MAP_SCHEMA, "version": 1,
            "modules": [module_row(path, focused)
                        for path, focused in sorted(declarations.items())],
        }, indent=2) + "\n")

    def module_map(self, root, **kwargs):
        if Path(root) == self.repo:
            return load_architecture_module_map(root, **kwargs)
        return self.driver_map

    def scope(self, candidate: str) -> dict:
        return plan_release_impact(self.repo, self.base, candidate)

    def test_added_protected_module_is_gated_from_its_own_declaration(self):
        """The one accepted candidate declaration, named in the gate scope."""
        self.write(ADDED_MODULE, "ADDED = True\n")
        self.write_map({LIVE_MODULE: list(DRIVER_FOCUS),
                        ADDED_MODULE: list(ADDED_FOCUS)})
        candidate = self.commit("add a protected module", ADDED_MODULE)
        self.assertIsNone(declared_focus(self.driver_map, ADDED_MODULE))
        scope = self.scope(candidate)
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertEqual(scope["modules"], [
            "test_added_focus", "test_architecture_contract", "test_docs_consistency",
            "test_effect_gateway", "test_mission_contract", "test_sql_cost_patterns",
            "test_structure_ratchet"])
        self.assertEqual(scope["candidate_declared_protected_modules"],
                         [ADDED_MODULE])

    def test_added_protected_module_without_any_declaration_is_refused(self):
        """Declared in neither map: the unknown sentinel and an empty list.

        Neither is a declaration the gate can run, so the added protected
        path is still refused by name instead of deploying unproven.
        """
        self.write(ADDED_MODULE, "ADDED = True\n")
        candidate = self.commit("add a protected module", ADDED_MODULE)
        for label, declaration in (("unknown", UNKNOWN_DECLARATION),
                                   ("empty", [])):
            with self.subTest(declaration=label):
                self.write_map({LIVE_MODULE: list(DRIVER_FOCUS),
                                ADDED_MODULE: declaration})
                scope = self.scope(candidate)
                self.assertEqual(scope["kind"], "blocked", scope)
                self.assertIn(
                    f"{ADDED_MODULE}: focused_test_modules is unknown",
                    scope["missing"])
                self.assertNotIn("candidate_declared_protected_modules", scope)

    def test_candidate_cannot_shrink_a_declaration_the_driver_map_holds(self):
        """A path the driver map knows keeps the driver's two checks."""
        self.write(LIVE_MODULE, "VALUE = 2\n")
        self.write_map({LIVE_MODULE: list(CANDIDATE_FOCUS)})
        candidate = self.commit("change the live protected module", LIVE_MODULE)
        scope = self.scope(candidate)
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertEqual(scope["modules"], [
            "test_architecture_contract", "test_docs_consistency", "test_driver_boundary",
            "test_driver_focus", "test_effect_gateway", "test_mission_contract",
            "test_sql_cost_patterns", "test_structure_ratchet"])
        self.assertNotIn("test_candidate_focus", scope["modules"])
        self.assertNotIn("candidate_declared_protected_modules", scope)


class DisposableCommandDeclarationTest(unittest.TestCase):
    """Real committed additions; the deployed proof floor lives elsewhere."""

    git = ProtectedDeclarationScopeTest.git
    write = ProtectedDeclarationScopeTest.write
    commit = ProtectedDeclarationScopeTest.commit
    write_map = ProtectedDeclarationScopeTest.write_map
    module_map = ProtectedDeclarationScopeTest.module_map
    scope = ProtectedDeclarationScopeTest.scope
    live = "tools/postgres_deployed_scope_proof.py"
    added = "tools/postgres_added_scope_proof.py"

    def setUp(self):
        ProtectedDeclarationScopeTest.setUp(self)
        self.driver_temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.driver_temp.cleanup)
        driver = Path(self.driver_temp.name)
        (driver / "tests").mkdir()
        (driver / GATE_MANIFEST).write_text(json.dumps({"disposable_command_proofs": [self.live]}))
        self.enterContext(mock.patch("agentos.release_checks.DRIVER_ROOT", driver))
        self.write(self.live, "def prove(binaries): return {'passed': True}\n")
        self.write_registry(self.live)
        for name in ("test_gate_contracts", "test_test_impact", "test_driver_floor"):
            self.write(f"tests/{name}.py", "")
        self.base = self.commit("deployed command proof")

    def write_registry(self, *paths):
        self.write(GATE_MANIFEST, json.dumps({"disposable_command_proofs": list(paths)}))

    def add_proof(self):
        self.write(self.added, "def prove(binaries): raise AssertionError('candidate proof is red')\n")
        self.write_registry(self.live, self.added)

    def assert_blocked(self, candidate, detail):
        scope = self.scope(candidate)
        self.assertEqual(scope["kind"], "blocked", scope)
        self.assertIn(detail, str(scope))
        self.assertNotIn("candidate_declared_disposable_command_proofs", scope)

    def test_added_command_is_selected_and_its_real_failure_is_not_skipped(self):
        from tests.test_release_gate import load_runner
        import tools

        self.add_proof()
        candidate = self.commit("add registered proof")
        scope = self.scope(candidate)
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertEqual(scope["candidate_declared_disposable_command_proofs"], [self.added])
        self.assertIn(self.added, scope["modules"])
        runner = load_runner()
        with mock.patch.object(runner, "ROOT", self.repo), \
                mock.patch.object(runner, "postgres_binaries", return_value=self.repo), \
                mock.patch.object(tools, "__path__", [str(self.repo / "tools")]):
            result = unittest.TestResult()
            runner.CommandProof(self.added).run(result)
        self.addCleanup(sys.modules.pop, "tools.postgres_added_scope_proof", None)
        self.assertEqual(result.testsRun, 1)
        self.assertEqual(len(result.failures), 1)
        self.assertIn("candidate proof is red", result.failures[0][1])

    def test_added_proof_cannot_be_unregistered_or_only_declared_in_worktree(self):
        self.add_proof()
        self.write_registry(self.live)
        candidate = self.commit("add unregistered proof")
        self.assert_blocked(candidate, self.added)
        self.write_registry(self.live, self.added)
        self.assert_blocked(candidate, self.added)

    def test_existing_or_modified_script_cannot_gain_command_authority(self):
        self.write(self.added, "OLD = True\n")
        self.base = self.commit("existing unregistered script")
        for modified in (False, True):
            with self.subTest(modified=modified):
                self.write_registry(self.live, self.added)
                if modified:
                    self.write(self.added, "OLD = False\n")
                candidate = self.commit("declare existing script")
                self.assert_blocked(candidate, "candidate command proof was not added")

    def test_committed_registry_and_proof_must_match_current_checkout(self):
        self.add_proof()
        candidate = self.commit("add registered proof")
        for path in (self.added, GATE_MANIFEST):
            with self.subTest(path=path):
                original = (self.repo / path).read_bytes()
                (self.repo / path).write_bytes(original + b"\n")
                self.assert_blocked(candidate, "differs from committed candidate")
                (self.repo / path).write_bytes(original)

    def test_missing_script_and_declared_file_symlink_are_refused(self):
        self.write_registry(self.live, self.added)
        candidate = self.commit("register absent script")
        self.assert_blocked(candidate, "candidate command proof was not added")
        (self.repo / self.added).symlink_to(Path(self.live).name)
        candidate = self.commit("register symlink script")
        self.assert_blocked(candidate, "not a tracked regular file")

    def test_registry_removal_cannot_drop_deployed_proof_floor(self):
        self.add_proof()
        self.write_registry(self.added)
        self.assert_blocked(self.commit("remove deployed registration"), "removes deployed command proofs")

    def test_fifo_replacement_is_refused_without_reading_or_opening_it(self):
        self.add_proof()
        candidate = self.commit("add registered proof")
        entry = next(row for row in generate_manifest(self.repo, self.base, candidate).entries
                     if row.get("new_path") == self.added)
        file = self.repo / self.added
        file.unlink()
        os.mkfifo(file)
        with mock.patch.object(Path, "read_bytes") as read, mock.patch.object(Path, "open") as opened:
            with self.assertRaisesRegex(ValueError, "not a tracked regular file"):
                _candidate_proof_bytes(self.repo, self.added, entry)
        read.assert_not_called()
        opened.assert_not_called()

    def test_deleted_registry_or_deployed_script_is_refused(self):
        (self.repo / GATE_MANIFEST).unlink()
        self.assert_blocked(self.commit("delete manifest"), "not a tracked regular file")
        self.write_registry(self.live)
        (self.repo / self.live).unlink()
        self.assert_blocked(self.commit("delete deployed script"), "missing check: " + self.live)

    def test_renamed_registry_cannot_use_an_untracked_copy_as_its_declaration(self):
        self.git("mv", GATE_MANIFEST, "tests/renamed-gate.json")
        candidate = self.commit("rename registry")
        self.write_registry(self.live)
        self.assert_blocked(candidate, "not a tracked regular file")

    def test_invalid_command_paths_and_duplicates_are_refused(self):
        for path in ("tools/postgres_../../outside_proof.py", "/tools/postgres_bad_proof.py",
                     "tools/postgres_dir/nested_proof.py", "tools/postgres_x_proof.py --flag",
                     "tools/postgres_x;touch_proof.py", self.live, {"command": "true"}):
            with self.subTest(path=path):
                self.write_registry(self.live, path)
                self.assert_blocked(self.commit("invalid command declaration"), "invalid disposable_command_proofs")

    def test_candidate_support_cannot_narrow_existing_driver_obligations(self):
        self.add_proof()
        self.write(self.live, "def prove(binaries): return {'changed': True}\n")
        self.write("agentos/release_checks.py", f"SUPPORT_CHECKS = {{{self.live!r}: ({self.added!r},)}}\n")
        self.write_map({LIVE_MODULE: list(DRIVER_FOCUS),
                        "agentos/release_checks.py": ["test_driver_focus"]})
        self.driver_map = load_architecture_module_map(self.repo)
        for name in ("test_release_gate", "test_native_evidence"):
            self.write(f"tests/{name}.py", "")
        candidate = self.commit("candidate tries narrower support")
        with mock.patch.dict("agentos.release_checks.SUPPORT_CHECKS", {self.live: ("test_driver_floor",)}):
            scope = self.scope(candidate)
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertTrue({self.live, self.added, "test_driver_floor"} <= set(scope["modules"]))


if __name__ == "__main__":  # pragma: no cover - direct invocation
    unittest.main()
