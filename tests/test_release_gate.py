"""Disposable proof of focused selection, refusal, and receipt reuse."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos.deploy import DeployConfig, Deployer, DeployError, GATE, prospective_merge_authority
from agentos.release_checks import (SMOKE_CHECKS, candidate_scope, environment_identity, landing_coverage, record_landing_push,
                                    landing_receipt_path, record_landing_receipt, referenced_checks,
                                    test_references)
from tests.support import load_scaled, wait_until


def _alive(pid):
    """Whether ``pid`` still exists. A killed orphan is reaped by init at once."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True

ROOT = Path(__file__).resolve().parents[1]


def load_runner():
    spec = importlib.util.spec_from_file_location("release_gate_tool", ROOT / "tools/release_gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def proof_status(shard, name, exit_code=0, *, failures=(), **result):
    """One Fly shard row carrying a command proof's structured worker result."""
    from tools.release_gate import item_budget
    return {"shard": shard, "modules": [name], "status": ("PASS" if exit_code == 0 else "FAIL") + ":fly",
            "output_artifact": f"/evidence/{shard}.log", "proofs": [{
                "checks": [name], "exit_code": exit_code, "budget_seconds": item_budget([name]),
                "duration_seconds": 1.5, "classification": "passed" if exit_code == 0 else "unknown",
                "incomplete": False, "tests_run": 1, "failures": list(failures), "omitted_failures": 0,
                "infrastructure_blockers": [], "cleanup_errors": [], **result}]}


LATENCY_PROOF = "test_operator_board_latency.OperatorBoardLatencyTest.test_reference_reuse_follows_changed_inputs"
SECOND_LATENCY_PROOF = "test_operator_board_latency.OperatorBoardLatencyTest.test_provenance_only_and_legacy_ordering"
LATENCY_DEADLINE_MESSAGE = "bounded board proof exceeded its deadline"
# The traceback tests/test_operator_board_latency.py's deadline() raises.
LATENCY_TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "tests/test_operator_board_latency.py", line 21, in expired\n'
    f"    raise TimeoutError('{LATENCY_DEADLINE_MESSAGE}')\n"
    f"TimeoutError: {LATENCY_DEADLINE_MESSAGE}\n")


def red_with(name, detail):
    """One synthetic local worker red for ``name`` with its recorded failure."""
    return {"checks": [name], "exit_code": 1, "incomplete": False, "classification": "unknown",
            "failures": [{"test": "tests." + name, "detail": detail, "classification": "unknown"}]}


def latency_red(name):
    return red_with(name, LATENCY_TRACEBACK)


class LoadProofCleanupTest(unittest.TestCase):
    def test_cleanup_precedes_headroom_and_preserves_the_existing_refusal(self):
        from tools import postgres_load_proof as proof
        from tools import infra_watchdog as cleanup
        with tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT")) as temporary:
            root = Path(temporary)
            analytics, temp = root / "analytics", root / "s" / "t"
            analytics.mkdir()
            temp.mkdir(parents=True)
            now, gib = 1_800_000_000, 1024 ** 3
            for remaining in (20 * gib, 20 * gib - 1):
                with self.subTest(remaining=remaining):
                    stale = analytics / ".graphmart.sqlite3.release.tmp"
                    staging = temp / "agentos-prospective-release"
                    stale.write_bytes(b"x" * 123)
                    staging.mkdir()
                    (staging / "payload").write_bytes(b"y" * 321)
                    for entry in (stale, staging / "payload", staging):
                        os.utime(entry, (now - 90000, now - 90000))
                    events = []
                    def reclaim(**kwargs):
                        events.append("cleanup")
                        self.assertTrue(stale.exists())
                        self.assertTrue(staging.exists())
                        result = cleanup.cleanup_stale_temp(**kwargs)
                        self.assertEqual(result, (2, 444))
                        return result
                    def disk(path):
                        events.append("disk")
                        self.assertEqual(Path(path), temp)
                        self.assertFalse(stale.exists())
                        self.assertFalse(staging.exists())
                        return SimpleNamespace(free=remaining)
                    with contextlib.ExitStack() as stack:
                        for name, value in (("state_root", root), ("stale_temp_roots", [str(temp)])):
                            stack.enter_context(mock.patch.object(proof, name, return_value=value))
                        stack.enter_context(mock.patch.object(proof.tempfile, "gettempdir", return_value=str(temp)))
                        stack.enter_context(mock.patch.object(proof.time, "time", return_value=now))
                        stack.enter_context(mock.patch.object(proof, "held_paths", return_value=set()))
                        stack.enter_context(mock.patch.object(proof, "cleanup_stale_temp", side_effect=reclaim))
                        stack.enter_context(mock.patch.object(proof.shutil, "disk_usage", side_effect=disk))
                        database = stack.enter_context(mock.patch.object(proof, "disposable_postgres",
                            side_effect=RuntimeError("disposable database seam reached")))
                        message = ("disposable database seam reached" if remaining == 20 * gib
                                   else "fixture.insufficient_local_disk_headroom")
                        with self.assertRaisesRegex(RuntimeError, message):
                            proof.prove(root / "stub-postgres-binaries")
                        self.assertEqual(database.call_count, int(remaining == 20 * gib))
                    self.assertEqual(events, ["cleanup", "disk"])
                    self.assertIn("swept=2 bytes=444", (root / "infra-watchdog-actions.log").read_text())


class FocusedScopeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "agentos").mkdir()
        (self.root / "tests").mkdir()
        (self.root / "tools").mkdir()
        (self.root / "tools/postgres_http_context_proof.py").touch()
        self.mapping = self.root / "agentos/architecture_modules.json"
        self.mapping.write_text(json.dumps({"modules": [
            {"path": "agentos/example.py", "focused_test_modules": ["test_example"]}]}))
        self.trusted = {"modules": [
            {"path": "agentos/service.py", "focused_test_modules": ["test_example"]}]}
        self.enterContext(mock.patch(
            "agentos.test_impact.load_architecture_module_map",
            side_effect=lambda root: json.loads(self.mapping.read_text()) if root == self.root else self.trusted))
        self.enterContext(mock.patch("agentos.test_impact.test_references", return_value={}))
        for name in ("test_example", "test_structure_ratchet", "test_service_loop", "test_work_calibration",
                     "test_repository_observation", "test_invariants", "test_docs_consistency",
                     "test_merge_ratchet_reconciliation", "test_structure_ratchet_lane",
                     "test_architecture_contract", "test_mission_contract",
                     "test_effect_gateway", "test_sql_cost_patterns"):
            (self.root / "tests" / (name + ".py")).write_text("")

    def scope(self, path):
        manifest = SimpleNamespace(entries=[{"old_path": path, "new_path": path}], digest="digest")
        with mock.patch("agentos.test_impact.generate_manifest", return_value=manifest):
            return candidate_scope(self.root, "a" * 40, "b" * 40)

    def added(self, *paths):
        manifest = SimpleNamespace(entries=[{"new_path": path, "change_kind": "added"} for path in paths],
                                   digest="digest")
        with mock.patch("agentos.test_impact.generate_manifest", return_value=manifest):
            return candidate_scope(self.root, "a" * 40, "b" * 40)

    def test_a_new_test_covers_the_fixture_script_it_runs(self):
        # PR 1564 (2026-11-07): a new fixture run as a script by a new test
        # parked the merge, because only the driver's tests were read.
        (self.root / "tests/fixtures").mkdir()
        (self.root / "tests/fixtures/scripted.py").write_text("print('ok')\n")
        (self.root / "tests/test_scripted.py").write_text(
            'FIXTURE = ROOT / "tests" / "fixtures" / "scripted.py"\n')
        scope = self.added("tests/fixtures/scripted.py", "tests/test_scripted.py")
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertIn("test_scripted", scope["modules"])

    def test_a_fixture_no_test_names_stays_blocked(self):
        (self.root / "tests/fixtures").mkdir()
        (self.root / "tests/fixtures/scripted.py").write_text("print('ok')\n")
        (self.root / "tests/test_other.py").write_text('NAME = "other.py"\n')
        scope = self.added("tests/fixtures/scripted.py", "tests/test_other.py")
        self.assertEqual(scope["kind"], "blocked", scope)
        self.assertEqual(scope["missing"], ["tests/fixtures/scripted.py"])

    def test_a_test_module_covers_its_same_named_twin(self):
        # PR 1572 (2026-11-07): test_findability.py runs Path(__file__).with_suffix(".mjs").
        (self.root / "tests/test_twin.py").write_text('SCRIPT = Path(__file__).with_suffix(".mjs")\n')
        (self.root / "tests/test_twin.mjs").write_text("// rendered by test_twin.py\n")
        scope = self.added("tests/test_twin.mjs")
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertIn("test_twin", scope["modules"])
        (self.root / "tests/test_orphan.mjs").write_text("// no test module\n")
        self.assertEqual(self.added("tests/test_orphan.mjs")["missing"], ["tests/test_orphan.mjs"])

    def test_a_new_ios_ui_test_file_runs_the_ios_suites(self):
        # PRs 1701 and 1707: a new UI test file no suite named blocked the merge gate.
        for name in ("test_ios_theme", "test_ios_contract"):
            (self.root / "tests" / (name + ".py")).write_text("")
        scope = self.added("apps/ios/AgentOSUITests/NewScreenUITests.swift")
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertLessEqual({"test_ios_theme", "test_ios_contract"}, set(scope["modules"]))
        self.assertEqual(self.added("apps/ios/AgentOSUITests/notes.txt")["missing"],
                         ["apps/ios/AgentOSUITests/notes.txt"])

    def test_ios_payload_modules_select_the_ios_contract_only_where_it_exists(self):
        # PRs 1581 and 1585: payment routes and the review queue shape the iOS
        # payloads; the driver's import reach selects the contract proof.
        payload_modules = ("agentos/payment_routes.py", "agentos/review_queue.py")
        self.mapping.write_text(json.dumps({"modules": [
            {"path": path, "focused_test_modules": ["test_example"]} for path in payload_modules]}))
        for path in payload_modules:
            with self.subTest(path=path, contract=False):
                scope = self.scope(path)
                self.assertEqual(scope["kind"], "focused", scope)
                self.assertNotIn("test_ios_contract", scope["modules"])
        (self.root / "tests/test_ios_contract.py").write_text("")
        for path in payload_modules:
            with self.subTest(path=path, contract=True):
                scope = self.scope(path)
                self.assertEqual(scope["kind"], "focused", scope)
                self.assertIn("test_ios_contract", scope["modules"])

    def test_candidate_may_declare_coverage_for_the_tool_it_touches(self):
        (self.root / "tools/new_tool.py").touch()
        (self.root / "agentos/release_checks.py").write_text(
            'SUPPORT_CHECKS = {"tools/new_tool.py": ("test_example",), '
            '"agentos/service.py": ("test_bogus",)}\n')
        scope = self.scope("tools/new_tool.py")
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertIn("test_example", scope["modules"])

    def test_candidate_declarations_never_reach_protected_or_production_paths(self):
        (self.root / "agentos/release_checks.py").write_text(
            'SUPPORT_CHECKS = {"agentos/service.py": ("test_bogus",), "agentos/example.py": ("test_bogus",)}\n')
        for path in ("agentos/service.py", "agentos/example.py"):
            scope = self.scope(path)
            self.assertEqual(scope["kind"], "focused", scope)
            self.assertNotIn("test_bogus", scope["modules"])

    def test_unparseable_candidate_declarations_are_ignored(self):
        (self.root / "tools/new_tool.py").touch()
        (self.root / "agentos/release_checks.py").write_text("SUPPORT_CHECKS = compute()\n")
        self.assertEqual(self.scope("tools/new_tool.py")["kind"], "blocked")

    def test_mapped_change_selects_its_proof_and_the_repository_wide_lanes(self):
        self.assertEqual(self.scope("agentos/example.py")["modules"],
                         ["test_architecture_contract", "test_docs_consistency", "test_effect_gateway",
                          "test_example", "test_mission_contract", "test_sql_cost_patterns",
                          "test_structure_ratchet"])

    def test_baseline_edit_uses_its_contract_without_expanding_fixture_imports(self):
        references = {"support": {"tools/slopcheck_baselines.json"},
                      "test_unrelated": {"import:support.copy_repository_fixture"},
                      "tools/postgres_service_proof.py": {"import:support.copy_repository_fixture"}}
        with mock.patch("agentos.test_impact.test_references", return_value=references):
            scope = self.scope("tools/slopcheck_baselines.json")
        self.assertEqual(scope["modules"], ["test_architecture_contract", "test_docs_consistency",
                                            "test_effect_gateway", "test_merge_ratchet_reconciliation",
                                            "test_mission_contract", "test_sql_cost_patterns",
                                            "test_structure_ratchet", "test_structure_ratchet_lane"])

    def test_review_guard_does_not_force_full_suite(self):
        scope = self.scope("agentos/service.py")
        self.assertEqual(scope["kind"], "focused")
        self.assertIn("test_service_loop.ServiceLoopTest.test_wrong_digest_refused", scope["modules"])
        self.assertIn("test_example", scope["modules"])

    def test_candidate_cannot_replace_protected_driver_checks(self):
        self.mapping.write_text(json.dumps({"modules": [
            {"path": "agentos/service.py", "focused_test_modules": ["test_structure_ratchet"]}]}))
        self.assertIn("test_example", self.scope("agentos/service.py")["modules"])

    def test_unknown_coverage_is_not_filled_by_safety_or_conventional_tests(self):
        self.trusted["modules"][0]["focused_test_modules"] = {"status": "unknown"}
        self.assertEqual(self.scope("agentos/service.py")["kind"], "blocked")
        self.mapping.write_text(json.dumps({"modules": [
            {"path": "agentos/example.py", "focused_test_modules": {"status": "unknown"}}]}))
        self.assertEqual(self.scope("agentos/example.py")["kind"], "blocked")

    def test_deleted_protected_module_keeps_bound_base_checks(self):
        path = "agentos/runner/removed.py"
        (self.root / "tests/test_architecture_contract.py").touch()
        manifest = SimpleNamespace(entries=[{"old_path": path, "change_kind": "deleted"}], digest="d")
        history = json.dumps({"modules": [{"path": path, "focused_test_modules": ["test_example"]}]})
        with mock.patch("agentos.test_impact.generate_manifest", return_value=manifest), \
                mock.patch("agentos.test_impact._show", return_value=history) as read:
            scope = candidate_scope(self.root, "bound-base", "head")
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertIn("test_example", scope["modules"])
        read.assert_called_once_with(self.root, "bound-base", "agentos/architecture_modules.json")

    def test_deleted_unprotected_module_keeps_bound_base_checks(self):
        from agentos.release_checks import protected_path
        path = "agentos/removed_reader.py"
        self.assertFalse(protected_path(path))
        (self.root / "tests/test_architecture_contract.py").touch()
        manifest = SimpleNamespace(entries=[{"old_path": path, "change_kind": "deleted"}], digest="d")
        history = json.dumps({"modules": [{"path": path, "focused_test_modules": ["test_example"]}]})
        with mock.patch("agentos.test_impact.generate_manifest", return_value=manifest), \
                mock.patch("agentos.test_impact._show", return_value=history):
            scope = candidate_scope(self.root, "bound-base", "head")
        self.assertEqual(scope["kind"], "focused", scope)
        self.assertIn("test_example", scope["modules"])

    def test_deleted_module_without_base_coverage_still_blocks(self):
        path = "agentos/runner/removed.py"
        manifest = SimpleNamespace(entries=[{"old_path": path, "change_kind": "deleted"}], digest="d")
        with mock.patch("agentos.test_impact.generate_manifest", return_value=manifest), \
                mock.patch("agentos.test_impact._show", return_value='{"modules": []}'):
            self.assertEqual(candidate_scope(self.root, "base", "head")["kind"], "blocked")

    def test_added_protected_module_cannot_use_historical_fallback(self):
        path = "agentos/runner/added.py"
        manifest = SimpleNamespace(entries=[{"new_path": path, "change_kind": "added"}], digest="d")
        with mock.patch("agentos.test_impact.generate_manifest", return_value=manifest), \
                mock.patch("agentos.test_impact._show", side_effect=AssertionError("must not read fallback")):
            self.assertEqual(candidate_scope(self.root, "base", "head")["kind"], "blocked")

    def test_unknown_runtime_path_names_missing_proof(self):
        scope = self.scope("deploy/unknown.sh")
        self.assertEqual(scope["kind"], "blocked")
        self.assertEqual(scope["missing"], ["deploy/unknown.sh"])

    def test_changed_and_deleted_test_select_importing_consumers(self):
        references = {"test_example": set(), "test_invariants": {"import:tests.test_example"},
                      "test_docs_consistency": {"import:test_invariants.Helper"}}
        with mock.patch("agentos.test_impact.test_references", return_value=references):
            for deleted in (False, True):
                if deleted:
                    (self.root / "tests/test_example.py").unlink()
                scope = self.scope("tests/test_example.py")
                self.assertIn("test_invariants", scope["modules"])
                self.assertIn("test_docs_consistency", scope["modules"])

    def test_tool_mentions_and_imports_do_not_establish_behavioral_coverage(self):
        for reference in ("See tools/postgres_core_proof.py", "import:tools.postgres_core_proof"):
            with mock.patch("agentos.test_impact.test_references",
                            return_value={"test_example": {reference}}):
                self.assertEqual(self.scope("tools/postgres_core_proof.py")["kind"], "blocked")

    def test_missing_required_test_cannot_become_green(self):
        (self.root / "tests/test_example.py").unlink()
        self.assertEqual(self.scope("agentos/example.py")["kind"], "blocked")

    def test_docs_and_web_use_product_smoke_without_full_suite(self):
        self.assertIn("test_repository_observation", self.scope("README.md")["modules"])
        self.assertIn("test_work_calibration", self.scope("agentos/web/shared.js")["modules"])

    def test_a_runbook_edit_runs_the_runbook_check(self):
        # A Markdown file under docs/ is a corpus source, so it needs the corpus check.
        self.assertEqual(self.scope("docs/runbooks/release-hold.md")["kind"], "blocked")
        (self.root / "tests" / "test_corpus.py").write_text("")
        self.assertIn("test_corpus", self.scope("docs/runbooks/release-hold.md")["modules"])
        self.assertNotIn("test_runbooks", self.scope("docs/runbooks/release-hold.md")["modules"])
        (self.root / "tests" / "test_runbooks.py").write_text("")
        self.assertIn("test_runbooks", self.scope("docs/runbooks/release-hold.md")["modules"])
        self.assertNotIn("test_runbooks", self.scope("docs/OPERATIONS.md")["modules"])

    def test_inspection_failure_is_blocked_not_full(self):
        with mock.patch("agentos.test_impact.generate_manifest", side_effect=ValueError("bad tree")):
            result = candidate_scope(self.root, "base", "candidate")
        self.assertEqual(result["kind"], "blocked")
        self.assertIn("bad tree", result["detail"])

    def test_new_module_inventory_check_does_not_substitute_for_behavior(self):
        manifest = SimpleNamespace(entries=[{"new_path": "agentos/new.py", "change_kind": "added"}], digest="d")
        (self.root / "tests/test_architecture_contract.py").write_text("")
        with mock.patch("agentos.test_impact.generate_manifest", return_value=manifest):
            result = candidate_scope(self.root, "a", "b")
        self.assertEqual(result["kind"], "blocked")
        self.assertIn("agentos/new.py", result["missing"])


class ConsumerSelectionTest(unittest.TestCase):
    def test_real_shared_test_fixture_and_docstring_counterexamples(self):
        references = test_references(ROOT)
        self.assertIn("test_brain_trust", referenced_checks(references, "tests/test_brain.py"))
        self.assertNotIn("test_storage", referenced_checks(references, "tools/postgres_core_proof.py"))
        self.assertEqual(referenced_checks({"test_other": {"import:tests.test_brain_extra"}},
                                          "tests/test_brain.py"), set())

    def test_a_fixture_script_is_consumed_by_the_tests_that_name_it(self):
        references = {"test_runner": {"tests/fixtures/scripted.py"}, "test_bare": {"scripted.py"},
                      "test_unrelated": {"import:tests.fixtures"}}
        self.assertEqual(referenced_checks(references, "tests/fixtures/scripted.py"),
                         {"test_runner", "test_bare"})

    def test_helper_consumers_include_transitive_tests(self):
        references = {"support": {"import:tests.factories"}, "test_consumer": {"import:tests.support"},
                      "test_unrelated": {"other"}}
        self.assertEqual(referenced_checks(references, "tests/factories.py"), {"test_consumer"})

    def test_editing_a_test_class_does_not_change_an_imported_helper(self):
        references = {"test_consumer": {"import:tests.example.Helper"},
                      "test_subclass": {"import:tests.example.BehaviorTest"},
                      "test_module_import": {"import:tests.example"}}
        self.assertEqual(referenced_checks(references, "tests/example.py", exports={"BehaviorTest"}),
                         {"test_subclass", "test_module_import"})
        self.assertEqual(referenced_checks(references, "tests/example.py", exports={"Helper"}),
                         {"test_consumer", "test_module_import"})

    def test_instruction_and_asset_consumers_are_selected(self):
        references = test_references(ROOT)
        self.assertIn("test_prompt_registry", referenced_checks(
            references, ".claude/skills/agentos-deploy/SKILL.md"))
        self.assertIn("test_work_calibration", referenced_checks(
            references, "agentos/web/work.js"))

    def test_every_protected_production_path_has_trusted_declared_coverage(self):
        from agentos.release_checks import protected_path
        from agentos.architecture_contract import load_architecture_module_map
        for row in load_architecture_module_map(ROOT)["modules"]:
            if protected_path(row["path"]):
                self.assertIsInstance(row["focused_test_modules"], list, row["path"])
                self.assertTrue(row["focused_test_modules"], row["path"])


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.runner = load_runner()
        self.enterContext(mock.patch('tools.mac_gate.load_config', return_value=None))
        # Expected inner unittest failures are fixture output. The outer gate
        # must receive only this suite's own failure headers.
        self.enterContext(mock.patch('sys.stderr', new_callable=io.StringIO))

    def test_plan_prints_this_checkouts_release_plan_and_runs_nothing(self):
        """The deploy driver runs ``--plan`` inside the candidate worktree so
        the candidate's own declarations judge its coverage. Blocked or
        focused, the plan is printed and the exit is 0: the scope's kind is
        the verdict and the driver reads it from the last stdout line."""
        for scope in ({"kind": "focused", "reason": "declared_behavior_checks",
                       "base_commit": "a" * 40, "modules": ["test_routing_ledger"]},
                      {"kind": "blocked", "reason": "focused_proof_missing",
                       "missing": ["agentos/rate_card.json"]}):
            with self.subTest(scope["kind"]), \
                    mock.patch.object(self.runner.subprocess, "check_output", return_value="b" * 40 + "\n") as head, \
                    mock.patch.object(self.runner.subprocess, "run",
                                      side_effect=AssertionError("--plan runs no check")), \
                    mock.patch.object(self.runner, "isolated_check",
                                      side_effect=AssertionError("--plan runs no check")), \
                    mock.patch.object(self.runner, "candidate_scope", return_value=scope) as planned, \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(self.runner.main(["--plan", "--base", "a" * 40]), 0)
            self.assertEqual(head.call_args.args[0], ["git", "rev-parse", "HEAD"])
            self.assertEqual(head.call_args.kwargs["cwd"], self.runner.ROOT)
            self.assertEqual(planned.call_args.args, (self.runner.ROOT, "a" * 40, "b" * 40))
            self.assertEqual(json.loads(out.getvalue().strip().splitlines()[-1]), {
                "schema": "agentos.release-plan.v1", "commit": "b" * 40,
                "declarations_commit": "b" * 40, "base_commit": "a" * 40, "scope": scope})
        with mock.patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as refused:
            self.runner.main(["--plan"])
        self.assertEqual(refused.exception.code, 2, "--plan without --base is a usage error")

    @staticmethod
    def _green_shard(seen: dict):
        """A Fly shard stub that records the checks it was given and writes a green verdict.

        Every command proof gets its own shard with its structured worker result.
        """
        def shard(argv, **options):
            checks = [argv[i + 1] for i, value in enumerate(argv) if value in ("--release-check", "--gate-module")]
            seen.setdefault("checks", []).extend(checks)
            seen["argv"] = argv
            Path(argv[argv.index("--verdict-path") + 1]).write_text(json.dumps({
                "schema": "agentos.gate-verdict.v1", "passed": True, "complete": True,
                "failed_modules": [], "wedged_modules": [], "fly_reconciliation_complete": True,
                "shard_status": [proof_status(index, name) for index, name in enumerate(checks, 1)
                                 if name.startswith("tools/")]}))
            return subprocess.CompletedProcess(argv, 0)
        return shard

    @contextlib.contextmanager
    def _focused_landing(self, scope, shard):
        """Run the focused landing gate with a stubbed Fly shard; yield (code, verdict, directory, launched)."""
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"AGENTOS_VERIFICATION_CONTAINED": "0"}), \
                mock.patch.object(self.runner.subprocess, "check_output", return_value="b" * 40), \
                mock.patch.object(self.runner.subprocess, "run", side_effect=shard) as launched, \
                mock.patch.object(self.runner, "candidate_scope", return_value=scope), \
                mock.patch("agentos.verification_preflight.hazardous_test_modules", return_value={"test_hazard"}), \
                mock.patch.object(self.runner, "release_checks", side_effect=lambda checks, *a, **k: (
                    [{"checks": checks, "exit_code": 0, "incomplete": False}], False)), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            path = Path(directory) / "verdict.json"
            code = self.runner.main(["--focused", "--base", "a" * 40, "--fly-image", "bound-image",
                                     "--verdict-path", str(path)])
            yield code, json.loads(path.read_text()), Path(directory), launched

    def test_landing_runs_deferred_proofs_on_shards_and_records_observed_checks(self):
        selected = ["test_example", "tools/postgres_work_query_proof.py",
                    "tools/postgres_acceptance_proof.py", "tools/postgres_load_proof.py",
                    "test_hazard", *SMOKE_CHECKS]
        native = ["tools/postgres_work_query_proof.py", "test_hazard"]
        seen = {}
        scope = {"kind": "focused", "modules": selected, "paths": ["agentos/storage/jobs.py"]}
        with self._focused_landing(scope, self._green_shard(seen)) as (code, verdict, directory, launched):
            receipt = record_landing_receipt(directory, candidate="b" * 40, tree="tree", base_commit="a" * 40,
                verdict=verdict, exit_code=code, python=sys.executable)
        self.assertEqual(code, 0)
        # The registered proof gets its own Machine run; the hazard batches.
        self.assertEqual(launched.call_count, 2)
        # The passes start at the same time, so their launch order is not fixed.
        self.assertEqual(sorted(seen["checks"]), sorted(native))
        row = next(row for row in verdict["checks"] if row["checks"] == native[:1])
        self.assertEqual((row["placement"], row["exit_code"], row["budget_seconds"]),
                         ("fly", 0, self.runner.CHECK_SECONDS))
        self.assertIn("--fly-image", seen["argv"])
        self.assertTrue(set(native) <= set(receipt["result"]["covered_checks"]))
        self.assertTrue(set(SMOKE_CHECKS) - {"tools/postgres_cli_startup_proof.py"}
                        <= set(receipt["result"]["covered_checks"]))
        # Contained-verification proofs stay deferred to the Mac deploy gate.
        self.assertEqual(sorted(verdict["deferred_checks"]),
                         ["tools/postgres_acceptance_proof.py", "tools/postgres_cli_startup_proof.py",
                          "tools/postgres_load_proof.py"])
        self.assertNotIn("tools/postgres_acceptance_proof.py", receipt["result"]["covered_checks"])

    def test_landing_defers_postgres_proofs_unless_storage_changed(self):
        # Owner ruling 2026-10-13: the release gate owns the Postgres proofs;
        # a landing runs them only for storage changes (or an unknown change set).
        selected = ["test_example", "tools/postgres_work_query_proof.py", "test_hazard", *SMOKE_CHECKS]
        proof = "tools/postgres_work_query_proof.py"
        cases = ((["tools/operator.py", "docs/OPERATIONS.md"], ["test_hazard"]),
                 (["agentos/storage/jobs.py"], [proof, "test_hazard"]),
                 ([proof], [proof, "test_hazard"]),
                 (None, [proof, "test_hazard"]))
        for changed, expect_native in cases:
            scope = {"kind": "focused", "modules": selected}
            if changed is not None:
                scope["paths"] = changed
            seen = {}
            with self.subTest(changed=changed), self._focused_landing(scope, self._green_shard(seen)) as (code, verdict, _, _):
                self.assertEqual(code, 0)
                self.assertEqual(sorted(seen["checks"]), sorted(expect_native))
                self.assertEqual(proof in set(verdict["deferred_checks"]), proof not in expect_native)

    def test_selected_product_smoke_runs_at_landing_and_remains_deploy_smoke(self):
        for defer in ([], ["--defer-native"]):
            with self.subTest(options=defer), \
                    mock.patch.dict(os.environ, {"AGENTOS_VERIFICATION_CONTAINED": "0"}), \
                    mock.patch.object(self.runner, "release_checks", return_value=(
                        [{"checks": ["test_product_smoke"], "exit_code": 0, "incomplete": False}], False)) as run, \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(self.runner.main(["--focused", "--gate-module", "test_product_smoke", *defer]), 0)
            self.assertEqual(run.call_args.args[0], ["test_product_smoke"])
        self.assertIn("test_product_smoke", SMOKE_CHECKS)
        with mock.patch.object(self.runner, "isolated_check", return_value={
                "checks": list(SMOKE_CHECKS), "exit_code": 0, "incomplete": False}) as smoke, \
                mock.patch.object(self.runner, "release_checks", return_value=([], False)), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(self.runner.main(["--gate-module", "test_product_smoke"]), 0)
        self.assertEqual(smoke.call_args_list,
                         [mock.call([name], self.runner.SMOKE_SECONDS) for name in SMOKE_CHECKS])

    def _smoke_gate(self, codes):
        """Run the deploy gate with each smoke attempt's exit code given in call order."""
        calls, pending = [], {name: list(values) for name, values in codes.items()}
        def isolated(checks, seconds, *args, **kwargs):
            calls.append(checks)
            code = pending[checks[0]].pop(0) if pending.get(checks[0]) else 0
            return {"checks": checks, "exit_code": code, "incomplete": False}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "verdict.json"
            with mock.patch.object(self.runner, "isolated_check", side_effect=isolated), \
                    mock.patch.object(self.runner, "release_checks", return_value=(
                        [{"checks": ["test_example"], "exit_code": 0, "incomplete": False}], False)) as pool, \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                code = self.runner.main(["--gate-module", "test_example", "--verdict-path", str(path)])
            return code, json.loads(path.read_text()), calls, pool, out.getvalue()

    def test_each_smoke_check_is_its_own_blocking_row(self):
        digest = "test_service_loop.ServiceLoopTest.test_wrong_digest_refused"
        self.assertEqual(set(SMOKE_CHECKS), {"test_product_smoke", "test_release_mission",
                                             "tools/postgres_cli_startup_proof.py", digest})
        for red in ("test_product_smoke", "tools/postgres_cli_startup_proof.py", digest):
            with self.subTest(red=red):
                code, verdict, calls, pool, _ = self._smoke_gate({red: [1]})
                self.assertEqual(code, 2)
                self.assertFalse(verdict["passed"])
                # Only the red check is named; a red check is never retried.
                self.assertEqual(verdict["failed_modules"], [red])
                self.assertEqual(calls, [[name] for name in SMOKE_CHECKS])
                pool.assert_not_called()
                self.assertNotIn("smoke_retries", verdict)

    def test_red_mission_demo_never_reds_the_digest_safety_test(self):
        code, verdict, calls, _, _ = self._smoke_gate({"test_release_mission": [1, 1]})
        self.assertEqual(code, 2)
        self.assertEqual(verdict["failed_modules"], ["test_release_mission"])
        rows = {row["checks"][0]: row for row in verdict["checks"]}
        self.assertEqual(rows["test_service_loop.ServiceLoopTest.test_wrong_digest_refused"]["exit_code"], 0)
        self.assertEqual(rows["tools/postgres_cli_startup_proof.py"]["exit_code"], 0)
        # Exactly one retry, reported on the row and in the verdict.
        self.assertEqual(calls.count(["test_release_mission"]), 2)
        self.assertEqual(rows["test_release_mission"]["retry"]["rescued"], False)
        self.assertEqual(rows["test_release_mission"]["retry"]["first_attempt"]["exit_code"], 1)
        self.assertEqual(verdict["smoke_retries"], ["test_release_mission"])

    def test_mission_demo_passing_its_one_retry_passes_and_is_reported(self):
        code, verdict, calls, pool, out = self._smoke_gate({"test_release_mission": [1, 0]})
        self.assertEqual(code, 0)
        self.assertTrue(verdict["passed"])
        self.assertEqual(calls.count(["test_release_mission"]), 2)
        pool.assert_called_once()
        row = next(row for row in verdict["checks"] if row["checks"] == ["test_release_mission"])
        self.assertEqual(row["exit_code"], 0)
        self.assertEqual(row["retry"]["rescued"], True)
        self.assertEqual(row["retry"]["first_attempt"]["exit_code"], 1)
        self.assertEqual(verdict["smoke_retries"], ["test_release_mission"])
        self.assertIn("Retrying test_release_mission once", out)
        receipt_rows = [row for row in verdict["checks"] if "test_release_mission" in row["checks"]]
        self.assertEqual(len(receipt_rows), 1)

    def test_blocked_demo_retry_cannot_erase_the_first_red(self):
        def isolated(checks, seconds, *args, **kwargs):
            if checks == ["test_release_mission"]:
                isolated.attempts += 1
                if isolated.attempts == 2:
                    return {"checks": checks, "exit_code": 75, "incomplete": False,
                            "infrastructure_blockers": [{"reason": "fixture", "retryable": True}]}
                return {"checks": checks, "exit_code": 1, "incomplete": False}
            return {"checks": checks, "exit_code": 0, "incomplete": False}
        isolated.attempts = 0
        with mock.patch.object(self.runner, "isolated_check", side_effect=isolated), \
                mock.patch.object(self.runner, "release_checks") as pool, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(self.runner.main(["--gate-module", "test_example"]), 2)
        self.assertEqual(isolated.attempts, 2)
        pool.assert_not_called()

    def test_six_batched_proofs_attribute_and_rerun_only_the_failed_proof(self):
        from tools import test_gate
        checks = [f"tools/proof_{index}.py" for index in range(6)]
        failed = checks[2]
        # Include the real unittest header, which used to name CommandProof.runTest.
        with mock.patch.object(self.runner.CommandProof, "runTest", side_effect=AssertionError("proof failed")), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(self.runner.run_checks([failed]), 1)
        header = stderr.getvalue()
        for code in (1, 124):
            with self.subTest(exit_code=code), tempfile.TemporaryDirectory() as directory:
                batches = []
                def dispatch(argv, **kwargs):
                    batch = [argv[i + 1] for i, value in enumerate(argv) if value == "--release-check"]
                    batches.append(batch)
                    rows = [{"checks": [name], "exit_code": code if len(batch) > 1 and name == failed else 0}
                            for name in batch]
                    with mock.patch("tools.release_gate.focused_checks", return_value=rows), \
                            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
                        result = test_gate.main(["--release-worker", *batch])
                    output = stdout.getvalue() + (header if code == 1 and result else "")
                    implicated, _ = test_gate._attribute_group_failures(test_gate._failing_test_ids(output), batch)
                    Path(argv[argv.index("--verdict-path") + 1]).write_text(json.dumps({
                        "passed": result == 0, "complete": True, "failed_modules": sorted(implicated) if result else [],
                        "wedged_modules": []}))
                    return subprocess.CompletedProcess(argv, result)
                path = Path(directory) / "verdict.json"
                with mock.patch.dict(os.environ, {"AGENTOS_VERIFICATION_CONTAINED": "0"}), \
                        mock.patch.object(self.runner.subprocess, "run", side_effect=dispatch), \
                        mock.patch.object(self.runner, "release_checks", return_value=([], False)), \
                        mock.patch("sys.stdout", new_callable=io.StringIO):
                    result = self.runner.main(["--focused", *(flag for name in checks for flag in ("--gate-module", name)),
                                               "--verdict-path", str(path)])
                verdict = json.loads(path.read_text())
                self.assertEqual(batches, [checks, [failed]])
                self.assertEqual(verdict["rerun"]["first_attempt"]["failed_modules"], [failed])
                # A passing rerun cannot erase a red that was no latency deadline.
                self.assertEqual(verdict["failed_modules"], [failed])
                self.assertEqual(verdict["rerun"]["rescued"], [])
                self.assertEqual(result, 2)

    def test_native_passes_run_together_and_keep_their_row_order(self):
        whole, proof, bounded = "test_whole", "tools/postgres_work_query_proof.py", "test_bounded.Case.test_x"
        started = threading.Barrier(3, timeout=10)

        def shard(checks, options, **kwargs):
            started.wait()  # Every pass must be running before any returns.
            return [{"checks": checks, "pass": "bounded" if kwargs.get("release") else "whole"}]

        def proofs(names, options, **kwargs):
            started.wait()
            return [{"checks": names, "pass": "proof"}]

        with mock.patch.object(self.runner, "partition_checks", return_value=([whole], [proof, bounded])), \
                mock.patch.object(self.runner, "fly_command_proofs", return_value=[proof]), \
                mock.patch.object(self.runner, "shard_checks", side_effect=shard), \
                mock.patch.object(self.runner, "fly_proof_checks", side_effect=proofs):
            rows = self.runner.native_shard_checks([whole, proof, bounded], [])
            self.assertEqual([row["pass"] for row in rows], ["whole", "proof", "bounded"])
            # The comparison switch restores one pass after another.
            order = []
            sequential = lambda checks, options, **kwargs: order.append(checks) or [{"checks": checks}]
            with mock.patch.dict(os.environ, {self.runner.SEQUENTIAL_VAR: "1"}), \
                    mock.patch.object(self.runner, "shard_checks", side_effect=sequential), \
                    mock.patch.object(self.runner, "fly_proof_checks", side_effect=sequential):
                self.runner.native_shard_checks([whole, proof, bounded], [])
            self.assertEqual(order, [[whole], [proof], [bounded]])

    def test_a_failed_pass_stops_the_other_passes_children(self):
        def broken():
            raise RuntimeError("pass broke")
        release = threading.Event()
        with mock.patch.object(self.runner, "stop_children", side_effect=release.set) as stop:
            with self.assertRaises(RuntimeError):
                self.runner.concurrently(broken, lambda: release.wait(10))
        stop.assert_called_once_with()

    def test_unregistered_whole_hazard_uses_bounded_release_worker(self):
        from tools import test_gate
        # A live module may later become registered; this case models an
        # explicitly unregistered hazard, independent of repository census.
        name = "test_unregistered_hazard_fixture"
        with mock.patch.object(self.runner, "shard_checks", return_value=[]) as shard:
            self.runner.native_shard_checks([name], [])
        shard.assert_called_once_with([name], [], release=True)
        with mock.patch.dict(os.environ, {"FLY_API_TOKEN": "fixture"}), \
                mock.patch("tools.mac_gate.load_config", return_value=None), \
                mock.patch("agentos.verification_preflight.hazardous_test_modules", return_value=frozenset({name})), \
                mock.patch.object(test_gate, "_run_offloaded_gate", return_value=0) as dispatch:
            self.assertEqual(test_gate.main(["--release-check", name, "--fly-candidate", "a" * 40,
                "--fly-image", "registry.example/gate@sha256:" + "b" * 64,
                "--fly-app", "app", "--fly-region", "iad"]), 0)
        self.assertEqual(dispatch.call_args.kwargs["shards"], [[name]])
        self.assertTrue(dispatch.call_args.kwargs["bounded_release"])

    def test_native_shard_cli_rejects_missing_transport_and_local_fallback(self):
        from tools import test_gate
        for options in ([], ["--fly-allow-local-fallback"]):
            with mock.patch("sys.stdout", new_callable=io.StringIO), \
                    mock.patch("sys.stderr", new_callable=io.StringIO), \
                    mock.patch.object(test_gate, "_run_offloaded_gate") as dispatch:
                self.assertEqual(test_gate.main(["--release-check", "tools/postgres_service_proof.py", *options]), 75)
                dispatch.assert_not_called()

    def test_native_worker_keeps_proof_budgets_and_serial_isolation(self):
        from tools import test_gate
        checks = ["tools/postgres_work_query_proof.py", "tools/postgres_operator_rows_proof.py"]
        with mock.patch("tools.release_gate.focused_checks", return_value=[{"exit_code": 0}]) as run, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(test_gate.main(["--release-worker", *checks]), 0)
        run.assert_called_once_with(checks)
        rows = self.runner.native_shard_checks
        with mock.patch.object(self.runner, "shard_checks", return_value=[]) as shard, \
                mock.patch.object(self.runner, "fly_proof_checks", return_value=[]) as proofs:
            rows(checks, ["--fly-image", "image"])
        # Registered proofs never share a Machine, so the serial one is isolated too.
        shard.assert_not_called()
        proofs.assert_called_once_with(checks, ["--fly-image", "image"], artifact_root=None)
        # A contained proof keeps its host restriction: it is never a Fly proof.
        self.assertEqual(self.runner.fly_command_proofs(["tools/postgres_service_proof.py"]), [])

    def test_a_finished_proof_leaves_nothing_for_the_next_on_a_shared_machine(self):
        """Real processes: packed proofs run one after another on one Machine."""
        script = (
            "import os, pathlib, subprocess, sys\n"
            "roots = [os.environ['HOME'], os.environ['TMPDIR'], os.environ['AGENTOS_STATE_ROOT']]\n"
            "seen = [str(p) for p in pathlib.Path(os.environ['TMPDIR']).iterdir() if p.name == 'leftover']\n"
            "pathlib.Path(os.environ['TMPDIR'], 'leftover').write_text('from an earlier proof')\n"
            "stray = subprocess.Popen(['/bin/sleep', '300'])\n"
            "pathlib.Path(sys.argv[1]).write_text(repr((roots, seen, stray.pid)))\n")
        real_popen = subprocess.Popen
        records = []
        with tempfile.TemporaryDirectory() as directory:
            def run_script(argv, **kwargs):
                out = Path(directory) / f"run-{len(records)}.txt"
                records.append(out)
                return real_popen([sys.executable, "-c", script, str(out)], **kwargs)
            with mock.patch.object(self.runner.subprocess, "Popen", side_effect=run_script), \
                    mock.patch.object(self.runner.release_browser_proof, "prepare", return_value=None), \
                    mock.patch.object(self.runner.release_browser_proof, "environment", return_value={}):
                first = self.runner.budgeted_check(["tools/postgres_a_proof.py"], 30)
                (roots_a, seen_a, stray_a) = eval(records[0].read_text())
                # The first proof's stray child is gone before the second starts.
                wait_until(lambda: not _alive(stray_a), describe="stray child survived its proof")
                second = self.runner.budgeted_check(["tools/postgres_b_proof.py"], 30)
                (roots_b, seen_b, stray_b) = eval(records[1].read_text())
            wait_until(lambda: not _alive(stray_b), describe="stray child survived its proof")
        self.assertEqual((first["budget_seconds"], second["budget_seconds"]), (30, 30))
        # Fresh home, temporary and state folders: nothing written by the first is visible.
        self.assertEqual(seen_b, [])
        self.assertTrue(set(roots_a).isdisjoint(roots_b))
        self.assertFalse(any(Path(root).exists() for root in roots_a))

    def test_native_proofs_batch_except_serial_and_whole_modules(self):
        proofs = ["tools/proof_%d.py" % index for index in range(20)]
        serial = "tools/postgres_operator_rows_proof.py"
        with mock.patch.object(self.runner, "shard_checks", return_value=[]) as shard, \
                mock.patch.object(self.runner, "fly_proof_checks", return_value=[]) as registered:
            self.runner.native_shard_checks([*proofs, serial, "test_service_loop"],
                ["--fly-allow-local-fallback", "--fly-image", "image"])
        self.assertEqual(shard.call_args_list, [
            mock.call(["test_service_loop"], ["--fly-image", "image"], require_fly=True),
            mock.call(proofs, ["--fly-image", "image"], release=True)])
        registered.assert_called_once_with([serial], ["--fly-image", "image"], artifact_root=None)

    def test_unavailable_native_checks_defer_but_real_failures_block_landing(self):
        native = ["tools/postgres_work_query_proof.py", "test_service_loop"]
        for code in (75, 1):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory, \
                    mock.patch.dict(os.environ, {"AGENTOS_VERIFICATION_CONTAINED": "0"}), \
                    mock.patch.object(self.runner.subprocess, "check_output", return_value="b" * 40), \
                    mock.patch.object(self.runner, "candidate_scope", return_value={
                        "kind": "focused", "modules": ["test_example", *native]}), \
                    mock.patch("agentos.verification_preflight.hazardous_test_modules", return_value={"test_service_loop"}), \
                    mock.patch.object(self.runner, "native_shard_checks", return_value=[{
                        "checks": native, "exit_code": code, "incomplete": False,
                        "failed_modules": [] if code == 75 else native, "wedged_modules": [],
                        "infrastructure_blockers": [{"reason": "fly_unavailable"}] if code == 75 else []}]), \
                    mock.patch.object(self.runner, "release_checks", return_value=(
                        [{"checks": ["test_example"], "exit_code": 0, "incomplete": False}], False)), \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                path = Path(directory) / "verdict.json"
                result = self.runner.main(["--focused", "--base", "a" * 40, "--verdict-path", str(path)])
                verdict = json.loads(path.read_text())
                receipt = record_landing_receipt(Path(directory), candidate="b" * 40, tree="tree",
                    base_commit="a" * 40, verdict=verdict, exit_code=result, python=sys.executable)
                self.assertEqual(result, 0 if code == 75 else 2)
                if code == 75:
                    self.assertEqual(verdict["deferred_checks"], native)
                    self.assertEqual(verdict["executed_checks"], ["test_example"])
                    self.assertEqual(receipt["result"]["covered_checks"], ["test_example"])
                else:
                    self.assertFalse(receipt["result"]["passed"])

    def test_whole_native_module_cannot_use_bounded_cli_or_local_fallback(self):
        from tools import test_gate
        with mock.patch("sys.stderr", new_callable=io.StringIO), mock.patch.object(test_gate, "run_gate") as run:
            self.assertEqual(test_gate.main(["--release-check", "test_service_loop"]), 75)
            self.assertEqual(test_gate.main(["--gate-module", "test_service_loop", "--fly-required"]), 75)
            run.assert_not_called()

    def test_the_large_history_rehearsal_gets_its_own_longer_budget(self):
        # 2026-11-23: on the busy core the operator rows proof ran past the
        # 600 s extended budget; it counts statements, so it gets more time.
        self.assertEqual(self.runner.item_budget(["tools/postgres_operator_rows_proof.py"]), 1500)
        self.assertEqual(self.runner.item_budget(["tools/postgres_service_proof.py"]),
                         self.runner.EXTENDED_CHECK_SECONDS)
        self.assertEqual(self.runner.item_budget(["test_storage"]), self.runner.CHECK_SECONDS)

    def test_whole_native_module_runs_past_item_budget_without_timeout(self):
        from tools import test_gate
        calls = []
        def complete(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, "", "")
        with mock.patch.object(test_gate.subprocess, "run", side_effect=complete), \
                mock.patch.object(test_gate, "_measurement_command", return_value=["unbounded-module"]):
            verdict = test_gate._execute_module_group(("test_service_loop",),
                python=sys.executable, shard=1, source="fly")
        self.assertTrue(verdict.passed)
        self.assertEqual(calls[0][0], ["unbounded-module"])
        self.assertNotIn("timeout", calls[0][1])
        def shard(argv, **kwargs):
            self.assertIn("--fly-required", argv)
            self.assertIn("--gate-module", argv)
            self.assertNotIn("--release-check", argv)
            Path(argv[argv.index("--verdict-path") + 1]).write_text(json.dumps({
                "passed": True, "complete": True, "failed_modules": [], "wedged_modules": []}))
            return subprocess.CompletedProcess(argv, 0)
        with mock.patch.object(self.runner.subprocess, "run", side_effect=shard), \
                mock.patch.object(self.runner.time, "monotonic", side_effect=[0, 361]):
            rows = self.runner.native_shard_checks(["test_service_loop"], [])
        self.assertEqual(rows[0]["exit_code"], 0)
        self.assertEqual(rows[0]["duration_seconds"], 361)
        self.assertIsNone(rows[0]["budget_seconds"])

    def test_zero_exit_without_a_complete_native_shard_verdict_cannot_pass(self):
        with mock.patch.object(self.runner.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            rows = self.runner.native_shard_checks(["tools/postgres_service_proof.py"], [])
        self.assertEqual(rows[0]["exit_code"], 75)
        self.assertEqual(rows[0]["infrastructure_blockers"][0]["reason"], "native_shard_verdict_unconfirmed")

    def test_fly_worker_uses_the_bounded_native_runner_instead_of_unittest_loading(self):
        from tools import test_gate
        proof = "tools/postgres_service_proof.py"
        with mock.patch.object(test_gate.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run, \
                mock.patch("agentos.verification_preflight.hazardous_test_modules", return_value=set()):
            verdict = test_gate._execute_module_group((proof,), python=sys.executable, shard=1, source="fly", bounded_release=True)
        self.assertTrue(verdict.passed)
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--release-worker") + 1], "--result-path")
        self.assertEqual(argv[-1], proof)
        self.assertNotIn("--budget-seconds", argv)

    def test_native_cli_dispatches_only_the_exact_requested_proof(self):
        from tools import test_gate
        proof = "tools/postgres_service_proof.py"
        with mock.patch.dict(os.environ, {"FLY_API_TOKEN": "fixture"}), \
                mock.patch.object(test_gate, "_run_offloaded_gate", return_value=0) as dispatch, \
                mock.patch("tools.mac_gate.load_config", return_value=None):
            self.assertEqual(test_gate.main(["--release-check", proof, "--fly-candidate", "a" * 40,
                "--fly-image", "registry.fly.io/fixture@sha256:" + "b" * 64,
                "--fly-app", "fixture", "--fly-region", "ord"]), 0)
        self.assertEqual(dispatch.call_args.kwargs["shards"], [[proof]])
        self.assertTrue(dispatch.call_args.kwargs["bounded_release"])
        self.assertFalse(dispatch.call_args.kwargs["config"].allow_local_fallback)

    def test_native_cli_packs_registered_proofs_by_budget_and_batches_the_rest(self):
        from tools import test_gate
        methods = ["test_service_loop.ServiceLoopTest.test_wrong_digest_refused",
                   "test_service_loop.ServiceLoopTest.test_other"]
        proofs = ["tools/postgres_service_proof.py", "tools/postgres_operator_rows_proof.py"]
        with mock.patch.dict(os.environ, {"FLY_API_TOKEN": "fixture"}), \
                mock.patch.object(test_gate, "_run_offloaded_gate", return_value=0) as dispatch, \
                mock.patch("tools.mac_gate.load_config", return_value=None):
            self.assertEqual(test_gate.main([*(item for check in [proofs[0], *methods, proofs[1]]
                                               for item in ("--release-check", check)),
                "--fly-candidate", "a" * 40, "--fly-image", "registry.fly.io/fixture@sha256:" + "b" * 64,
                "--fly-app", "fixture", "--fly-region", "ord"]), 0)
        # Two proofs fit four Machines one each; the longest budget is placed first.
        self.assertEqual(dispatch.call_args.kwargs["shards"], [methods, [proofs[1]], [proofs[0]]])
        self.assertTrue(dispatch.call_args.kwargs["bounded_release"])
        self.assertEqual(dispatch.call_args.kwargs["max_machines"], self.runner.POOL_WORKERS)
        self.assertEqual(dict(dispatch.call_args.kwargs["config"].proof_budgets),
                         {proofs[0]: 600, proofs[1]: 1500})

    def test_proofs_pack_on_at_most_the_worker_count_balanced_by_budget(self):
        from tools import test_gate
        names = [f"tools/postgres_{index}_proof.py" for index in range(9)]
        budgets = {name: 300 for name in names}
        budgets[names[4]] = 1500
        groups = test_gate.pack_proofs(names, budgets, 4)
        self.assertEqual(len(groups), 4)
        self.assertEqual(sorted(name for group in groups for name in group), sorted(names))
        # The long proof runs alone; the eight short ones share three Machines.
        self.assertIn([names[4]], groups)
        self.assertEqual(sorted(len(group) for group in groups), [1, 2, 3, 3])
        for group in groups:
            self.assertEqual(group, sorted(group, key=names.index))
        self.assertEqual(test_gate.pack_proofs(names[:2], budgets, 4), [[names[0]], [names[1]]])
        self.assertEqual(test_gate.pack_proofs([], budgets, 4), [])

    def test_whole_native_cli_dispatches_unbounded_without_local_fallback(self):
        from tools import test_gate
        with mock.patch.dict(os.environ, {"FLY_API_TOKEN": "fixture"}), \
                mock.patch.object(test_gate, "run_gate", return_value=0) as run, \
                mock.patch("tools.mac_gate.load_config", return_value=None):
            options = ["--gate-module", "test_service_loop", "--fly-required", "--fly-candidate", "a" * 40,
                "--fly-image", "registry.fly.io/fixture@sha256:" + "b" * 64, "--fly-app", "fixture", "--fly-region", "ord"]
            self.assertEqual(test_gate.main(options), 0)
            self.assertEqual(test_gate.main([*options, "--fly-allow-local-fallback"]), 75)
        run.assert_called_once()
        self.assertIsNone(run.call_args.kwargs["timeout"])
        self.assertFalse(run.call_args.kwargs["fly_config"].allow_local_fallback)

    def test_normal_shards_keep_the_existing_unbounded_module_runner(self):
        from tools import test_gate
        with mock.patch.object(test_gate.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run, \
                mock.patch.object(test_gate, "_measurement_command", return_value=["fixture-normal-runner"]) as measured:
            test_gate._execute_module_group(("test_service_loop",), python=sys.executable, shard=1, source="fly")
        self.assertEqual(run.call_args.args[0], ["fixture-normal-runner"])
        measured.assert_called_once()

    def test_dedicated_native_transport_arms_only_its_own_worker(self):
        from tools import test_gate
        from tests.test_fly_gate_unit import FakeTransport, config
        class Transport(FakeTransport):
            def create(self, dispatch):
                self.command = dispatch.machine_config["init"]["cmd"]
                return super().create(dispatch)
        transport = Transport()
        with mock.patch("agentos.runner.fly_gate.FlyCliTransport", return_value=transport), \
                mock.patch("agentos.runner.fly_gate.validate_timing", return_value=test_gate.unknown_timing()), \
                mock.patch("sys.stdout", new_callable=io.StringIO), \
                mock.patch.object(test_gate, "_write_gate_verdict"):
            test_gate._run_offloaded_gate(config=config(), token="", shards=[["tools/postgres_service_proof.py"]],
                python=sys.executable, verdict_path=None, bounded_release=True)
        self.assertIn("--release-bounded", transport.command)

    def test_browser_native_scope_routes_once_without_changing_declared_scope(self):
        from tools.release_browser_proof import SESSIONS_CHECK
        declared = {'kind': 'focused', 'modules': ['test_brain_browser_native',
            'test_browser_sessions_native', SESSIONS_CHECK]}
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(self.runner.subprocess, 'check_output', return_value='b' * 40), \
                mock.patch.object(self.runner, 'candidate_scope', return_value=declared), \
                mock.patch('agentos.verification_preflight.hazardous_test_modules',
                           return_value={'test_brain_browser_native', 'test_browser_sessions_native'}), \
                mock.patch.object(self.runner, 'isolated_check', side_effect=lambda checks, *_args, **_kw:
                    {'checks': checks, 'exit_code': 0, 'incomplete': False}) as checked, \
                mock.patch('sys.stdout', new_callable=io.StringIO):
            path = Path(directory) / 'verdict.json'
            code = self.runner.main(['--focused', '--base', 'a' * 40, '--verdict-path', str(path),
                '--gate-module', 'tests.test_brain_browser_native.BrainBrowserNativeTest.test_real_work_page_opens_with_verified_image_and_real_control_metadata'])
            verdict = json.loads(path.read_text())
        self.assertEqual(code, 0)
        checked.assert_called_once()
        self.assertEqual(checked.call_args.args[:2], ([SESSIONS_CHECK], 300))
        self.assertEqual(verdict['scope'], declared)
        self.assertEqual(len(verdict['qualified_test_routes']), 3)
        self.assertTrue(all(row['qualified_check'] == SESSIONS_CHECK for row in verdict['qualified_test_routes']))

    def test_known_browser_cases_and_host_class_route_but_unknown_or_inherited_cases_do_not(self):
        from tools.release_browser_proof import qualified_selection, SESSIONS_CHECK, SESSION_CASES
        known = [*SESSION_CASES, *(name.removeprefix('tests.') for name in SESSION_CASES),
                 'test_browser_sessions_native.BrowserSessionNativeTest', 'tests.test_browser_sessions_native']
        unknown = ['test_brain_browser_native.BrainBrowserNativeTest',
                   'test_brain_browser_native.BrainBrowserNativeTest.test_missing',
                   'tests.test_browser_sessions_native.BrowserSessionNativeTest.test_missing',
                   'test_brain_browser_native_extra']
        routed, routes = qualified_selection([*known, SESSIONS_CHECK, *unknown])
        self.assertEqual(routed, [SESSIONS_CHECK, *unknown])
        self.assertEqual({row['requested'] for row in routes}, set(known))
        with mock.patch.object(self.runner, 'isolated_check', return_value={'exit_code': 0}) as run:
            self.runner.focused_checks(['test_brain_browser_native', unknown[1]])
        self.assertEqual({tuple(call.args[0]) for call in run.call_args_list}, {(SESSIONS_CHECK,), (unknown[1],)})
        with mock.patch('sys.stderr', new_callable=io.StringIO):
            self.assertNotEqual(self.runner.run_checks([unknown[1]]), 0)

    def test_browser_alias_rerun_keeps_one_qualified_command_and_budget(self):
        from tools.release_browser_proof import SESSIONS_CHECK
        with mock.patch.object(self.runner, 'isolated_check', return_value={'exit_code': 0}) as run:
            self.runner.rerun_failed(['test_brain_browser_native', 'tests.test_browser_sessions_native', SESSIONS_CHECK])
        run.assert_called_once()
        self.assertEqual(run.call_args.args[:2], ([SESSIONS_CHECK], 300))
        self.assertEqual(self.runner.partition_checks(['test_brain_browser_native']), ([], [SESSIONS_CHECK]))

    def test_explicit_required_checks_survive_base_impact_selection(self):
        def checked(modules):
            return [{'checks': modules, 'exit_code': 0, 'incomplete': False}]
        with mock.patch.object(self.runner.subprocess, 'check_output', return_value='b' * 40), mock.patch.object(
                self.runner, 'candidate_scope', return_value={'kind': 'focused', 'modules': ['test_example']}), mock.patch.object(
                self.runner, 'sharded_checks', side_effect=lambda modules, options: (checked(modules), [])) as checks, mock.patch.object(
                self.runner, 'focused_checks', return_value=[]), mock.patch(
                'agentos.verification_preflight.hazardous_test_modules', return_value=set()), mock.patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(self.runner.main(['--focused', '--base', 'a' * 40,
                '--gate-module', 'test_mission_contract', '--gate-module', 'test_structure_ratchet_lane']), 0)
        self.assertEqual(checks.call_args.args[0], ['test_example', 'test_mission_contract', 'test_structure_ratchet_lane'])

    def test_verdict_names_executed_and_deferred_checks(self):
        def checked(modules):
            return [{'checks': modules, 'exit_code': 0, 'incomplete': False}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'verdict.json'
            with mock.patch.object(self.runner.subprocess, 'check_output', return_value='b' * 40), \
                    mock.patch.object(self.runner, 'candidate_scope', return_value={
                        'kind': 'focused', 'modules': ['test_example', 'tools/example_proof.py', 'test_hazard']}), \
                    mock.patch.object(self.runner, 'sharded_checks',
                                      side_effect=lambda modules, options: (checked(modules), [])), \
                    mock.patch.object(self.runner, 'focused_checks', return_value=[]), \
                    mock.patch('agentos.verification_preflight.hazardous_test_modules', return_value={'test_hazard'}), \
                    mock.patch('sys.stdout', new_callable=io.StringIO):
                code = self.runner.main(['--focused', '--defer-native', '--base', 'a' * 40, '--verdict-path', str(path),
                                         '--gate-module', 'test_mission_contract'])
            focused = json.loads(path.read_text())
            with mock.patch.object(self.runner, 'isolated_check',
                                   return_value={'checks': list(SMOKE_CHECKS), 'exit_code': 0, 'incomplete': False}), \
                    mock.patch.object(self.runner, 'release_checks',
                                      side_effect=lambda modules, *a, **k: (checked(modules), False)), \
                    mock.patch('sys.stdout', new_callable=io.StringIO):
                deploy_code = self.runner.main(['--gate-module', 'test_example', '--verdict-path', str(path)])
            deploy = json.loads(path.read_text())
        self.assertEqual((code, deploy_code), (0, 0))
        self.assertEqual(focused['executed_checks'], ['test_example', 'test_mission_contract'])
        self.assertEqual(focused['deferred_checks'], ['tools/example_proof.py', 'test_hazard'])
        self.assertEqual(deploy['executed_checks'], [*SMOKE_CHECKS, 'test_example'])
        self.assertEqual(deploy['deferred_checks'], [])

    def test_release_plan_drops_host_inapplicable_proofs_with_reasons(self):
        # Owner ruling 2026-10-13: proofs the host cannot run leave the plan
        # (named with reasons) rather than appearing deferred in every release.
        contained = 'tools/postgres_acceptance_proof.py'
        selected = ['test_example', contained, 'tools/postgres_core_proof.py']
        with mock.patch.object(self.runner.subprocess, 'check_output', return_value='b' * 40), \
                mock.patch.object(self.runner.sys, 'platform', 'linux'), \
                mock.patch('agentos.runner.verify._containment_provider', return_value=('unavailable', False)), \
                mock.patch.object(self.runner, 'candidate_scope', return_value={'kind': 'focused', 'modules': selected}):
            plan = self.runner.release_plan('a' * 40)
        self.assertEqual(plan['scope']['modules'], ['test_example', 'tools/postgres_core_proof.py'])
        self.assertIn('verification_containment_unavailable_on_host', plan['scope']['host_inapplicable'][contained])

    def test_skip_macos_reaches_the_sharded_gate(self):
        for skip in (False, True):
            with self.subTest(skip=skip), mock.patch.object(self.runner, 'SKIP_MACOS', skip), \
                    mock.patch.object(self.runner.subprocess, 'run',
                                      return_value=subprocess.CompletedProcess([], 0)) as run:
                self.runner.shard_checks(['test_example'], [])
            self.assertEqual('--skip-macos' in run.call_args.args[0], skip)

    def test_release_plan_for_another_head_keeps_this_checkout_as_the_declarations(self):
        # The merge gate plans main's own move with the composed commit's declarations.
        with mock.patch.object(self.runner.subprocess, 'check_output', return_value='b' * 40), \
                mock.patch.object(self.runner, 'candidate_scope',
                                  return_value={'kind': 'blocked', 'reason': 'fixture'}) as scope:
            plan = self.runner.release_plan('a' * 40, 'c' * 40)
        scope.assert_called_once_with(self.runner.ROOT, 'a' * 40, 'c' * 40)
        self.assertEqual((plan['commit'], plan['declarations_commit']), ('c' * 40, 'b' * 40))

    def test_deploy_gate_records_host_inapplicable_proofs_as_deferred_with_reasons(self):
        # The hosted Linux core has no local verification boundary and no
        # qualified browser host (2026-10-13): those protected proofs are
        # deferred by name with a reason, never passed and never run red.
        contained = 'tools/postgres_acceptance_proof.py'
        browser = 'tools/postgres_browser_sessions_proof.py'
        selected = ['test_example', contained, browser, 'tools/postgres_core_proof.py']
        def checked(modules, *a, **k):
            return [{'checks': modules, 'exit_code': 0, 'incomplete': False}], False
        for platform, provider, expected in (('linux', ('unavailable', False), [contained, browser]),
                                             ('darwin', ('seatbelt', True), [])):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'verdict.json'
                with mock.patch.object(self.runner.sys, 'platform', platform), \
                        mock.patch('agentos.runner.verify._containment_provider', return_value=provider), \
                        mock.patch.object(self.runner, 'isolated_check',
                                          return_value={'checks': list(SMOKE_CHECKS), 'exit_code': 0, 'incomplete': False}), \
                        mock.patch.object(self.runner, 'release_checks', side_effect=checked) as pool, \
                        mock.patch('sys.stdout', new_callable=io.StringIO) as out:
                    code = self.runner.main([*(flag for name in selected for flag in ('--gate-module', name)),
                                             '--verdict-path', str(path)])
                verdict = json.loads(path.read_text())
                self.assertEqual(code, 0)
                self.assertTrue(verdict['passed'])
                self.assertEqual(verdict['deferred_checks'], expected)
                self.assertEqual(sorted(verdict['not_applicable']), expected)
                self.assertEqual(pool.call_args.args[0], [name for name in selected if name not in expected])
                self.assertEqual(verdict['executed_checks'],
                                 [*SMOKE_CHECKS, *(name for name in selected if name not in expected)])
                self.assertEqual(verdict['required_checks'],
                                 [*(name for name in selected if name not in expected), *SMOKE_CHECKS])
                if expected:
                    self.assertIn('verification_containment_unavailable_on_host', verdict['not_applicable'][contained])
                    self.assertIn('qualified_native_browser_host_required', verdict['not_applicable'][browser])
                    self.assertIn('Not applicable on this host: ' + contained, out.getvalue())

    def _gate_with_red(self, failed, rerun_rows=None, smoke_code=0, env=None):
        red = [{'checks': [name], 'exit_code': 1, 'incomplete': False} for name in failed]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'verdict.json'
            with mock.patch.object(self.runner, 'isolated_check',
                    return_value={'checks': ['smoke'], 'exit_code': smoke_code, 'incomplete': False}), \
                    mock.patch.object(self.runner, 'release_checks', return_value=(red, False)), \
                    mock.patch.object(self.runner, 'rerun_failed', return_value=rerun_rows or []) as rerun, \
                    mock.patch.dict(os.environ, env or {}), \
                    mock.patch('sys.stdout', new_callable=io.StringIO):
                code = self.runner.main(['--gate-module', 'test_example', '--verdict-path', str(path)])
            verdict = json.loads(path.read_text())
        return code, verdict, rerun

    def test_failed_check_passing_its_serial_rerun_stays_red_without_latency_evidence(self):
        code, verdict, rerun = self._gate_with_red(
            ['tools/flaky_proof.py'], [{'checks': ['tools/flaky_proof.py'], 'exit_code': 0, 'incomplete': False}])
        self.assertEqual(code, 2)
        rerun.assert_called_once_with(['tools/flaky_proof.py'], [])
        self.assertFalse(verdict['passed'])
        self.assertEqual(verdict['failed_modules'], ['tools/flaky_proof.py'])
        self.assertEqual(verdict['rerun']['rescued'], [])
        self.assertEqual(verdict['rerun']['first_attempt']['failed_modules'], ['tools/flaky_proof.py'])
        self.assertNotIn('flaky_under_load', verdict)

    def _rerun_gate(self, first, reruns):
        """A non-focused gate: green smoke, synthetic first-attempt rows, and
        the real single rerun, whose isolated attempts answer from ``reruns``."""
        attempts = []
        def isolated(names, seconds, *args, **kwargs):
            if names[0] in SMOKE_CHECKS:
                return {'checks': names, 'exit_code': 0, 'incomplete': False}
            attempts.append(names)
            return {'checks': names, 'incomplete': False, **reruns[names[0]]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'verdict.json'
            with mock.patch.object(self.runner, 'isolated_check', side_effect=isolated), \
                    mock.patch.object(self.runner, 'release_checks', return_value=(first, False)) as pool, \
                    mock.patch.dict(os.environ, {'AGENTOS_VERIFICATION_CONTAINED': '0'}), \
                    mock.patch('sys.stdout', new_callable=io.StringIO) as out:
                code = self.runner.main(['--gate-module', 'test_example', '--verdict-path', str(path)])
            verdict = json.loads(path.read_text())
        pool.assert_called_once()
        attention = [line for line in out.getvalue().splitlines() if line.startswith('ATTENTION')]
        return code, verdict, attempts, attention

    def test_latency_deadline_recovered_by_its_single_rerun_passes_as_flaky_under_load(self):
        sharded = {**latency_red(SECOND_LATENCY_PROOF), 'failure_evidence_complete': True, 'failures': [
            {'module': 'test_operator_board_latency', 'test': 'tests.' + SECOND_LATENCY_PROOF,
             'evidence': LATENCY_TRACEBACK}]}
        for first in ([latency_red(LATENCY_PROOF)], [latency_red(LATENCY_PROOF), sharded]):
            names = [row['checks'][0] for row in first]
            with self.subTest(proofs=len(first)):
                code, verdict, attempts, attention = self._rerun_gate(
                    [*first, {'checks': ['test_green'], 'exit_code': 0, 'incomplete': False}],
                    {name: {'exit_code': 0} for name in names})
                self.assertEqual(code, 0)
                self.assertTrue(verdict['passed'])
                self.assertEqual(verdict['failed_modules'], [])
                self.assertEqual(attempts, [[name] for name in names])
                self.assertEqual(verdict['rerun']['rescued'], names)
                self.assertTrue(verdict['rerun']['latency_deadline_only'])
                self.assertEqual(verdict['rerun']['first_attempt']['failed_modules'], names)
                # Both attempts stay in the gate diagnostics.
                self.assertEqual([row['exit_code'] for row in verdict['checks'] if row['checks'][0] in names],
                                 [1] * len(names))
                self.assertEqual([row['exit_code'] for row in verdict['rerun']['checks']], [0] * len(names))
                notes = verdict['flaky_under_load']
                self.assertEqual([note['check'] for note in notes], names)
                for note in notes:
                    self.assertEqual(note['note'], 'flaky_under_load')
                    self.assertEqual([(item['attempt'], item['exit_code']) for item in note['attempts']],
                                     [('initial', 1), ('rerun', 0)])
                self.assertIn(LATENCY_DEADLINE_MESSAGE, json.dumps(notes))
                self.assertEqual(len(attention), len(names))
                for name in names:
                    own = [line for line in attention if name in line]
                    self.assertEqual(len(own), 1, attention)
                    self.assertIn('flaky_under_load', own[0])

    def test_latency_deadline_failing_its_rerun_stays_red_without_a_third_attempt(self):
        for reruns in ({LATENCY_PROOF: latency_red(LATENCY_PROOF)},
                       {LATENCY_PROOF: {'exit_code': 0}, SECOND_LATENCY_PROOF: latency_red(SECOND_LATENCY_PROOF)}):
            with self.subTest(proofs=len(reruns)):
                code, verdict, attempts, attention = self._rerun_gate(
                    [latency_red(name) for name in reruns], reruns)
                self.assertEqual(code, 2)
                self.assertFalse(verdict['passed'])
                self.assertEqual(attempts, [[name] for name in reruns], 'exactly one rerun each')
                self.assertEqual(verdict['failed_modules'], [list(reruns)[-1]])
                self.assertEqual(verdict['rerun']['first_attempt']['failed_modules'], list(reruns))
                self.assertNotIn(list(reruns)[-1], verdict['rerun']['rescued'])
                self.assertEqual(len(attention), len(verdict['rerun']['rescued']))
                self.assertEqual([note['check'] for note in verdict.get('flaky_under_load', [])],
                                 verdict['rerun']['rescued'])

    def test_non_latency_red_stays_red_even_when_its_rerun_passes(self):
        name = LATENCY_PROOF
        latency = latency_red(name)
        cases = {
            'assertion': red_with(name, 'AssertionError: 12 != 11'),
            'deadline text in another exception': red_with(name, 'AssertionError: bounded board proof exceeded its deadline'),
            'other timeout': red_with(name, 'TimeoutError: timed out'),
            'deadline before a later error': red_with(name, LATENCY_TRACEBACK + '\nDuring handling of the above '
                                                      'exception, another exception occurred:\n\nRuntimeError: cleanup'),
            'incomplete run': {**latency, 'exit_code': 124, 'incomplete': True},
            'wedged module': {**latency, 'wedged_modules': [name]},
            'cleanup error': {**latency, 'cleanup_errors': ['RuntimeError: provider still running']},
            'omitted failures': {**latency, 'omitted_failures': 3},
            'incomplete evidence': {**latency, 'failure_evidence_complete': False},
            'no recorded failure': {**latency, 'failures': []},
        }
        for label, first in cases.items():
            with self.subTest(label):
                code, verdict, attempts, attention = self._rerun_gate([first], {name: {'exit_code': 0}})
                self.assertEqual(code, 2)
                self.assertFalse(verdict['passed'])
                self.assertEqual(attempts, [[name]])
                self.assertEqual(verdict['failed_modules'], [name])
                self.assertEqual(verdict['rerun']['rescued'], [])
                self.assertFalse(verdict['rerun']['latency_deadline_only'])
                self.assertNotIn('flaky_under_load', verdict)
                self.assertEqual(attention, [])

    def test_mixed_latency_and_other_reds_stay_red_even_when_every_rerun_passes(self):
        other = 'test_unrelated.Case.test_x'
        for rerun_code in (0, 1):
            with self.subTest(unrelated_rerun=rerun_code):
                code, verdict, attempts, attention = self._rerun_gate(
                    [latency_red(LATENCY_PROOF), red_with(other, 'AssertionError: unrelated red')],
                    {LATENCY_PROOF: {'exit_code': 0}, other: {'exit_code': rerun_code}})
                self.assertEqual(code, 2)
                self.assertFalse(verdict['passed'])
                self.assertEqual(attempts, [[LATENCY_PROOF], [other]])
                self.assertEqual(verdict['failed_modules'], [LATENCY_PROOF, other])
                self.assertEqual(verdict['rerun']['rescued'], [])
                self.assertNotIn('flaky_under_load', verdict)
                self.assertEqual(attention, [])

    def test_latency_deadline_names_the_raised_exception_only(self):
        for detail, expected in ((LATENCY_TRACEBACK, True),
                                 ('builtins.TimeoutError: bounded board proof exceeded its deadline', True),
                                 ('AssertionError: bounded board proof exceeded its deadline', False),
                                 ('TimeoutError: timed out', False),
                                 (LATENCY_TRACEBACK + '\nRuntimeError: later', False),
                                 ('', False), (None, False)):
            with self.subTest(detail=detail):
                self.assertIs(self.runner.latency_deadline(detail), expected)

    def test_check_failing_twice_blocks(self):
        code, verdict, _ = self._gate_with_red(
            ['tools/broken_proof.py'], [{'checks': ['tools/broken_proof.py'], 'exit_code': 1, 'incomplete': False}])
        self.assertEqual(code, 2)
        self.assertFalse(verdict['passed'])
        self.assertEqual(verdict['failed_modules'], ['tools/broken_proof.py'])
        self.assertEqual(verdict['rerun']['rescued'], [])

    def test_broad_red_smoke_failure_and_containment_never_rerun(self):
        many = [f'tools/proof_{index}.py' for index in range(self.runner.RERUN_LIMIT + 1)]
        for failed, kwargs in ((many, {}), (['tools/proof.py'], {'smoke_code': 1}),
                               (['tools/proof.py'], {'env': {'AGENTOS_VERIFICATION_CONTAINED': '1'}})):
            with self.subTest(failed=len(failed), **{key: str(value) for key, value in kwargs.items()}):
                code, verdict, rerun = self._gate_with_red(failed, **kwargs)
                self.assertEqual(code, 2)
                rerun.assert_not_called()
                self.assertNotIn('rerun', verdict)

    def test_rerun_runs_each_failed_check_alone(self):
        with mock.patch.object(self.runner, 'partition_checks', return_value=(['test_whole'], ['tools/p.py'])), \
                mock.patch.object(self.runner, 'sharded_checks',
                    return_value=([{'checks': ['test_whole'], 'exit_code': 0, 'incomplete': False}], [])) as sharded, \
                mock.patch.object(self.runner, 'isolated_check',
                    return_value={'checks': ['tools/p.py'], 'exit_code': 0, 'incomplete': False}) as isolated:
            rows = self.runner.rerun_failed(['test_whole', 'tools/p.py'], ['--fly-image', 'image'])
        sharded.assert_called_once_with(['test_whole'], ['--fly-image', 'image'])
        self.assertEqual(isolated.call_args.args[0], ['tools/p.py'])
        self.assertEqual([row['checks'] for row in rows], [['test_whole'], ['tools/p.py']])

    def test_skipped_required_check_is_failure(self):
        class Skipped(unittest.TestCase):
            @unittest.skip("no loopback")
            def runTest(self):
                pass
        result = unittest.TextTestRunner(stream=io.StringIO(), resultclass=self.runner.RequiredResult).run(Skipped())
        self.assertFalse(result.wasSuccessful())

    def test_failed_smoke_stops_before_focused_checks(self):
        with mock.patch.object(self.runner, "isolated_check", return_value={
                "checks": ["smoke"], "exit_code": 1, "incomplete": False}) as run, \
                mock.patch.object(self.runner, "release_checks") as pool, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(self.runner.main(["--gate-module", "test_example"]), 2)
        # Four smoke checks plus the mission demo's one retry; nothing else.
        self.assertEqual(run.call_count, len(SMOKE_CHECKS) + 1)
        pool.assert_not_called()

    def test_runner_verdict_is_accepted_by_existing_deploy_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verdict.json"
            with mock.patch.object(self.runner, "isolated_check", return_value={
                    "checks": ["smoke"], "exit_code": 0, "incomplete": False}), \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(self.runner.main([
                    "--gate-module", "test_example", "--verdict-path", str(path)]), 0)
            verdict = Deployer._gate_verdict(path)
            self.assertIsNotNone(verdict)
            self.assertTrue(verdict["passed"])

    def test_broken_launch_fails_the_real_mission_smoke(self):
        from agentos.service import MissionService
        suite = unittest.defaultTestLoader.loadTestsFromName(
            "tests.test_release_mission.ReleaseMissionTest.test_mission_delivers_verified_result_and_reclaims_worktree")
        with mock.patch.object(MissionService, "start_run", side_effect=NameError("mission_contract")):
            result = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
        self.assertFalse(result.wasSuccessful())
        self.assertEqual(len(result.errors), 1)
        self.assertIn("mission_contract", result.errors[0][1])

    def test_unrelated_broken_fixture_is_excluded_but_required_failure_is_retained(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests/test_required.py").write_text(
                "import unittest\nBROKEN=False\nclass Proof(unittest.TestCase):\n"
                " def test_behavior(self): self.assertFalse(BROKEN, 'changed behavior is broken')\n")
            (root / "tests/test_unrelated.py").write_text("raise RuntimeError('broken unrelated fixture')\n")
            manifest = SimpleNamespace(entries=[{"new_path": "agentos/example.py"}], digest="d")
            mapping = {"modules": [{"path": "agentos/example.py", "focused_test_modules": ["test_required"]}]}
            from agentos.test_impact import RELEASE_WIDE_MODULES
            for lane in RELEASE_WIDE_MODULES:
                (root / "tests" / f"{lane}.py").touch()
            with mock.patch("agentos.test_impact.generate_manifest", return_value=manifest), \
                    mock.patch("agentos.test_impact.load_architecture_module_map", return_value=mapping), \
                    mock.patch("agentos.test_impact.test_references", return_value={}):
                scope = candidate_scope(root, "base", "head")
            self.assertEqual(scope["modules"], ["test_architecture_contract", "test_docs_consistency",
                                                "test_effect_gateway", "test_mission_contract",
                                                "test_required", "test_sql_cost_patterns",
                                                "test_structure_ratchet"])
            # Execute the selected behavior, preserving its actual assertion.
            suite = unittest.TestLoader().discover(str(root / "tests"), pattern="test_required.py")
            report = root / "result.json"
            with mock.patch.object(unittest.defaultTestLoader, "loadTestsFromName", return_value=suite):
                self.assertEqual(self.runner.run_checks(["test_required"], report), 0)
            module = sys.modules["test_required"]
            module.BROKEN = True
            suite = unittest.defaultTestLoader.loadTestsFromModule(module)
            with mock.patch.object(unittest.defaultTestLoader, "loadTestsFromName", return_value=suite):
                self.assertEqual(self.runner.run_checks(["test_required"], report), 1)
            del sys.modules["test_required"]
            evidence = json.loads(report.read_text())
            self.assertEqual(evidence["tests_run"], 1)
            self.assertIn("changed behavior is broken", evidence["failures"][0]["detail"])
            self.assertEqual(evidence["failures"][0]["classification"], "unknown")

    def test_postgres_proof_is_executable_and_missing_runtime_cannot_skip(self):
        with mock.patch.object(self.runner, "postgres_binaries",
                               side_effect=self.runner.RequiredRuntimeUnavailable("PG18 missing")):
            suite = unittest.TestSuite([self.runner.CommandProof("tools/postgres_core_proof.py")])
            result = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
        self.assertFalse(result.wasSuccessful())
        self.assertFalse(result.skipped)

    def test_actual_worker_cleans_both_detached_providers_after_first_cancel_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "cancel.py"
            script.write_text('''import json, os, signal, sys, time, unittest
from pathlib import Path
from unittest.mock import patch
from agentos.runner import process
from tools.release_gate import run_checks
root = Path(sys.argv[1])
handles = []
original = process.ProcessHandle.cancel
def cancel(handle, **kwargs):
    if handle is handles[0]: raise process.ProcessError("injected.cancel.timeout")
    return original(handle, **kwargs)
class Failed(unittest.TestCase):
    def runTest(self):
        self.fail("failure before cancellation must survive")
class Check(unittest.TestCase):
    def runTest(self):
        for i in range(2):
            target = root / str(i)
            h = process.launch(run_node_id=str(i), run_dir=root / ("run"+str(i)),
                argv=[sys.executable, "-c", "import os,time; from pathlib import Path; "
                      + "Path("+repr(str(target))+").write_text(str(os.getpid())); time.sleep(60)"],
                cwd=root, prompt="fixture", timeout_seconds=60)
            handles.append(h)
        deadline = time.monotonic()+5
        while not all((root/str(i)).exists() for i in range(2)):
            assert time.monotonic() < deadline
            time.sleep(.02)
        os.kill(os.getpid(), signal.SIGTERM)
with patch.object(unittest.defaultTestLoader, "loadTestsFromName", return_value=unittest.TestSuite([Failed(), Check()])), \\
     patch.object(process.ProcessHandle, "cancel", cancel):
    try: run_checks(["fixture"], root/"result.json")
    except KeyboardInterrupt: pass
# cleanup_handles bounds its waits and reports a timeout as a cleanup error;
# under load the detached supervisor can commit its outcome after that.
deadline = time.monotonic()+15
for handle in handles:
    while ((handle.outcome() is None or handle.paths.request.exists())
           and time.monotonic() < deadline):
        time.sleep(.05)
    outcome = handle.outcome()
    assert outcome is not None, "no supervisor outcome within 15 s"
    assert outcome["provider_group_dead"]
    assert not handle.paths.request.exists()
''')
            result = subprocess.run([sys.executable, str(script), str(root)], cwd=ROOT,
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            evidence = json.loads((root / "result.json").read_text())
            self.assertEqual(evidence["tests_run"], 2)
            self.assertIn("failure before cancellation must survive", evidence["failures"][0]["detail"])
            self.assertIn("injected.cancel.timeout", str(evidence["cleanup_errors"]))
            for i in range(2):
                pid = int((root / str(i)).read_text())
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)

    def test_timeout_is_incomplete_and_credentials_are_absent(self):
        process = mock.Mock(pid=1234)
        process.wait.return_value = 0
        with mock.patch.object(self.runner.subprocess, "Popen", return_value=process) as spawn, \
                mock.patch.object(self.runner.os, "killpg") as kill, \
                mock.patch.dict("os.environ", {"OPENAI_API_KEY": "secret", "AGENTOS_STATE_ROOT": "/production",
                                               "xcrun_db": "/shared-cache", "xcrun_nocache": "0"}):
            result = self.runner.isolated_check(["test_example"], 0)
        self.assertEqual(result["exit_code"], 124)
        self.assertTrue(result["incomplete"])
        env = spawn.call_args.kwargs["env"]
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotEqual(env["AGENTOS_STATE_ROOT"], "/production")
        self.assertEqual(env["xcrun_db"], str(Path(env["TMPDIR"]) / "xcrun_db"))
        self.assertEqual(env["xcrun_nocache"], "1")
        kill.assert_called_once()

    def isolated_worker_result(self, *details):
        process = mock.Mock(pid=1234)
        process.wait.return_value = 1
        def spawn(argv, **_kwargs):
            report = Path(argv[argv.index("--worker-result") + 1])
            report.write_text(json.dumps({"tests_run": 1, "cleanup_errors": [], "failures": [
                {"test": "tools/postgres_load_proof.py", "detail": detail} for detail in details]}))
            return process
        with mock.patch.object(self.runner.subprocess, "Popen", side_effect=spawn), \
                mock.patch.object(self.runner.os, "killpg"):
            return self.runner.isolated_check(["tools/postgres_load_proof.py"], 30)

    def test_disk_headroom_refusal_is_an_infrastructure_block(self):
        for refusal in ("fixture.insufficient_local_disk_headroom", "fixture.disk_headroom_exhausted"):
            with self.subTest(refusal=refusal):
                result = self.isolated_worker_result(
                    f"Traceback (most recent call last):\n  File \"proof.py\"\nRuntimeError: {refusal}\n")
                self.assertEqual(result["exit_code"], 1)
                self.assertFalse(result["incomplete"])
                self.assertEqual(result["classification"], "infrastructure")
                self.assertEqual(len(result["infrastructure_blockers"]), 1)
                blocker = result["infrastructure_blockers"][0]
                self.assertEqual(blocker["reason"], "insufficient_disk_headroom")
                self.assertIs(blocker["retryable"], True)
                self.assertIsInstance(blocker["free_bytes"], int)

    def test_assertion_failure_stays_unknown_beside_a_headroom_refusal(self):
        assertion = "Traceback (most recent call last):\nAssertionError: rows differ\n"
        refusal = "Traceback (most recent call last):\nRuntimeError: fixture.disk_headroom_exhausted\n"
        for details in ((assertion,), (assertion, refusal)):
            with self.subTest(failures=len(details)):
                result = self.isolated_worker_result(*details)
                self.assertEqual(result["classification"], "unknown")
                self.assertNotIn("insufficient_disk_headroom", [
                    blocker.get("reason") for blocker in result.get("infrastructure_blockers", [])])

    def test_headroom_refusal_requires_the_last_line(self):
        self.assertTrue(self.runner.headroom_refusal(
            "Traceback\nRuntimeError: fixture.insufficient_local_disk_headroom\n\n"))
        self.assertFalse(self.runner.headroom_refusal(
            "RuntimeError: fixture.insufficient_local_disk_headroom\nAssertionError: later"))
        self.assertFalse(self.runner.headroom_refusal("RequiredRuntimeUnavailable: Install PostgreSQL 18"))

    def test_failed_cleanup_does_not_abandon_later_handles(self):
        first, second = mock.Mock(supervisor_pid=1234), mock.Mock()
        first.outcome.return_value = second.outcome.return_value = None
        first.cancel.side_effect = RuntimeError("cancel.timeout")
        with mock.patch.object(self.runner.os, "kill") as kill:
            errors = self.runner.cleanup_handles([first, second])
        second.cancel.assert_called_once()
        second.wait.assert_called_once()
        kill.assert_called_once_with(1234, signal.SIGINT)
        self.assertIn("cancel.timeout", errors[0])

    def test_parallel_selection_runs_every_obligation(self):
        import threading
        barrier = threading.Barrier(4, timeout=3)
        calls = []
        def run(checks, seconds, stop):
            calls.extend(checks)
            if len(calls) <= 4:
                barrier.wait()
            return {"checks": checks, "exit_code": 0, "incomplete": False}
        names = [f"test_{index}" for index in range(9)]
        with mock.patch.object(self.runner, "isolated_check", side_effect=run):
            results = self.runner.focused_checks(names)
        self.assertCountEqual(calls, names)
        self.assertEqual([row["checks"][0] for row in results], names)

    def test_large_native_selection_runs_every_wave_without_spending_later_budgets_in_queue(self):
        # This models the 77-item selection that previously left nine required
        # checks unstarted. Each group consumes nearly its full 300 seconds.
        names = [f'test_required_{index:03d}' for index in range(77)]
        import threading
        barriers = [threading.Barrier(min(4, len(names) - start), timeout=3)
                    for start in range(0, len(names), 4)]
        clock, called = [0.0], []
        lock = threading.Lock()
        def run(checks, seconds, stop):
            index = names.index(checks[0])
            with lock:
                called.append((checks[0], seconds))
            if barriers[index // 4].wait() == 0:
                clock[0] += 299
            timed_out = index == 10
            return {'checks': checks, 'exit_code': 124 if timed_out else 0,
                    'incomplete': timed_out, 'duration_seconds': 299}
        with mock.patch.object(self.runner.time, 'monotonic', side_effect=lambda: clock[0]), \
                mock.patch.object(self.runner, 'isolated_check', side_effect=run):
            results = self.runner.focused_checks(names)
        self.assertEqual([row['checks'][0] for row in results], names)
        self.assertCountEqual([name for name, _ in called], names)
        self.assertTrue(all(seconds == 300 for _, seconds in called))
        self.assertEqual(clock[0], 20 * 299)
        self.assertEqual({row['wave'] for row in results}, set(range(1, 21)))
        self.assertEqual([row['checks'][0] for row in results if row['exit_code']], [names[10]])
        self.assertTrue(results[10]['incomplete'], 'A real timeout must stay incomplete/red')

    def test_declared_latency_rehearsal_has_its_own_wave_and_explicit_budget(self):
        import threading
        benchmark = 'tools/postgres_operator_rows_proof.py'
        active, observed = set(), []
        lock = threading.Lock()
        def run(checks, seconds, stop):
            name = checks[0]
            with lock:
                self.assertFalse(benchmark in active)
                if name == benchmark:
                    self.assertFalse(active)
                active.add(name)
                observed.append((name, seconds, set(active)))
            time.sleep(.005)
            with lock:
                active.remove(name)
            return {'checks': checks, 'exit_code': 0, 'incomplete': False}
        names = ['test_first', benchmark, 'test_second', 'test_third', 'test_fourth', 'test_fifth']
        with mock.patch.object(self.runner, 'isolated_check', side_effect=run):
            results = self.runner.focused_checks(names)
        self.assertEqual(observed[0][:2], (benchmark, 1500))
        self.assertEqual([row['checks'][0] for row in results if row['wave'] == 1], [benchmark])
        self.assertCountEqual([name for name, _, _ in observed], names)
        self.assertTrue(all(seconds == 300 for name, seconds, _ in observed if name != benchmark))

    def test_cancelled_waves_preserve_completed_results_and_never_launch_later_obligations(self):
        import threading
        names = [f'test_cancelled_{index}' for index in range(9)]
        for completed in (0, 4):
            with self.subTest(completed=completed):
                stop = threading.Event()
                barrier = threading.Barrier(4, action=stop.set, timeout=3)
                def finish_first_wave(checks, seconds, stopped):
                    barrier.wait()
                    return {'checks': checks, 'exit_code': 0, 'incomplete': False}
                if not completed:
                    stop.set()
                with mock.patch.object(self.runner, 'isolated_check', side_effect=finish_first_wave) as run:
                    results = self.runner.focused_checks(names, stop)
                self.assertCountEqual([call.args[0][0] for call in run.call_args_list], names[:completed])
                self.assertEqual([row['checks'][0] for row in results], names)
                self.assertTrue(all(row['exit_code'] == 0 and not row['incomplete'] for row in results[:completed]))
                self.assertTrue(all(row['exit_code'] == 124 and row['incomplete'] for row in results[completed:]))
                self.assertTrue(all('cancelled' in row['detail'] for row in results[completed:]))

    def test_offloaded_shards_overlap_local_proofs_and_keep_both_failures(self):
        import threading
        rendezvous = threading.Barrier(2, timeout=3)
        def shard(modules, options):
            rendezvous.wait()
            return [{'checks': ['test_remote'], 'exit_code': 1, 'incomplete': False}], ['tools/local_proof.py']
        def local(modules, stop):
            rendezvous.wait()
            return [{'checks': modules, 'exit_code': 124, 'incomplete': True}]
        with mock.patch.object(self.runner, 'partition_checks', return_value=(['test_remote'], ['tools/local_proof.py'])), \
                mock.patch.object(self.runner, 'sharded_checks', side_effect=shard), \
                mock.patch.object(self.runner, 'focused_checks', side_effect=local):
            rows, overlapping = self.runner.release_checks(
                ['test_remote', 'tools/local_proof.py'], ['--fly-image', 'bound-image'])
        self.assertTrue(overlapping)
        self.assertEqual([row['exit_code'] for row in rows], [1, 124])
        self.assertEqual([row['checks'] for row in rows], [['test_remote'], ['tools/local_proof.py']])

    def test_overlap_joins_local_proofs_after_launch_failure_or_parent_cancellation(self):
        import threading
        for interruption in (False, True):
            with self.subTest(parent_cancelled=interruption):
                started, stopped = threading.Event(), threading.Event()
                def local(modules, stop):
                    started.set()
                    if not stop.wait(3):
                        raise AssertionError('local proof cancellation was not requested')
                    stopped.set()
                    return []
                def shard(modules, options):
                    self.assertTrue(started.wait(3))
                    if interruption:
                        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
                    raise RuntimeError('remote launch failed')
                with mock.patch.object(self.runner, 'partition_checks', return_value=(['test_remote'], ['tools/local_proof.py'])), \
                        mock.patch.object(self.runner, 'sharded_checks', side_effect=shard), \
                        mock.patch.object(self.runner, 'focused_checks', side_effect=local):
                    with self.assertRaises(KeyboardInterrupt if interruption else RuntimeError):
                        self.runner.release_checks(['test_remote', 'tools/local_proof.py'], ['--fly-image', 'bound-image'])
                self.assertTrue(stopped.is_set())

    def test_missing_declared_extra_is_unavailable_runtime_not_a_product_red(self):
        import types
        proof = types.ModuleType("tools.fixture_extra_proof")
        proof.REQUIRED_EXTRAS = (("no_such_module_xyz", "analytics"),)
        proof.prove = lambda binaries: {"ok": True}
        check = self.runner.CommandProof("tools/fixture_extra_proof.py")
        with mock.patch.object(self.runner, "disposable_command_proofs", return_value=("tools/fixture_extra_proof.py",)), \
                mock.patch.object(self.runner, "postgres_binaries", return_value=Path("/bin")), \
                mock.patch.dict(sys.modules, {"tools.fixture_extra_proof": proof,
                                              "psycopg": types.ModuleType("psycopg")}):
            with self.assertRaisesRegex(self.runner.RequiredRuntimeUnavailable, "analytics Python extra"):
                check.runTest()

    def test_whole_registered_modules_shard_while_methods_and_proofs_stay_in_pool(self):
        registry = SimpleNamespace(canonical_lanes=(("test_alpha", "test_beta"), ("test_gamma",)))
        def fake_gate(argv, cwd):
            Path(argv[argv.index("--verdict-path") + 1]).write_text(json.dumps({
                "passed": True, "failed_modules": [], "wedged_modules": [],
                "failing_tests": [], "shard_status": [{"shard": 1, "exit": 0}]}))
            return subprocess.CompletedProcess(argv, 0)
        with mock.patch.object(self.runner, "load_gate_registry", return_value=registry), \
                mock.patch.object(self.runner.subprocess, "run", side_effect=fake_gate) as run:
            rows, remaining = self.runner.sharded_checks([
                "test_beta", "test_alpha.One.test_a", "test_unregistered",
                "tools/postgres_http_context_proof.py", "test_gamma", "test_gamma.Two.test_b"])
        argv = run.call_args.args[0]
        self.assertEqual(argv[2:4], ["-P", str(self.runner.ROOT / "tools" / "test_gate.py")])
        self.assertEqual([argv[i + 1] for i, flag in enumerate(argv) if flag == "--gate-module"],
                         ["test_beta", "test_gamma"])
        self.assertEqual(remaining, ["test_alpha.One.test_a", "test_unregistered",
                                     "tools/postgres_http_context_proof.py"])
        self.assertEqual(rows[0]["checks"], ["test_beta", "test_gamma"])
        self.assertEqual(rows[0]["exit_code"], 0)
        self.assertEqual(rows[0]["runner"], "tools/test_gate.py")
        self.assertEqual(rows[0]["shard_status"], [{"shard": 1, "exit": 0}])

    def test_release_preserves_child_diagnostics_after_temporary_artifacts_are_removed(self):
        from agentos import brain_gate
        import hashlib
        row = {"module": "test_alpha", "test": "tests.test_alpha.T.test_x",
               "evidence": "Traceback: exact child error OPENAI_API_KEY=owner-secret-value"}
        for sidecar in (False, True):
            with self.subTest(sidecar=sidecar):
                paths = []
                def child(argv, cwd):
                    path = Path(argv[argv.index("--verdict-path") + 1])
                    paths.append(path)
                    verdict = {"schema": "agentos.gate-verdict.v1", "passed": False,
                               "complete": True, "failed_modules": ["test_alpha"],
                               "wedged_modules": [], "failing_tests": [row["test"]],
                               "failures": [row], "fly_reconciliation_complete": True}
                    if sidecar:
                        detail = path.with_suffix(".diagnostics.json")
                        data = json.dumps({"schema": "agentos.gate-diagnostics.v1", "failures": [row]}).encode()
                        detail.write_bytes(data)
                        verdict.update(diagnostics_artifact=str(detail.resolve()),
                            diagnostics_sha256=hashlib.sha256(data).hexdigest(),
                            failures=[{**row, "evidence": "See diagnostics_artifact"}])
                    path.write_text(json.dumps(verdict))
                    return subprocess.CompletedProcess(argv, 1)
                registry = SimpleNamespace(canonical_lanes=(("test_alpha",),))
                with mock.patch.object(self.runner, "load_gate_registry", return_value=registry), \
                        mock.patch.object(self.runner.subprocess, "run", side_effect=child):
                    rows, _ = self.runner.sharded_checks(["test_alpha"])
                self.assertFalse(paths[0].exists())
                self.assertTrue(rows[0]["failure_evidence_complete"])
                self.assertIn("exact child error", rows[0]["failures"][0]["evidence"])
                self.assertNotIn("owner-secret-value", json.dumps(rows))
                with tempfile.TemporaryDirectory() as directory, \
                        mock.patch.object(self.runner, "release_checks", return_value=(rows, False)), \
                        mock.patch.object(self.runner, "rerun_failed", return_value=rows), \
                        mock.patch("sys.stdout", new_callable=io.StringIO):
                    path = Path(directory) / "release.json"
                    code = self.runner.main(["--focused", "--gate-module", "test_alpha",
                                             "--verdict-path", str(path)])
                    final = json.loads(path.read_text())
                self.assertEqual(code, 2)
                self.assertFalse(final["passed"])
                self.assertTrue(final["complete"])
                projection = brain_gate.project_verdict(final)
                self.assertTrue(projection["complete"])
                self.assertEqual(projection["failures"], rows[0]["failures"])

    def test_local_worker_failure_is_normalized_without_changing_red_exit(self):
        from agentos.brain_gate import project_verdict
        row = {"checks": ["test_alpha"], "exit_code": 1, "incomplete": False,
               "failures": [{"test": "tests.test_alpha.T.test_x", "detail": "AssertionError: actual mismatch",
                             "classification": "unknown"}]}
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(self.runner, "release_checks", return_value=([row], False)), \
                mock.patch.object(self.runner, "rerun_failed", return_value=[row]), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            path = Path(directory) / "verdict.json"
            code = self.runner.main(["--focused", "--gate-module", "test_alpha", "--verdict-path", str(path)])
            verdict = json.loads(path.read_text())
        self.assertEqual(code, 2)
        self.assertTrue(project_verdict(verdict)["complete"])
        self.assertEqual(verdict["failures"][0]["evidence"], "AssertionError: actual mismatch")

    def test_fly_options_are_forwarded_to_the_sharded_gate_only(self):
        registry = SimpleNamespace(canonical_lanes=(("test_alpha",),))
        def fake_gate(argv, cwd):
            Path(argv[argv.index("--verdict-path") + 1]).write_text(json.dumps({
                "passed": True, "failed_modules": [], "wedged_modules": [], "failing_tests": [], "shard_status": []}))
            return subprocess.CompletedProcess(argv, 0)
        with mock.patch.object(self.runner, "load_gate_registry", return_value=registry), \
                mock.patch.object(self.runner.subprocess, "run", side_effect=fake_gate) as run:
            self.runner.sharded_checks(["test_alpha"], ["--fly-image", "registry.example/gate@sha256:1"])
        self.assertEqual(run.call_args.args[0][-2:], ["--fly-image", "registry.example/gate@sha256:1"])

    def test_every_deploy_driver_fly_flag_parses_and_reaches_the_sharded_gate(self):
        """agentos/deploy.py emits exactly these flags as the gate command's
        arguments. One this parser does not know is an argparse exit 2 with
        no verdict, which is how the 2026-10-07 pool landing went red."""
        driver_flags = [
            "--fly-candidate", "a" * 40, "--fly-image", "registry.example/gate@sha256:1",
            "--fly-app", "app", "--fly-region", "lax", "--fly-pool-size", "0",
            "--fly-sweep-stale-hours", "24",
            "--fly-hold-path", "/state/fly-gate-reconciliation.json",
            "--fly-allow-local-fallback"]
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(self.runner, "release_checks", return_value=([], False)) as checks, \
                mock.patch.object(self.runner, "rerun_failed", return_value=[]), \
                mock.patch("sys.stdout", new_callable=io.StringIO), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            self.runner.main(["--focused", "--gate-module", "test_alpha",
                              "--verdict-path", str(Path(directory) / "release.json"), *driver_flags])
        self.assertEqual(checks.call_args.args[1], driver_flags)

    def test_sharded_red_and_wedge_carry_their_own_module_lists(self):
        registry = SimpleNamespace(canonical_lanes=(("test_alpha", "test_beta"),))
        def fake_gate(argv, cwd):
            Path(argv[argv.index("--verdict-path") + 1]).write_text(json.dumps({
                "passed": False, "failed_modules": ["test_beta"], "wedged_modules": ["test_alpha"],
                "failing_tests": ["tests.test_beta.T.test_x"], "shard_status": []}))
            return subprocess.CompletedProcess(argv, 1)
        with mock.patch.object(self.runner, "load_gate_registry", return_value=registry), \
                mock.patch.object(self.runner.subprocess, "run", side_effect=fake_gate):
            rows, _ = self.runner.sharded_checks(["test_alpha", "test_beta"])
        row = rows[0]
        self.assertEqual((row["exit_code"], row["incomplete"], row["classification"]), (1, True, "infrastructure"))
        self.assertEqual(row["failed_modules"], ["test_beta"])
        self.assertEqual(row["wedged_modules"], ["test_alpha"])
        self.assertEqual(row["failing_tests"], ["tests.test_beta.T.test_x"])

    def test_rejected_sharded_request_marks_every_module_failed(self):
        registry = SimpleNamespace(canonical_lanes=(("test_alpha",),))
        with mock.patch.object(self.runner, "load_gate_registry", return_value=registry), \
                mock.patch.object(self.runner.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 1)):
            rows, _ = self.runner.sharded_checks(["test_alpha"])
        self.assertEqual(rows[0]["failed_modules"], ["test_alpha"])
        self.assertEqual(rows[0]["classification"], "unknown")

    def test_remote_infrastructure_defers_without_local_rerun(self):
        blocked = {'checks': ['test_alpha'], 'exit_code': 75, 'incomplete': False,
                   'failed_modules': [], 'wedged_modules': [], 'infrastructure_blockers': [
                       {'reason': 'fly_shard_unavailable', 'retryable': True}]}
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(self.runner, 'release_checks', return_value=([blocked], False)), \
                mock.patch.object(self.runner, 'rerun_failed') as rerun, \
                mock.patch('sys.stdout', new_callable=io.StringIO):
            path = Path(directory) / 'verdict.json'
            code = self.runner.main(['--focused', '--gate-module', 'test_alpha',
                                     '--verdict-path', str(path)])
            verdict = json.loads(path.read_text())
        self.assertEqual(code, 75)
        rerun.assert_not_called()
        self.assertFalse(verdict['passed'])
        self.assertFalse(verdict['failed_modules'])
        self.assertEqual(verdict['infrastructure_blockers'], blocked['infrastructure_blockers'])

    def test_contained_focused_composition_never_shards(self):
        with mock.patch.dict(os.environ, {"AGENTOS_VERIFICATION_CONTAINED": "1"}), \
                mock.patch.object(self.runner, "sharded_checks") as sharded, \
                mock.patch.object(self.runner, "focused_checks", return_value=[]), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.runner.main(["--focused", "--gate-module", "test_example"])
        sharded.assert_not_called()

    def test_operator_composition_shards_whole_modules_and_keeps_red_results(self):
        remaining = ['test_example.Proof.test_one']
        for code in (0, 1):
            row = {'checks': ['test_example'], 'exit_code': code, 'incomplete': False}
            with self.subTest(code=code), mock.patch.dict(os.environ, {'AGENTOS_VERIFICATION_CONTAINED': '0'}), \
                    mock.patch('agentos.verification_preflight.hazardous_test_modules', return_value=set()), \
                    mock.patch.object(self.runner, 'sharded_checks', return_value=([row], remaining)) as sharded, \
                    mock.patch.object(self.runner, 'focused_checks', return_value=[]) as pool, \
                    mock.patch.object(self.runner, 'isolated_check', side_effect=lambda checks, *a, c=code, **k: {
                        'checks': list(checks), 'exit_code': c, 'incomplete': False}), \
                    mock.patch('sys.stdout', new_callable=io.StringIO):
                # No real worker: its "ERROR: test_example" went straight to the
                # terminal, and the core's gate log read it as a real failure.
                result = self.runner.main(['--focused', '--gate-module', 'test_example'])
            self.assertEqual(result, 0 if code == 0 else 2)
            sharded.assert_called_once_with(['test_example'], [])
            pool.assert_called_once_with(remaining)

    def test_each_item_gets_its_own_budget_and_rehearsals_run_first(self):
        seen = []
        def run(checks, seconds, stop):
            seen.append((checks[0], seconds))
            return {"checks": checks, "exit_code": 0, "incomplete": False}
        with mock.patch.object(self.runner, "isolated_check", side_effect=run):
            results = self.runner.focused_checks(
                ["test_example", "tools/postgres_service_proof.py", "test_other"])
        self.assertEqual(seen[0], ("tools/postgres_service_proof.py", self.runner.EXTENDED_CHECK_SECONDS))
        self.assertEqual({name: seconds for name, seconds in seen[1:]},
                         {"test_example": self.runner.CHECK_SECONDS, "test_other": self.runner.CHECK_SECONDS})
        self.assertEqual([row["budget_seconds"] for row in results],
                         [self.runner.EXTENDED_CHECK_SECONDS, self.runner.CHECK_SECONDS, self.runner.CHECK_SECONDS])

    def test_item_that_cannot_fit_before_the_ceiling_is_not_started(self):
        clock = iter([0.0, 0.0, 100.0, 100.0, 100.0, 100.0, 100.0])
        with mock.patch.object(self.runner, "FOCUSED_SECONDS", 200), \
                mock.patch.object(self.runner.time, "monotonic", side_effect=lambda: next(clock, 100.0)), \
                mock.patch.object(self.runner, "isolated_check") as run:
            results = self.runner.focused_checks(["test_example", "tools/postgres_service_proof.py"])
        run.assert_not_called()
        by_name = {row["checks"][0]: row for row in results}
        for name in ("test_example", "tools/postgres_service_proof.py"):
            self.assertEqual(by_name[name]["exit_code"], 124)
            self.assertTrue(by_name[name]["incomplete"])
            self.assertEqual(by_name[name]["classification"], "infrastructure")
            self.assertIn("not started", by_name[name]["detail"])

    def test_methods_in_one_module_share_a_worker_without_losing_checks(self):
        checks = ["test_example.One.test_a", "test_example.Two.test_b"]
        with mock.patch.object(self.runner, "isolated_check", return_value={"exit_code": 0}) as run:
            self.runner.focused_checks(checks)
        self.assertEqual(run.call_args.args[0], checks)
        run.assert_called_once()

    def test_whole_module_covers_its_explicit_methods_without_repeating_them(self):
        checks = ["test_example", "test_example.One.test_a", "test_example.Two.test_b"]
        with mock.patch.object(self.runner, "isolated_check", return_value={"exit_code": 0}) as run:
            self.runner.focused_checks(checks)
        self.assertEqual(run.call_args.args[0], ["test_example"])

    def test_real_parent_cancellation_reaps_worker_before_fixture_removal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker = root / "worker.py"
            worker.write_text('''import os, signal, subprocess, sys, time
from pathlib import Path
root = Path(__file__).parent
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
def stop(*args):
    child.terminate()
    child.wait(timeout=5)
    (root / "cleaned").write_text(str(Path(os.environ["HOME"]).exists()))
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
(root / "ready").write_text(str(os.getpid()) + " " + str(child.pid) + " " + os.environ["HOME"])
while True: time.sleep(.01)
''')
            script = (f"import runpy; r=runpy.run_path({str(ROOT / 'tools/release_gate.py')!r}); "
                      f"f=r['isolated_check']; f.__globals__['__file__']={str(worker)!r}; "
                      "f(['fixture'], 20)")
            for sig in (signal.SIGINT, signal.SIGTERM):
                with self.subTest(signal=sig):
                    (root / "ready").unlink(missing_ok=True)
                    (root / "cleaned").unlink(missing_ok=True)
                    parent = subprocess.Popen([sys.executable, "-c", script],
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    pids = []
                    try:
                        wait_until(lambda: (root / "ready").exists(),
                                   describe="cancellation fixture worker published its PID",
                                   evidence=lambda: {"parent_exit": parent.poll()})
                        parts = (root / "ready").read_text().split()
                        pids = [int(pid) for pid in parts[:2]]
                        parent.send_signal(sig)
                        # The parent's cleanup waits up to 5 s for the child;
                        # under gate load a fixed 8 s bound flaked (PR 1901's
                        # gate, 2026-11-22). The bound only backstops a stuck parent.
                        parent.wait(timeout=load_scaled(8))
                        self.assertEqual((root / "cleaned").read_text(), "True")
                        self.assertFalse(Path(parts[2]).exists())
                        for pid in pids:
                            with self.assertRaises(ProcessLookupError):
                                os.kill(pid, 0)
                    finally:
                        if parent.poll() is None:
                            parent.kill()
                            parent.wait()
                        for pid in pids:
                            try:
                                os.kill(pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass


class RemoteContainedProofTest(unittest.TestCase):
    def setUp(self):
        from agentos.runner.fly_gate import ShardVerdict
        self.runner = load_runner()
        self.proofs = sorted(self.runner.CONTAINED_VERIFICATION_CHECKS)
        self.config = {"host": "fixture-mac", "hostname": "bound-mac", "python": "/fixture/python"}
        self.remote = mock.Mock()
        self.remote.prepared.return_value = contextlib.nullcontext(self.remote)
        self.red = set()
        self.remote.execute_native_group.side_effect = lambda request: ShardVerdict(
            request.shard, request.modules, request.modules[0] not in self.red, "remote_macos",
            exit_code=1 if request.modules[0] in self.red else 0, output="remote proof output")
        self.factory = self.enterContext(mock.patch.object(self.runner.mac_gate, "RemoteMac", return_value=self.remote))
        self.load = self.enterContext(mock.patch.object(self.runner.mac_gate, "load_config", return_value=self.config))
        self.enterContext(mock.patch("agentos.runner.verify._containment_provider", return_value=("unavailable", False)))
        self.enterContext(mock.patch.object(self.runner.sys, "platform", "linux"))
        self.enterContext(mock.patch.object(self.runner.subprocess, "check_output", return_value="b" * 40))
        self.enterContext(mock.patch.dict(os.environ, {"AGENTOS_VERIFICATION_CONTAINED": "0"}))
        self.enterContext(mock.patch("agentos.verification_preflight.hazardous_test_modules", return_value=set()))
        self.local = self.enterContext(mock.patch.object(self.runner, "release_checks", side_effect=lambda names, *a, **k: (
            [{"checks": names, "exit_code": 0, "incomplete": False}], False)))
        self.isolated = self.enterContext(mock.patch.object(self.runner, "isolated_check", return_value={
            "checks": list(SMOKE_CHECKS), "exit_code": 0, "incomplete": False}))
        self.rerun = self.enterContext(mock.patch.object(self.runner, "rerun_failed", return_value=[
            {"checks": ["test_example"], "exit_code": 0, "incomplete": False}]))
        self.enterContext(mock.patch("sys.stdout", new_callable=io.StringIO))

    def gate(self, *, focused=False, extra=(), flags=()):
        selected = [*self.proofs, "test_example", *extra]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "remote-verdict.json"
            argv = [flag for name in selected for flag in ("--gate-module", name)]
            code = self.runner.main([*(["--focused"] if focused else []), *flags, *argv, "--verdict-path", str(path)])
            return code, json.loads(path.read_text())

    def test_each_selected_proof_runs_on_the_bound_remote_in_merge_and_release_gates(self):
        browser = "tools/postgres_browser_sessions_proof.py"
        for focused in (False, True):
            with self.subTest(focused=focused):
                self.remote.execute_native_group.reset_mock()
                code, verdict = self.gate(focused=focused, extra=() if focused else (browser,))
                self.assertEqual(code, 0)
                self.factory.assert_called_with(self.config, self.runner.ROOT, "b" * 40)
                self.load.assert_called_with(Path.home() / ".config/agentos/mac-gate.json")
                self.assertEqual([call.args[0].modules for call in self.remote.execute_native_group.call_args_list],
                                 [(name,) for name in self.proofs])
                rows = [row for row in verdict["checks"] if row.get("source") == "remote_macos"]
                self.assertEqual([row["checks"] for row in rows], [[name] for name in self.proofs])
                self.assertTrue(set(self.proofs) <= set(verdict["executed_checks"]))
                self.assertTrue(set(self.proofs) <= set(verdict["required_checks"]))
                self.assertFalse(set(self.proofs) & set(verdict["not_applicable"]))
                self.assertFalse(set(self.proofs) & set(verdict["deferred_checks"]))
                self.assertEqual(self.local.call_args.args[0], ["test_example"])
                if not focused:
                    self.assertIn("qualified_native_browser_host_required", verdict["not_applicable"][browser])
        self.assertEqual(self.isolated.call_args_list,
                         [mock.call([name], self.runner.SMOKE_SECONDS) for name in SMOKE_CHECKS])
        self.rerun.assert_not_called()

    def test_plan_keeps_remote_proofs_even_if_configuration_is_invalid(self):
        selected = [*self.proofs, "test_example"]
        for error in (None, self.runner.mac_gate.MacGateError("invalid configuration")):
            with self.subTest(error=error), mock.patch.object(self.runner, "candidate_scope", return_value={
                    "kind": "focused", "modules": selected}):
                self.load.side_effect = error
                plan = self.runner.release_plan("a" * 40)
                self.assertEqual(plan["scope"]["modules"], selected)
                self.assertNotIn("host_inapplicable", plan["scope"])
        self.factory.assert_not_called()

    def test_native_deferral_never_sends_configured_remote_proofs_to_the_core(self):
        for focused in (False, True):
            with self.subTest(focused=focused):
                self.remote.execute_native_group.reset_mock()
                code, verdict = self.gate(focused=focused, flags=("--defer-native",))
                self.assertEqual(code, 0)
                self.assertEqual(self.remote.execute_native_group.call_count, len(self.proofs))
                self.assertFalse(set(self.proofs) & set(verdict["deferred_checks"]))
                self.assertEqual(self.local.call_args.args[0], ["test_example"])

    def test_remote_red_is_never_rerun_on_core_or_erased_by_local_rerun(self):
        self.enterContext(mock.patch("agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY", False))
        proof = self.proofs[1]
        self.red.add(proof)
        self.local.side_effect = None
        self.local.return_value = ([{"checks": ["test_example"], "exit_code": 1, "incomplete": False}], False)
        code, verdict = self.gate()
        self.assertEqual(code, 2)
        self.assertFalse(verdict["passed"])
        self.assertEqual(verdict["failed_modules"], ["test_example", proof])
        self.assertEqual(verdict["rerun"]["rescued"], [])
        self.rerun.assert_called_once_with(["test_example"], [])
        self.assertEqual(self.remote.execute_native_group.call_count, len(self.proofs))
        self.assertEqual(self.isolated.call_args_list,
                         [mock.call([name], self.runner.SMOKE_SECONDS) for name in SMOKE_CHECKS])

    def test_remote_only_red_is_not_rerun(self):
        self.enterContext(mock.patch("agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY", False))
        self.red.update(self.proofs)
        code, verdict = self.gate()
        self.assertEqual(code, 2)
        self.assertEqual(verdict["failed_modules"], self.proofs)
        self.rerun.assert_not_called()

    def test_invalid_config_or_unprepared_mac_names_every_owed_proof_as_blocked(self):
        self.enterContext(mock.patch("agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY", False))
        failures = ((self.load, ValueError("invalid JSON")),
                    (self.load, self.runner.mac_gate.MacGateError("owner-only configuration required")),
                    (self.remote.prepared, self.runner.mac_gate.MacGateError("Mac not prepared")))
        for target, error in failures:
            for focused in (False, True):
                with self.subTest(error=str(error), focused=focused):
                    target.side_effect = error
                    code, verdict = self.gate(focused=focused)
                    target.side_effect = None
                    self.assertEqual(code, 75)
                    self.assertFalse(verdict["passed"])
                    self.assertEqual(verdict["not_applicable"], {})
                    blocker, = verdict["infrastructure_blockers"]
                    self.assertEqual(blocker["reason"], "mac_gate_unavailable")
                    self.assertEqual(blocker["checks"], self.proofs)
                    self.assertIn(str(error), blocker["detail"])
        self.remote.execute_native_group.assert_not_called()
        self.rerun.assert_not_called()


    # Owner ruling 2026-11-16: a red or unreachable Mac never blocks.

    def assert_advisory(self, code, verdict, names):
        self.assertEqual(code, 0)
        self.assertTrue(verdict["passed"])
        self.assertEqual(verdict["macos_advisory"], names)
        self.assertTrue(set(names) <= set(verdict["deferred_checks"]))
        self.assertFalse(set(names) & set(verdict["executed_checks"]))
        self.assertEqual(verdict["infrastructure_blockers"], [])

    @mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', True)  # advisory mode
    def test_remote_red_is_advisory_and_owed(self):
        proof = self.proofs[1]
        self.red.add(proof)
        code, verdict = self.gate()
        self.assert_advisory(code, verdict, [proof])
        self.assertEqual(verdict["failed_modules"], [])
        self.rerun.assert_not_called()

    @mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', True)  # advisory mode
    def test_unprepared_mac_is_advisory_and_owed(self):
        self.remote.prepared.side_effect = self.runner.mac_gate.MacGateError("Mac not prepared")
        for focused in (False, True):
            with self.subTest(focused=focused):
                code, verdict = self.gate(focused=focused)
                self.assert_advisory(code, verdict, self.proofs)
        self.remote.execute_native_group.assert_not_called()

    @mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', True)  # advisory mode
    def test_local_red_stays_red_beside_an_advisory_mac(self):
        self.red.add(self.proofs[0])
        self.local.side_effect = None
        self.local.return_value = ([{"checks": ["test_example"], "exit_code": 1, "incomplete": False}], False)
        self.rerun.return_value = [{"checks": ["test_example"], "exit_code": 1, "incomplete": False}]
        code, verdict = self.gate()
        self.assertEqual(code, 2)
        self.assertFalse(verdict["passed"])
        self.assertEqual(verdict["macos_advisory"], [self.proofs[0]])

    def test_sharded_macos_advisory_modules_are_owed_not_covered(self):
        self.local.side_effect = lambda names, *a, **k: ([{
            "checks": names, "exit_code": 0, "incomplete": False,
            "macos_advisory": ["test_gate"]}], False)
        code, verdict = self.gate(extra=("test_gate",))
        self.assertEqual(code, 0)
        self.assertIn("test_gate", verdict["macos_advisory"])
        self.assertIn("test_gate", verdict["deferred_checks"])
        self.assertNotIn("test_gate", verdict["executed_checks"])

    def test_shard_row_carries_the_child_macos_advisory(self):
        def shard(argv, **kwargs):
            Path(argv[argv.index("--verdict-path") + 1]).write_text(json.dumps({
                "passed": True, "complete": True, "failed_modules": [], "wedged_modules": [],
                "macos_advisory": [{"shard": 2, "modules": ["test_gate"], "reason": "macos_failed"}]}))
            return subprocess.CompletedProcess(argv, 0)
        with mock.patch.object(self.runner.subprocess, "run", side_effect=shard):
            row, = self.runner.shard_checks(["test_alpha", "test_gate"], [])
        self.assertEqual(row["exit_code"], 0)
        self.assertEqual(row["macos_advisory"], ["test_gate"])
        self.assertEqual({item["check"]: item["passed"] for item in row["module_results"]},
                         {"test_alpha": True, "test_gate": False})


class FlyCommandProofTest(unittest.TestCase):
    """Eligible command proofs run on Fly gate Machines, never silently on the core.

    tools/test_gate.py is a fake transport here: it writes the verdict a
    Fly run would, so no network, credential, Machine or database is used.
    """

    WORK = "tools/postgres_work_query_proof.py"
    ROWS = "tools/postgres_operator_rows_proof.py"
    FLY = ["--fly-candidate", "a" * 40, "--fly-image", "registry.fly.io/gate@sha256:" + "b" * 64,
           "--fly-app", "app", "--fly-region", "sjc"]
    UNAVAILABLE = {"reason": "fly_configuration_invalid", "retryable": True,
                   "detail": "all Fly offload options must be supplied together"}

    def setUp(self):
        self.runner = load_runner()
        self.enterContext(mock.patch('tools.mac_gate.load_config', return_value=None))
        self.enterContext(mock.patch.dict(os.environ, {"AGENTOS_VERIFICATION_CONTAINED": "0"}))
        self.enterContext(mock.patch.object(self.runner, "host_inapplicable_checks", return_value={}))
        self.enterContext(mock.patch('sys.stderr', new_callable=io.StringIO))
        self.dispatched, self.local = [], []

    def fly(self, statuses=lambda index, name: proof_status(index, name), blockers=(), code=0):
        """Stand in for tools/test_gate.py --release-check and its Fly verdict."""
        def run(argv, **kwargs):
            checks = [argv[i + 1] for i, value in enumerate(argv) if value == "--release-check"]
            self.dispatched.append(checks)
            self.assertNotIn("--fly-allow-local-fallback", argv)
            rows = [statuses(index, name) for index, name in enumerate(checks, 1)]
            Path(argv[argv.index("--verdict-path") + 1]).write_text(json.dumps({
                "schema": "agentos.gate-verdict.v1", "passed": code == 0, "complete": True,
                "failed_modules": [], "wedged_modules": [], "fly_reconciliation_complete": True,
                "infrastructure_blockers": [dict(item) for item in blockers],
                "shard_status": [row for row in rows if row]}))
            return subprocess.CompletedProcess(argv, code)
        return mock.patch.object(self.runner.subprocess, "run", side_effect=run)

    def isolated(self, codes=None):
        def run(checks, seconds, *args, **kwargs):
            self.local.append((checks, seconds))
            return {"checks": checks, "exit_code": (codes or {}).get(checks[0], 0), "incomplete": False,
                    "failures": [{"test": checks[0], "detail": "local red", "classification": "unknown"}]
                    if (codes or {}).get(checks[0]) else []}
        return mock.patch.object(self.runner, "isolated_check", side_effect=run)

    def gate(self, *options, modules=(WORK, ROWS, "test_example.Case.test_local")):
        with tempfile.TemporaryDirectory() as directory, mock.patch("sys.stdout", new_callable=io.StringIO):
            path = Path(directory) / "verdict.json"
            code = self.runner.main([*(item for name in modules for item in ("--gate-module", name)),
                                     *options, "--verdict-path", str(path)])
            return code, json.loads(path.read_text())

    def test_eligible_proofs_use_fly_with_unchanged_selection_and_host_restrictions(self):
        from tools.release_browser_proof import CHECK
        load, service = "tools/postgres_load_proof.py", "tools/postgres_service_proof.py"
        selected = [self.WORK, load, service, "tools/unregistered_proof.py", self.ROWS, "test_example.Case.test_x"]
        for options, offloaded in ((self.FLY, [self.WORK, self.ROWS]), ([], [])):
            with self.subTest(fly=bool(options)), \
                    mock.patch.object(self.runner, "fly_proof_checks", side_effect=lambda names, *a, **k: [
                        {"checks": [name], "exit_code": 0, "placement": "fly"} for name in names]) as fly, \
                    mock.patch.object(self.runner, "focused_checks", side_effect=lambda names, *a, **k: [
                        {"checks": [name], "exit_code": 0} for name in names]) as pool:
                rows, _ = self.runner.release_checks(selected, options)
            self.assertEqual(fly.call_args.args[0], offloaded)
            self.assertEqual(pool.call_args.args[0], [name for name in selected if name not in offloaded])
            self.assertEqual(sorted(name for row in rows for name in row["checks"]), sorted(selected))
        # Disk, containment, browser and smoke placement are unchanged.
        self.assertEqual(self.runner.fly_command_proofs([load, service, CHECK, "tools/postgres_cli_startup_proof.py",
                                                         "tools/unregistered_proof.py"]), [])

    def test_release_gate_runs_each_proof_on_its_own_machine_with_its_budget_in_the_receipt(self):
        with self.fly(), self.isolated():
            code, verdict = self.gate(*self.FLY)
        self.assertEqual(code, 0)
        self.assertEqual(self.dispatched, [[self.WORK, self.ROWS]])
        self.assertNotIn(self.WORK, [checks[0] for checks, _ in self.local])
        self.assertIn((["test_example.Case.test_local"], self.runner.CHECK_SECONDS), self.local)
        rows = {row["checks"][0]: row for row in verdict["checks"] if row.get("placement") == "fly"}
        self.assertEqual({name: row["budget_seconds"] for name, row in rows.items()},
                         {self.WORK: 300, self.ROWS: 1500})
        self.assertEqual({row["output_artifact"] for row in rows.values()}, {"/evidence/1.log", "/evidence/2.log"})
        self.assertTrue(verdict["fly_reconciliation_complete"])
        self.assertTrue({self.WORK, self.ROWS} <= set(verdict["executed_checks"]))
        self.assertTrue({self.WORK, self.ROWS} <= set(verdict["required_checks"]))
        self.assertNotIn("fly_fallbacks", verdict)

    def test_remote_red_is_retained_and_reruns_only_on_fly(self):
        red = lambda index, name: proof_status(index, name, 1 if name == self.WORK else 0, failures=[
            {"test": name, "detail": "AssertionError: remote red", "classification": "unknown"}]
            if name == self.WORK else [])
        with self.fly(red), self.isolated():
            code, verdict = self.gate(*self.FLY, "--fly-allow-local-fallback")
        self.assertEqual(code, 2)
        # The rerun is one Fly Machine run of the red proof, never the core.
        self.assertEqual(self.dispatched, [[self.WORK, self.ROWS], [self.WORK]])
        self.assertNotIn(self.WORK, [checks[0] for checks, _ in self.local])
        self.assertEqual(verdict["failed_modules"], [self.WORK])
        self.assertIn("AssertionError: remote red", verdict["rerun"]["first_attempt"]["failures"][0]["evidence"])
        self.assertNotIn("fly_fallbacks", verdict)

    def test_unavailable_fly_uses_the_local_pool_with_its_reason_and_original_results(self):
        with self.fly(lambda index, name: None, [self.UNAVAILABLE], 75), \
                self.isolated({self.ROWS: 1}):
            code, verdict = self.gate(*self.FLY, "--fly-allow-local-fallback")
        self.assertEqual(code, 2, "the local red stands")
        self.assertIn(([self.WORK], 300), self.local)
        self.assertIn(([self.ROWS], 1500), self.local)
        rows = {row["checks"][0]: row for row in verdict["checks"] if row.get("fly_fallback")}
        self.assertEqual(set(rows), {self.WORK, self.ROWS})
        for name, row in rows.items():
            [fallback] = row["fly_fallback"]
            self.assertEqual(row["placement"], "local_pool")
            self.assertEqual(fallback["reason"],
                             "fly_configuration_invalid: all Fly offload options must be supplied together")
            self.assertEqual(fallback["fly_attempt"]["exit_code"], 75)
        self.assertEqual((rows[self.WORK]["exit_code"], rows[self.ROWS]["exit_code"]), (0, 1))
        self.assertEqual(verdict["failed_modules"], [self.ROWS])
        self.assertEqual(sorted(item["check"] for item in verdict["fly_fallbacks"]), [self.ROWS, self.WORK])
        self.assertFalse([row for row in verdict["checks"] if row.get("placement") == "fly"])

    def test_without_the_explicit_fallback_unavailable_fly_blocks_instead(self):
        with self.fly(lambda index, name: None, [self.UNAVAILABLE], 75), self.isolated():
            code, verdict = self.gate(*self.FLY)
        self.assertEqual(code, 75)
        self.assertFalse(verdict["passed"])
        self.assertFalse({self.WORK, self.ROWS} & {checks[0] for checks, _ in self.local})
        self.assertNotIn("fly_fallbacks", verdict)

    def test_unresolved_machines_are_never_replayed_locally(self):
        unresolved = [
            {"shard": 1, "modules": [self.WORK], "reason": "fly_shard_unavailable", "machine_id": "m1",
             "stage": "report", "retryable": True},
            {"shard": 2, "modules": [self.ROWS], "reason": "fly_shard_unavailable", "machine_id": None,
             "stage": "create", "retryable": False}]
        with self.fly(lambda index, name: {"shard": index, "modules": [name], "status": "BLOCKED:fly"},
                      unresolved, 75), self.isolated():
            code, verdict = self.gate(*self.FLY, "--fly-allow-local-fallback")
        self.assertEqual(code, 75)
        self.assertEqual(len(self.dispatched), 1, "blocked work is never rerun")
        self.assertFalse({self.WORK, self.ROWS} & {checks[0] for checks, _ in self.local})
        rows = [row for row in verdict["checks"] if row.get("placement") == "fly"]
        self.assertTrue(all(row["fly_unresolved"] and row["exit_code"] == 75 for row in rows))
        # Only Fly that never held the proof may fall back.
        reason = self.runner.fly_unavailable_reason
        self.assertIsNone(reason(unresolved[:1]))
        self.assertIsNone(reason(unresolved[1:]))
        self.assertEqual(reason([{**unresolved[0], "stage": "boot"}]), "fly_shard_unavailable: boot")
        self.assertIsNone(reason([{**unresolved[0], "stage": "boot", "retryable": False}]))
        self.assertIsNone(reason([]))

    def test_merge_gate_defers_unavailable_fly_but_blocks_unresolved_work(self):
        for marker, expected in (({"fly_unavailable": "fly_configuration_invalid: options incomplete"}, 0),
                                 ({"fly_unresolved": True}, 75)):
            row = {"checks": [self.WORK], "exit_code": 75, "incomplete": False, "failed_modules": [],
                   "wedged_modules": [], "placement": "fly", "runner": "tools/test_gate.py",
                   "fly_reconciliation_complete": True,
                   "infrastructure_blockers": [{"reason": "fly_shard_unavailable", "retryable": True}], **marker}
            with self.subTest(marker=marker), \
                    mock.patch.object(self.runner.subprocess, "check_output", return_value="b" * 40), \
                    mock.patch.object(self.runner, "candidate_scope", return_value={
                        "kind": "focused", "modules": ["test_example", self.WORK],
                        "paths": ["agentos/storage/jobs.py"]}), \
                    mock.patch.object(self.runner, "native_shard_checks", return_value=[row]), \
                    mock.patch.object(self.runner, "release_checks", return_value=(
                        [{"checks": ["test_example"], "exit_code": 0, "incomplete": False}], False)):
                code, verdict = self.gate("--focused", "--base", "a" * 40, modules=())
            self.assertEqual(code, expected)
            self.assertEqual(self.WORK in verdict["deferred_checks"], expected == 0)


class PrelandingTest(unittest.TestCase):
    """The operator's fail-fast pass: local proofs only, one at a time."""

    def setUp(self):
        from tools.release_browser_proof import CHECK, SESSIONS_CHECK
        self.runner = load_runner()
        self.browser = [CHECK, SESSIONS_CHECK]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.artifacts = Path(tmp.name) / "artifacts"
        self.artifacts.mkdir()
        patcher = mock.patch.object(self.runner.tempfile, "mkdtemp", return_value=str(self.artifacts))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_prelanding(self, modules, codes):
        rows = iter(codes)
        with mock.patch.object(self.runner, "isolated_check", side_effect=lambda checks, *_a, **_k: {
                    "checks": checks, "exit_code": next(rows), "incomplete": False,
                    "classification": "unknown", "failures": [{"test": checks[0], "detail": "red"}]}) as run, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = self.runner.prelanding_checks(modules)
        return code, run, out.getvalue()

    def test_first_local_failure_stops_before_the_second_check(self):
        code, run, out = self.run_prelanding(self.browser, [1, 0])
        self.assertEqual(code, 2)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], [self.browser[0]])
        self.assertIn("PRE-LANDING FAILED: " + self.browser[0], out)
        self.assertTrue(self.artifacts.is_dir())

    def test_all_pass_runs_each_proof_alone_in_order(self):
        code, run, out = self.run_prelanding(self.browser, [0, 0])
        self.assertEqual(code, 0)
        self.assertEqual([call.args[:2] for call in run.call_args_list],
                         [([name], 300) for name in self.browser])
        self.assertNotIn("FAILED", out)

    def test_nothing_local_selected_skips_with_one_line(self):
        code, run, out = self.run_prelanding(["test_structure_ratchet", "test_example.Case.test_it"], [])
        self.assertEqual(code, 0)
        run.assert_not_called()
        self.assertEqual(out.strip().splitlines(), [
            "pre-landing: no local real-environment proof selected; skipping"])

    def test_main_uses_the_landing_selection_and_records_nothing(self):
        selected = [self.browser[0], "tools/postgres_service_proof.py", "tools/example_proof.py", "test_example"]
        never = mock.Mock(side_effect=AssertionError("pre-landing must not run remote or pool work"))
        with mock.patch.object(self.runner.subprocess, "check_output", return_value="b" * 40), \
                mock.patch.object(self.runner, "candidate_scope", return_value={"kind": "focused", "modules": selected}), \
                mock.patch("agentos.verification_preflight.hazardous_test_modules", return_value=set()), \
                mock.patch.object(self.runner, "native_shard_checks", never), \
                mock.patch.object(self.runner, "release_checks", never), \
                mock.patch.object(self.runner, "focused_checks", never), \
                mock.patch.object(self.runner, "isolated_check", return_value={"exit_code": 0}) as run, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = self.runner.main(["--prelanding", "--base", "a" * 40])
        self.assertEqual(code, 0)
        self.assertEqual([call.args[0] for call in run.call_args_list], [[self.browser[0]]])
        self.assertNotIn("agentos.gate-verdict.v1", out.getvalue())


class BrowserProofArtifactTest(unittest.TestCase):
    def setUp(self):
        from tools import release_browser_proof
        self.bridge = release_browser_proof
        fixture = tempfile.TemporaryDirectory(prefix='browser-artifact-contract-')
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.output = self.root / 'retained'
        self.output.mkdir()
        harness = self.output / 'harness.py'
        harness.write_text('# reviewed proof fixture\n')
        self.binding = {'directory': str(self.output), 'candidate': 'a' * 40, 'tree': 'b' * 40,
            'harness_sha256': self.bridge.digest(harness), 'browser_executable': '/qualified/headless_shell',
            'browser_sha256': 'c' * 64}
        self.payload = {'schema': 'agentos.pipeline-recovery-browser-proof.v1', **self.binding,
            'candidate_clean': True, 'passed': True, 'elapsed_seconds': 1.25,
            'browser_version': 'fixture browser', 'observations': [], 'artifacts': [],
            'product_findings': [{'code': 'response_error_screen_reader_only', 'followup': 'C02'}]}
        for viewport in ('desktop', 'phone'):
            for scenario in ('resume', 'defer', 'abandon', 'failed-response'):
                label = f'browser-{viewport}-{scenario}'
                stages = ('before', 'after', 'viewport') if scenario == 'failed-response' else ('before', 'after')
                names = [label + '-' + stage + '.png' for stage in stages]
                for name in names:
                    path = self.output / name
                    path.write_bytes(b'\x89PNG\r\n\x1a\n' + name.encode())
                    self.payload['artifacts'].append({'name': name, 'bytes': path.stat().st_size,
                                                      'sha256': self.bridge.digest(path)})
                self.payload['observations'].append({'viewport': viewport, 'scenario': scenario,
                                                    'passed': True, 'screenshots': names})
        self.write_report()

    def write_report(self):
        (self.output / 'report.json').write_text(json.dumps(self.payload))

    def test_scrubbed_worker_receives_only_fixed_browser_and_retains_actual_artifacts(self):
        runner = load_runner()
        def worker(argv, **kwargs):
            env = kwargs['env']
            self.assertNotEqual(env['HOME'], os.environ.get('HOME'))
            self.assertEqual(env[self.bridge.BROWSER_ENV], self.binding['browser_executable'])
            self.assertEqual(env[self.bridge.ARTIFACT_ENV], str(self.output))
            self.assertNotIn('AGENTOS_AGENT_TOKEN', env)
            report = Path(argv[argv.index('--worker-result') + 1])
            report.write_text(json.dumps({'tests_run': 1, 'failures': [], 'cleanup_errors': []}))
            return mock.Mock(wait=mock.Mock(return_value=0), poll=mock.Mock(return_value=0))
        with mock.patch.object(self.bridge, 'prepare', return_value=self.binding), \
                mock.patch.object(runner.subprocess, 'Popen', side_effect=worker):
            result = runner.isolated_check([self.bridge.CHECK], 300, artifact_root=self.output)
        self.assertEqual(result['exit_code'], 0)
        self.assertTrue(result['proof_artifacts']['complete'])
        self.assertEqual(result['proof_artifacts']['product_findings'], self.payload['product_findings'])
        self.assertEqual(len(list(self.output.glob('*.png'))), 18)

    def test_missing_or_wrong_bound_evidence_never_qualifies_a_zero_exit(self):
        for change in ({'candidate': 'd' * 40}, {'browser_sha256': 'e' * 64},
                       {'passed': False}, {'candidate_clean': False}, {'elapsed_seconds': 301},
                       {'observations': []}):
            with self.subTest(change=change):
                original = dict(self.payload)
                self.payload.update(change)
                self.write_report()
                observed = self.bridge.collect(self.binding, exit_code=0)
                self.assertFalse(observed['complete'])
                self.assertIn('error', observed)
                self.payload = original
        (self.output / 'report.json').unlink()
        self.assertFalse(self.bridge.collect(self.binding, exit_code=0)['complete'])

    def test_image_escape_symlink_and_stale_bytes_are_rejected(self):
        image = self.payload['artifacts'][0]
        original_name = image['name']
        image['name'] = '../outside.png'
        self.write_report()
        self.assertEqual(self.bridge.collect(self.binding, exit_code=0)['error'], 'browser_artifact_name_invalid')
        image['name'] = original_name
        self.write_report()
        path = self.output / original_name
        data = path.read_bytes()
        path.write_bytes(b'changed')
        self.assertEqual(self.bridge.collect(self.binding, exit_code=0)['error'], 'browser_artifact_digest_mismatch')
        path.unlink()
        outside = self.root / 'outside.png'
        outside.write_bytes(data)
        path.symlink_to(outside)
        self.assertEqual(self.bridge.collect(self.binding, exit_code=0)['error'], 'browser_artifact_digest_mismatch')

    def test_unavailable_qualified_host_defers_without_fly_or_local_fallback(self):
        runner = load_runner()
        with mock.patch.object(self.bridge, 'prepare', side_effect=self.bridge.BrowserProofUnavailable('qualified_native_browser_host_required')), \
                mock.patch.object(runner.subprocess, 'Popen') as launch:
            result = runner.isolated_check([self.bridge.CHECK], 300, artifact_root=self.output)
        launch.assert_not_called()
        self.assertEqual(result['exit_code'], 75)
        self.assertEqual(result['failed_modules'], [])
        self.assertEqual(result['infrastructure_blockers'][0]['required_host'], 'qualified_native_browser')
        with mock.patch.object(self.bridge.sys, 'platform', 'linux'):
            with self.assertRaisesRegex(self.bridge.BrowserProofUnavailable, 'qualified_native_browser_host_required'):
                self.bridge.prepare([self.bridge.CHECK], self.root, self.output)

    def test_normal_focused_cli_retains_proof_with_and_without_verdict_path(self):
        runner = load_runner()
        binary = self.root / 'headless_shell'
        binary.write_bytes(b'qualified fixture runtime')
        state = self.root / 'private-state'
        state.mkdir()
        prepare = self.bridge.prepare
        bindings = []
        def prepared(*args):
            binding = prepare(*args)
            bindings.append(binding)
            return binding
        def worker(argv, **kwargs):
            binding = bindings[-1]
            destination = Path(binding['directory'])
            payload = {**self.payload, **binding}
            (destination / 'harness.py').write_bytes((runner.ROOT / self.bridge.CHECK).read_bytes())
            for artifact in payload['artifacts']:
                (destination / artifact['name']).write_bytes((self.output / artifact['name']).read_bytes())
            (destination / 'report.json').write_text(json.dumps(payload))
            Path(argv[argv.index('--worker-result') + 1]).write_text(json.dumps(
                {'tests_run': 1, 'failures': [], 'cleanup_errors': []}))
            return mock.Mock(wait=mock.Mock(return_value=0), poll=mock.Mock(return_value=0))
        for with_verdict in (False, True):
            with self.subTest(with_verdict=with_verdict), \
                    mock.patch.object(self.bridge, 'prepare', side_effect=prepared), \
                    mock.patch('agentos.visual_capture._chromium_executable', return_value=(binary, self.root)), \
                    mock.patch('agentos.paths.ensure_state_root', return_value=state), \
                    mock.patch.object(runner, 'candidate_scope', return_value={'kind': 'focused', 'modules': [self.bridge.CHECK]}), \
                    mock.patch.object(self.bridge.sys, 'platform', 'darwin'), \
                    mock.patch.object(self.bridge.subprocess, 'check_output', side_effect=['a' * 40, 'a' * 40, 'b' * 40]), \
                    mock.patch.object(runner.subprocess, 'Popen', side_effect=worker), \
                    mock.patch('sys.stdout', new_callable=io.StringIO):
                verdict = self.root / 'candidate.verdict.json'
                options = ['--verdict-path', str(verdict)] if with_verdict else []
                code = runner.main(['--focused', '--base', '0' * 40, *options])
            self.assertEqual(code, 0)
            directory = Path(bindings[-1]['directory'])
            expected = verdict.with_suffix('.artifacts') if with_verdict else state / 'verification-evidence/landing' / ('a' * 40)
            self.assertTrue(directory.is_relative_to(expected))
            self.assertTrue((directory / 'report.json').is_file())
            self.assertEqual(len(list(directory.glob('*.png'))), 18)

    def test_zero_child_exit_with_invalid_artifacts_is_a_required_failure(self):
        runner = load_runner()
        self.payload['candidate'] = 'd' * 40
        self.write_report()
        def child(argv, **kwargs):
            Path(argv[argv.index('--worker-result') + 1]).write_text(json.dumps(
                {'tests_run': 1, 'failures': [], 'cleanup_errors': []}))
            return mock.Mock(wait=mock.Mock(return_value=0), poll=mock.Mock(return_value=0))
        with mock.patch.object(self.bridge, 'prepare', return_value=self.binding), \
                mock.patch.object(runner.subprocess, 'Popen', side_effect=child):
            result = runner.isolated_check([self.bridge.CHECK], 300, artifact_root=self.output)
        self.assertEqual(result['exit_code'], 1)
        self.assertEqual(result['failures'][0]['test'], self.bridge.CHECK)
        self.assertEqual(result['failures'][0]['detail'], 'browser_report_binding_mismatch')

    def test_registered_browser_command_stays_in_host_pool_with_required_path_mapping(self):
        from agentos.release_checks import SUPPORT_CHECKS
        runner = load_runner()
        whole, remaining = runner.partition_checks([self.bridge.CHECK])
        self.assertEqual((whole, remaining), ([], [self.bridge.CHECK]))
        self.assertEqual(runner.item_budget(remaining), 300)
        for path in ('agentos/delivery_cards.py', 'agentos/storage/pipeline_choice_service.py',
                     'agentos/web/work.js', 'agentos/web/work-api.js', 'agentos/web/work-builds.js'):
            self.assertIn(self.bridge.CHECK, SUPPORT_CHECKS[path])

    def test_sessions_proof_requires_named_cases_images_and_no_skips(self):
        self.binding['check'] = self.bridge.SESSIONS_CHECK
        self.payload.update(schema='agentos.browser-sessions-proof.v1',
            test_ids=sorted(self.bridge.SESSION_CASES), cases=len(self.bridge.SESSION_CASES),
            failures=0, errors=0, skipped=0, production_connected=False,
            providers_invoked=False, user_browser_profile_used=False, artifacts=[])
        for name in self.bridge.SESSION_IMAGES:
            path = self.output / name
            path.write_bytes(b'\x89PNG\r\n\x1a\n' + name.encode())
            self.payload['artifacts'].append({'name': name, 'bytes': path.stat().st_size,
                                              'sha256': self.bridge.digest(path)})
        self.write_report()
        self.assertTrue(self.bridge.collect(self.binding, exit_code=0)['complete'])
        for change in ({'skipped': 1}, {'test_ids': []}, {'cases': 0}, {'failures': 1},
                       {'errors': 1}, {'providers_invoked': True}, {'artifacts': []},
                       {'production_connected': True}, {'user_browser_profile_used': True},
                       {'test_ids': [*sorted(self.bridge.SESSION_CASES), 'tests.unregistered.Case.test_extra'],
                        'cases': len(self.bridge.SESSION_CASES) + 1}):
            with self.subTest(change=change):
                original = dict(self.payload)
                self.payload.update(change)
                self.write_report()
                self.assertFalse(self.bridge.collect(self.binding, exit_code=0)['complete'])
                self.payload = original

    def test_sessions_proof_uses_qualified_host_pool_and_own_harness_binding(self):
        from agentos.release_checks import SUPPORT_CHECKS
        runner = load_runner()
        check = self.bridge.SESSIONS_CHECK
        self.assertEqual(runner.partition_checks([check]), ([], [check]))
        self.assertEqual(self.bridge.options([check], self.output), {'artifact_root': self.output})
        for path in ('agentos/browser_sessions.py', 'agentos/browser_http.py',
                     'agentos/brain_browser.py', 'agentos/storage/browser_jobs.py'):
            self.assertIn(check, SUPPORT_CHECKS[path])
        harness = self.root / check
        harness.parent.mkdir()
        harness.write_text('# exact session proof\n')
        browser = self.root / 'browser'
        browser.write_bytes(b'qualified runtime')
        with mock.patch.object(self.bridge.sys, 'platform', 'darwin'), \
                mock.patch('agentos.visual_capture._chromium_executable', return_value=(browser, self.root)), \
                mock.patch.object(self.bridge.subprocess, 'check_output', side_effect=['a' * 40, 'b' * 40]):
            binding = self.bridge.prepare([check], self.root, self.output)
        self.assertEqual(binding['check'], check)
        self.assertEqual(binding['harness_sha256'], self.bridge.digest(harness))
        self.assertIn('browser-sessions', binding['directory'])

    def test_native_alias_is_qualified_before_the_only_worker_home_is_scrubbed(self):
        runner = load_runner()
        binding = {**self.binding, 'check': self.bridge.SESSIONS_CHECK}
        calls = []
        def prepare(checks, _root, _artifacts):
            calls.append(('qualified', list(checks), os.environ.get('HOME')))
            return binding
        def worker(argv, **options):
            calls.append(('worker', argv[argv.index('--worker') + 1:], options['env']['HOME']))
            self.assertEqual(options['env'][self.bridge.BROWSER_ENV], binding['browser_executable'])
            Path(argv[argv.index('--worker-result') + 1]).write_text(json.dumps(
                {'tests_run': 1, 'failures': [], 'cleanup_errors': []}))
            return mock.Mock(wait=mock.Mock(return_value=0), poll=mock.Mock(return_value=0))
        with mock.patch.object(self.bridge, 'prepare', side_effect=prepare), \
                mock.patch.object(runner.subprocess, 'Popen', side_effect=worker), \
                mock.patch.object(self.bridge, 'collect', return_value={'complete': True, 'check': self.bridge.SESSIONS_CHECK}):
            rows = runner.focused_checks(['test_brain_browser_native', 'test_browser_sessions_native',
                                         self.bridge.SESSIONS_CHECK], artifact_root=self.output)
        self.assertEqual([row[0] for row in calls], ['qualified', 'worker'])
        self.assertEqual([row[1] for row in calls], [[self.bridge.SESSIONS_CHECK]] * 2)
        self.assertNotEqual(calls[0][2], calls[1][2])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['exit_code'], 0)



class ReceiptReuseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.deployer = Deployer(DeployConfig(repo=self.root, state_root=self.root, python=Path(sys.executable)))
        self.deployer._output = mock.Mock(side_effect=lambda *args, **kwargs: "tree" if args[0] == "show" else "base")
        self.evidence = self.root / "verification-evidence/deploy"
        self.evidence.mkdir(parents=True)
        self.receipt = {
            "schema": "agentos.deploy-gate-receipt.v1",
            "binding": {"head_commit": "composed", "tree": "tree",
                        "environment": environment_identity(Path(sys.executable)),
                        "command": [sys.executable, "-B", *GATE, "--gate-module", "test_structure_ratchet"]},
            "result": {"passed": True, "exit_code": 0,
                       "gate_scope": {"kind": "focused", "base_commit": "base", "modules": ["test_structure_ratchet"]}},
        }

    def cache(self):
        (self.evidence / "tree-tree.json").write_text(json.dumps(self.receipt))
        return self.deployer._cached_gate_receipt("merged")

    def test_same_tree_for_a_different_commit_reuses_deploy_proof(self):
        receipt = self.cache()
        self.assertEqual(receipt["binding"]["head_commit"], "merged")
        self.assertEqual(receipt["reused_from_commit"], "composed")

    def test_same_tree_landing_coverage_requires_its_exact_candidate(self):
        self.receipt["landing_coverage"] = {"complete": False, "covered_checks": [],
                                          "executed_checks": ["test_structure_ratchet"]}
        with mock.patch("agentos.release_checks.landing_coverage", return_value=["test_structure_ratchet"]):
            self.assertIsNone(self.cache())

    def test_cached_landing_contract_uses_candidate_files_instead_of_previous_release(self):
        from agentos.release_checks import GATE_CONTRACT_FILES, gate_contract_identity
        candidate = "merged"
        candidate_root = self.root / "candidate"
        candidate_files = {}
        for name in GATE_CONTRACT_FILES:
            for root in (self.root, candidate_root):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes((ROOT / name).read_bytes())
            path = candidate_root / name
            if name in ("tests/gate_manifest.json", "agentos/architecture_modules.json"):
                path.write_bytes(path.read_bytes() + b"\n")
            candidate_files[name] = path.read_bytes()
        self.assertNotEqual(gate_contract_identity(candidate_root), gate_contract_identity(self.root))
        checks = ["test_structure_ratchet"]
        attempt = record_landing_receipt(self.root, candidate=candidate, tree="tree", base_commit="base",
            verdict={"passed": True, "complete": True, "required_checks": checks, "executed_checks": checks,
                     "checks": [{"checks": checks, "exit_code": 0}]},
            exit_code=0, python=sys.executable, contract_root=candidate_root)
        record_landing_push(self.root, candidate=candidate, tree="tree", record_id=attempt["record_id"], exit_code=0)
        self.receipt["binding"]["head_commit"] = candidate
        self.receipt["binding"]["command"] = [sys.executable, "-B", *GATE]
        self.receipt["landing_coverage"] = self.deployer._landing_coverage(candidate, "tree",
            self.evidence / f"{candidate}.json", checks, candidate_root)
        self.assertEqual(self.receipt["landing_coverage"]["covered_checks"], checks)
        (self.evidence / f"{candidate}.json").write_text(json.dumps(self.receipt))
        def git_show(argv, **kwargs):
            self.assertEqual(argv[:2], ["git", "show"])
            self.assertEqual(kwargs["cwd"], self.root)
            commit, name = argv[2].split(":", 1)
            self.assertEqual(commit, candidate)
            return candidate_files[name]
        with mock.patch("agentos.release_checks.subprocess.check_output", side_effect=git_show) as read:
            self.assertEqual(self.deployer._cached_gate_receipt(candidate), self.receipt)
        self.assertEqual(read.call_count, len(GATE_CONTRACT_FILES))

    def test_environment_or_base_change_requires_new_proof(self):
        self.receipt["binding"]["environment"] = "different"
        self.assertIsNone(self.cache())

    def test_exact_candidate_with_stale_base_requests_fresh_proof(self):
        self.receipt["binding"]["head_commit"] = "merged"
        self.receipt["result"]["gate_scope"]["base_commit"] = "composition-base"
        (self.evidence / "merged.json").write_text(json.dumps(self.receipt))
        self.assertIsNone(self.deployer._cached_gate_receipt("merged"))
        self.receipt["binding"]["environment"] = environment_identity(Path(sys.executable))
        self.receipt["result"]["gate_scope"]["base_commit"] = "different"
        self.assertIsNone(self.cache())

    def test_wrong_tree_or_changed_command_cannot_be_reused(self):
        for key, value in (("tree", "wrong"), ("command", ["true"])):
            with self.subTest(key=key):
                original = self.receipt["binding"][key]
                self.receipt["binding"][key] = value
                with self.assertRaises(DeployError):
                    self.cache()
                self.receipt["binding"][key] = original

    def test_red_receipt_cannot_be_reused(self):
        # A red receipt is the gate's own record of a failure, never proof:
        # it is not reused, and since #1181 it no longer aborts the cycle
        # either (that spent the recorded flake rerun without re-gating).
        self.receipt["result"]["passed"] = False
        self.assertIsNone(self.cache())

    def test_explicit_full_suite_receipt_does_not_replace_release_proof(self):
        self.receipt["binding"]["command"] = [sys.executable, "-B", "tools/test_gate.py"]
        self.receipt["result"]["gate_scope"] = {"kind": "full", "reason": "explicit_operator_request"}
        self.assertIsNone(self.cache())

    def test_focused_composition_still_requires_grant_and_exact_command(self):
        remote = SimpleNamespace(prospective_deploy_gate=lambda: None, push_gated_main=lambda: None)
        verification = {"argv": ["python3", "tools/release_gate.py", "--focused"], "source": "README@base"}
        self.assertTrue(prospective_merge_authority(
            verification=verification, base_branch="main", grant=object(), remote=remote))
        self.assertFalse(prospective_merge_authority(
            verification=verification, base_branch="main", grant=None, remote=remote))
        verification["argv"].append("--worker")
        self.assertFalse(prospective_merge_authority(
            verification=verification, base_branch="main", grant=object(), remote=remote))


class BrowserSuiteProcessTest(unittest.TestCase):
    """Actual disposable child processes; no Chromium, providers or live state."""
    def setUp(self):
        from tools import postgres_browser_sessions_proof as proof
        self.proof = proof
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.output = self.root / 'evidence'; self.output.mkdir()
        self.binding = {key: 'fixture-' + key for key in proof.BINDING_KEYS}
        self.script = self.root / 'child.py'
        self.script.write_text('''
import json,os,signal,subprocess,sys,time,unittest
from pathlib import Path
from tools import postgres_browser_sessions_proof as proof
name,folder,mode=sys.argv[1:]
output=Path(folder)
binding=json.loads((output.parent/'binding.json').read_text())
if mode=='binding' and name=='host':binding['candidate']='wrong candidate'
if mode=='cancel_native' and name=='brain':
    from tests.native_case import NativeCase
    Base=NativeCase
else:Base=unittest.TestCase
class Case(Base):
    def test_first(self):
        if mode in ('cancel_native','deadline'):
            child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],start_new_session=True)
            (output/'owned-pid').write_text(str(child.pid))
            def close_child():
                child.terminate();child.wait(timeout=5)
                (output/'reaped').write_text('yes')
            self.addCleanup(close_child)
            if name=='brain' and mode=='cancel_native':
                from psycopg.rows import tuple_row
                with self.admin.cursor(row_factory=tuple_row) as cursor:
                    cursor.execute('SHOW data_directory')
                    data=Path(cursor.fetchone()[0])
                (output/'postgres-data').write_text(str(data))
        (output/'ready').write_text(str(os.getpid()))
        other=output.parent/('host' if name=='brain' else 'brain')/'ready'
        until=time.monotonic()+5
        while not other.exists() and time.monotonic()<until:time.sleep(.01)
        self.assertTrue(other.exists(),'both independent suites must start')
        if mode=='uncooperative':
            signal.signal(signal.SIGTERM,signal.SIG_IGN)
            (output/'ignoring-term').write_text('yes')
            time.sleep(60)
        if mode in ('cancel_native','deadline'):time.sleep(60)
    def test_second(self):
        if mode=='failure' and name=='brain':self.fail('exact fixture assertion')
        if mode=='skip' and name=='host':self.skipTest('exact fixture skip')
def close_cluster():
    if hasattr(Case,'_cluster'):Case._cluster.close()
result=proof._run_suite(unittest.defaultTestLoader.loadTestsFromTestCase(Case),output,binding,cleanup=close_cluster)
raise SystemExit(0 if result['passed'] else 1)
''')

    def run_children(self, mode, seconds=20):
        with mock.patch.object(self.proof, '_suite_command', side_effect=lambda name, output, _binaries:
                [sys.executable, '-B', str(self.script), name, str(output), mode]):
            children, interrupted = self.proof._run_children(
                self.output, self.binding, None, time.monotonic() + seconds)
        report = {}
        self.proof._aggregate(report, children, interrupted)
        return report

    def test_concurrent_children_keep_all_results_and_case_timings(self):
        report = self.run_children('pass')
        self.assertTrue(report['passed'], report)
        self.assertEqual(report['cases'], 4)
        self.assertEqual(len({child['pid'] for child in report['children']}), 2)
        self.assertEqual({child['suite'] for child in report['children']}, {'brain', 'host'})
        self.assertEqual(len(report['case_timings']), 4)
        self.assertTrue(all(row['status'] == 'passed' for row in report['case_timings']))
        self.assertEqual(self.proof.SECONDS, 300)

    def test_real_failures_skips_and_wrong_binding_cannot_pass(self):
        for mode, key in (('failure', 'failures'), ('skip', 'skipped'), ('binding', None)):
            with self.subTest(mode=mode):
                self.output = self.root / mode; self.output.mkdir()
                report = self.run_children(mode)
                self.assertFalse(report['passed'])
                self.assertEqual(report['cases'], 4, 'a failed suite must not suppress the other suite')
                if key:
                    self.assertEqual(report[key], 1)
                    self.assertTrue(any(child['exit_code'] == 1 for child in report['children']))
                else:
                    self.assertFalse(report['children'][1]['binding_valid'])

    def assert_drained(self, report):
        self.assertFalse(report['passed'])
        self.assertTrue(report['interrupted'])
        self.assertEqual(report['cases'], 2)
        for child in report['children']:
            self.assertNotEqual(child['exit_code'], 0)
            self.assertFalse(child['complete'])
            self.assertTrue(child['cleanup_complete'], child)
            self.assertEqual(child['case_timings'][0]['status'], 'interrupted')
            folder = self.output / child['suite']
            self.assertEqual((folder / 'reaped').read_text(), 'yes')
            for pid in (child['pid'], int((folder / 'owned-pid').read_text())):
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)

    def test_deadline_drains_both_children_and_keeps_partial_status(self):
        # Each child sleeps 60 s in its first case. A 1 s deadline expired before
        # both children reached it on the loaded Linux core (2026-10-31).
        self.assert_drained(self.run_children('deadline', seconds=5))

    def test_expired_global_deadline_never_starts_a_child(self):
        with mock.patch.object(self.proof.subprocess, 'Popen') as launch:
            report = self.run_children('pass', seconds=-1)
        launch.assert_not_called()
        self.assertFalse(report['passed'])
        self.assertEqual(report['unstarted_suites'], ['brain', 'host'])

    def test_fixed_suites_keep_every_registered_native_case(self):
        import importlib
        from tools.release_browser_proof import SESSION_CASES
        def identities(suite):
            return [identity for test in suite for identity in
                    (identities(test) if isinstance(test, unittest.TestSuite) else [test.id()])]
        modules = {name: importlib.import_module(module) for name, module in self.proof.SUITES.items()}
        selected = [identities(self.proof._partition(name, modules)) for name in self.proof.SUITES]
        self.assertEqual([len(group) for group in selected], [4, 11])
        self.assertEqual([sum('test_resident_image_guided_model_' in identity for identity in group)
                          for group in selected], [1, 1])
        self.assertEqual(sum(map(len, selected)), len(SESSION_CASES))
        self.assertEqual({identity for group in selected for identity in group}, SESSION_CASES)

    def interrupted_children(self, mode):
        failures, stop = [], threading.Event()
        signaled = []
        def interrupt():
            deadline = time.monotonic() + 10
            while not stop.wait(.01):
                marker = 'ignoring-term' if mode == 'uncooperative' else 'ready'
                if all((self.output / name / marker).exists() for name in self.proof.SUITES):
                    signaled.append(time.monotonic())
                    os.kill(os.getpid(), signal.SIGTERM)
                    return
                if time.monotonic() >= deadline:
                    failures.append('disposable children did not become ready')
                    return
        observer = threading.Thread(target=interrupt)
        observer.start()
        try:
            report = self.run_children(mode)
        finally:
            stop.set()
            observer.join(5)
        self.assertFalse(failures, failures)
        self.assertFalse(observer.is_alive())
        self.assertTrue(report['interrupted'], report)
        return report, time.monotonic() - signaled[0]

    def test_parent_interrupt_reaps_owned_children_and_native_postgres(self):
        report, _elapsed = self.interrupted_children('cancel_native')
        self.assert_drained(report)
        data = Path((self.output / 'brain/postgres-data').read_text())
        self.assertFalse(data.exists(), 'the disposable native cluster must be stopped and removed')

    def test_uncooperative_children_are_killed_and_reaped_before_outer_grace(self):
        report, elapsed = self.interrupted_children('uncooperative')
        self.assertLess(self.proof.CHILD_TERM_SECONDS, self.proof.CHILD_DRAIN_SECONDS)
        self.assertLess(self.proof.CHILD_DRAIN_SECONDS, 15)
        self.assertLess(elapsed, 15, 'the outer release runner could kill this coordinator first')
        self.assertFalse(report['passed'])
        self.assertEqual(report['cases'], 2)
        for child in report['children']:
            self.assertEqual(child['exit_code'], -signal.SIGKILL)
            self.assertTrue(child['forced_termination'])
            self.assertTrue(child['process_reaped'])
            self.assertFalse(child['cleanup_complete'])
            self.assertFalse(child['complete'])
            self.assertEqual(len(child['test_ids']), 1, 'keep the interrupted case identity')
            with self.assertRaises(ProcessLookupError):
                os.kill(child['pid'], 0)


class LandingReceiptTest(unittest.TestCase):
    """The landing gate's receipt binds exactly what it proved, and nothing else reads as proof."""

    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.candidate, self.tree = "b" * 40, "composed-tree"
        self.verdict = {"passed": True, "complete": True, "executed_checks": ["test_example", "tools/sessions_proof.py"],
                        "deferred_checks": ["tools/deploy_proof.py"], "failed_modules": [], "wedged_modules": [],
                        "qualified_test_routes": [
                            {"requested": "test_brain_browser_native", "qualified_check": "tools/sessions_proof.py"},
                            {"requested": "test_unrelated", "qualified_check": "tools/other_proof.py"}]}
        self.verdict["required_checks"] = ["test_example", "tools/sessions_proof.py", "tools/deploy_proof.py"]
        self.verdict["checks"] = [{"checks": self.verdict["executed_checks"], "exit_code": 0, "incomplete": False}]

    def record(self, **changes):
        arguments = {"candidate": self.candidate, "tree": self.tree, "base_commit": "a" * 40,
                     "verdict": self.verdict, "exit_code": 0, "python": "/usr/bin/python3", **changes}
        return record_landing_receipt(self.state, **arguments)

    def test_record_published_from_another_host_is_landing_coverage_there(self):
        # Owner ruling 2026-10-13: a commit is gated once. The landing host's
        # green record, stored on the release host, narrows its deploy gate.
        from agentos.release_checks import landing_coverage, record_landing_push, store_landing_record
        attempt = self.record()
        record = record_landing_push(self.state, candidate=self.candidate, tree=self.tree,
                                     record_id=attempt["record_id"], exit_code=0)
        other = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.assertIsNone(landing_coverage(other, candidate=self.candidate, tree=self.tree))
        stored = store_landing_record(other, record)
        self.assertEqual(stored, {"candidate": self.candidate, "record_id": attempt["record_id"], "stored": True})
        self.assertEqual(landing_coverage(other, candidate=self.candidate, tree=self.tree),
                         landing_coverage(self.state, candidate=self.candidate, tree=self.tree))
        self.assertEqual(store_landing_record(other, record)["stored"], False)
        with self.assertRaises(ValueError):
            store_landing_record(other, {**record, "result": {**record["result"], "covered_checks": []}})
        for broken in ({**record, "schema": "other"}, {**record, "record_id": "short"},
                       {**record, "binding": {**record["binding"], "head_commit": "nope"}}, "text"):
            with self.subTest(broken=str(broken)[:40]), self.assertRaises(ValueError):
                store_landing_record(other, broken)
        # A red or unpushed record stores but never reads as coverage.
        red = record_landing_push(self.state, candidate=self.candidate, tree=self.tree,
                                  record_id=self.record()["record_id"], exit_code=2)
        store_landing_record(other, red)
        self.assertIsNone(landing_coverage(other, candidate=self.candidate, tree=self.tree))

    def test_missing_contract_file_has_stable_identity_and_records_landing(self):
        from agentos.release_checks import gate_contract_identity
        root = self.state / "candidate"
        root.mkdir()
        name = "tools/removed_gate.py"
        with mock.patch("agentos.release_checks.GATE_CONTRACT_FILES", (name,)):
            absent = gate_contract_identity(root)
            (root / "tools").mkdir()
            path = root / name
            path.write_bytes(b"")
            self.assertNotEqual(gate_contract_identity(root), absent)
            path.unlink()
            self.assertEqual(gate_contract_identity(root), absent)
            receipt = self.record(contract_root=root)
            self.assertEqual(receipt["gate_contract"], absent)
            def read(argv, **kwargs):
                if argv[1] == "show":
                    raise subprocess.CalledProcessError(128, argv)
                self.assertEqual(argv, ["git", "ls-tree", "--name-only", "candidate", "--", name])
                return b""
            with mock.patch("agentos.release_checks.subprocess.check_output", side_effect=read):
                self.assertEqual(gate_contract_identity(root, commit="candidate"), absent)
            with mock.patch("agentos.release_checks.subprocess.check_output",
                            side_effect=subprocess.CalledProcessError(128, ["git"])):
                with self.assertRaises(subprocess.CalledProcessError):
                    gate_contract_identity(root, commit="invalid")

    def test_rescued_shard_keeps_passing_sibling_coverage(self):
        checks = ["test_alpha", "test_beta"]
        runner = load_runner()
        def shard(argv, **kwargs):
            Path(argv[argv.index("--verdict-path") + 1]).write_text(json.dumps({
                "passed": False, "complete": True, "failed_modules": ["test_alpha"], "wedged_modules": []}))
            return subprocess.CompletedProcess(argv, 1)
        with mock.patch.object(runner.subprocess, "run", side_effect=shard):
            rows = runner.shard_checks(checks, [])
        verdict = {"passed": True, "complete": True, "required_checks": checks, "executed_checks": checks,
            "checks": rows,
            "rerun": {"checks": [{"checks": ["test_alpha"], "exit_code": 0, "incomplete": False}]}}
        receipt = self.record(verdict=verdict)
        self.assertEqual(receipt["result"]["covered_checks"], checks)
        self.assertTrue(all(row["passed"] for row in receipt["executed_checks"]))
        record_landing_push(self.state, candidate=self.candidate, tree=self.tree,
                            record_id=receipt["record_id"], exit_code=0)
        self.assertEqual(landing_coverage(self.state, candidate=self.candidate, tree=self.tree), checks)

    def test_incomplete_shard_does_not_infer_passing_siblings(self):
        self.verdict["checks"] = [{"checks": self.verdict["executed_checks"], "runner": "tools/test_gate.py",
            "exit_code": 1, "failed_modules": ["test_example"], "incomplete": True}]
        self.verdict["rerun"] = {"checks": [{"checks": ["test_example"], "exit_code": 0}]}
        receipt = self.record()
        self.assertFalse(receipt["result"]["passed"])
        self.assertEqual(receipt["result"]["covered_checks"], [])

    def test_green_receipt_covers_executed_and_routed_checks_for_its_exact_tree(self):
        receipt = self.record()
        path = landing_receipt_path(self.state, self.candidate)
        self.assertEqual(path, self.state / "verification-evidence" / "landing" / self.candidate / "gate-receipt.json")
        self.assertEqual(json.loads(path.read_text()), receipt)
        self.assertEqual(receipt["schema"], "agentos.landing-gate-receipt.v2")
        self.assertEqual(receipt["binding"], {"head_commit": self.candidate, "tree": self.tree,
                                              "base_commit": "a" * 40, "python": "/usr/bin/python3"})
        covered = ["test_example", "tools/sessions_proof.py", "test_brain_browser_native"]
        self.assertEqual(receipt["result"]["covered_checks"], covered)
        self.assertEqual(receipt["result"]["deferred_checks"], ["tools/deploy_proof.py"])
        self.assertIsNone(landing_coverage(self.state, candidate=self.candidate, tree=self.tree))
        record_landing_push(self.state, candidate=self.candidate, tree=self.tree,
                            record_id=receipt["record_id"], exit_code=0)
        self.assertEqual(landing_coverage(self.state, candidate=self.candidate, tree=self.tree), covered)
        self.assertIsNone(landing_coverage(self.state, candidate=self.candidate, tree="other-tree"))
        self.assertIsNone(landing_coverage(self.state, candidate="c" * 40, tree=self.tree))

    def test_red_or_missing_verdict_records_no_coverage(self):
        for changes in ({"exit_code": 2}, {"verdict": {**self.verdict, "passed": False, "failed_modules": ["x"]}},
                        {"verdict": None}, {"verdict": {**self.verdict, "passed": "yes"}},
                        {"verdict": {**self.verdict, "complete": False}}):
            with self.subTest(changes=changes):
                receipt = self.record(**changes)
                self.assertFalse(receipt["result"]["passed"])
                self.assertEqual(receipt["result"]["covered_checks"], [])
                self.assertIsNone(landing_coverage(self.state, candidate=self.candidate, tree=self.tree))

    def test_tampered_or_malformed_receipt_is_never_coverage(self):
        green = self.record()
        green = record_landing_push(self.state, candidate=self.candidate, tree=self.tree,
                                   record_id=green["record_id"], exit_code=0)
        path = landing_receipt_path(self.state, self.candidate).with_name("release-record.json")
        for change in ("not json", json.dumps([]), json.dumps({**green, "schema": "other"}),
                       json.dumps({**green, "result": {**green["result"], "failed_modules": ["test_example"]}}),
                       json.dumps({**green, "result": {**green["result"], "exit_code": 1}}),
                       json.dumps({**green, "result": {**green["result"], "covered_checks": []}}),
                       json.dumps({**green, "result": {**green["result"], "covered_checks": ["a", "a"]}}),
                       json.dumps({**green, "result": {**green["result"], "covered_checks": [1]}}),
                       json.dumps({**green, "binding": "bound"})):
            path.write_text(change)
            with self.subTest(change=change[:60]):
                self.assertIsNone(landing_coverage(self.state, candidate=self.candidate, tree=self.tree))
        path.unlink()
        self.assertIsNone(landing_coverage(self.state, candidate=self.candidate, tree=self.tree))

    def test_failed_push_remains_ineligible_and_final_record_cannot_be_replaced(self):
        receipt = self.record()
        arguments = {"candidate": self.candidate, "tree": self.tree, "record_id": receipt["record_id"]}
        record = record_landing_push(self.state, **arguments, exit_code=1)
        self.assertFalse(record["eligible"])
        self.assertIsNone(landing_coverage(self.state, candidate=self.candidate, tree=self.tree))
        with self.assertRaises(FileExistsError):
            record_landing_push(self.state, **arguments, exit_code=0)
        root = landing_receipt_path(self.state, self.candidate).parent
        path = root / "records" / (receipt["record_id"] + ".json")
        self.assertEqual(json.loads(path.read_text()), record)
        self.assertEqual(path.stat().st_mode & 0o222, 0)

    def test_new_attempt_preserves_the_old_record_and_can_become_eligible(self):
        first = self.record()
        record_landing_push(self.state, candidate=self.candidate, tree=self.tree,
                            record_id=first["record_id"], exit_code=1)
        second = self.record()
        record_landing_push(self.state, candidate=self.candidate, tree=self.tree,
                            record_id=second["record_id"], exit_code=0)
        self.assertNotEqual(first["record_id"], second["record_id"])
        self.assertIsNotNone(landing_coverage(self.state, candidate=self.candidate, tree=self.tree))

    def test_unexecuted_claims_incomplete_checks_and_changed_contract_never_cover(self):
        for rows in ([], [{"checks": self.verdict["executed_checks"], "exit_code": 0, "incomplete": True}]):
            receipt = self.record(verdict={**self.verdict, "checks": rows})
            record_landing_push(self.state, candidate=self.candidate, tree=self.tree,
                                record_id=receipt["record_id"], exit_code=0)
            self.assertIsNone(landing_coverage(self.state, candidate=self.candidate, tree=self.tree))
        receipt = self.record()
        record_landing_push(self.state, candidate=self.candidate, tree=self.tree,
                            record_id=receipt["record_id"], exit_code=0)
        with mock.patch("agentos.release_checks.gate_contract_identity", return_value="changed"):
            self.assertIsNone(landing_coverage(self.state, candidate=self.candidate, tree=self.tree))

    def test_push_binding_change_is_rejected_before_record_publication(self):
        receipt = self.record()
        with self.assertRaisesRegex(ValueError, "commit and tree"):
            record_landing_push(self.state, candidate=self.candidate, tree="changed",
                                record_id=receipt["record_id"], exit_code=0)
        self.assertIsNone(landing_coverage(self.state, candidate=self.candidate, tree=self.tree))

    def test_bounded_rerun_retains_the_failed_attempt_as_evidence(self):
        failed = {"checks": ["test_example"], "exit_code": 1, "incomplete": False}
        receipt = self.record(verdict={**self.verdict, "checks": [failed],
            "rerun": {"checks": [{"checks": ["test_example"], "exit_code": 0, "incomplete": False}]}})
        self.assertEqual([row["exit_code"] for row in receipt["attempts"]], [1, 0])
        self.assertEqual(receipt["executed_checks"], [{"check": "test_example", "exit_code": 0, "passed": True}])

    def test_required_unexecuted_check_blocks_release_eligibility(self):
        receipt = self.record(verdict={**self.verdict, "required_checks": ["test_never_ran"]})
        record = record_landing_push(self.state, candidate=self.candidate, tree=self.tree,
                                    record_id=receipt["record_id"], exit_code=0)
        self.assertFalse(record["eligible"])
        self.assertIsNone(landing_coverage(self.state, candidate=self.candidate, tree=self.tree))


if __name__ == "__main__":
    unittest.main()
