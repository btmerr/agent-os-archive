"""Every gate component fails closed when it is missing, crashes, or answers
nothing: the action it gates stays blocked with a named reason (P0-3,
2026-10-12). One test per inventory row in
`agentos/invariants.py:GATE_FAIL_CLOSED_INVENTORY`, each with fakes, plus a
structural check that every row's references resolve.
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

from agentos import invariants
from agentos import test_impact

ROOT = Path(__file__).resolve().parents[1]


class InventoryReferencesTest(unittest.TestCase):
    def test_every_row_names_resolvable_components_and_a_verdict(self):
        for row in invariants.GATE_FAIL_CLOSED_INVENTORY:
            self.assertIn(row.verdict, {"fail-closed", "advisory"}, row.component)
            self.assertTrue(row.codes, row.component)
            for reference in row.components:
                path, symbol = reference.split(":", 1)
                node = invariants._resolve_symbol(ROOT / path, symbol)
                self.assertIsNotNone(node, f"{row.component}: {reference} does not resolve")

    def test_doc_renders_the_inventory(self):
        [dependency] = test_impact.generated_document_dependencies(["agentos/invariants.py"])
        self.assertEqual(dependency.document_path, "docs/INVARIANTS.md")
        text = (ROOT / dependency.document_path).read_text(encoding="utf-8")
        self.assertIn("## Gate components fail closed", text)
        for row in invariants.GATE_FAIL_CLOSED_INVENTORY:
            self.assertIn(f"| {row.component} |", text)
        self.assertIn(invariants.render_gate_inventory(), text, dependency.regeneration_instruction)


class ReviewScorerTest(unittest.TestCase):
    def setUp(self):
        from tests.test_overseer import _real_diff_repo
        from agentos.manifest import generate_manifest
        self._tmp, self.repo, self.base, self.head = _real_diff_repo()
        self.addCleanup(self._tmp.cleanup)
        self.manifest = generate_manifest(self.repo, self.base, self.head)

    def _gate(self, **overrides):
        # The overseer suite already owns the minimal gate call; reuse it.
        from tests.test_overseer import GateSiteMappingTests
        return GateSiteMappingTests._gate(self, **overrides)

    def test_absent_scorer_blocks_by_name(self):
        from agentos.oracle.transport import ScorerUnavailable
        from agentos.overseer import GateOutcome
        from tests.test_overseer import _StubTransport
        verdict = self._gate(review_scorer=ScorerUnavailable(), review_transports=[
            _StubTransport("reviewer", {"approve": True, "blockers": [], "notes": "ok",
                                        "reviewed_criteria": []})])
        self.assertFalse(verdict.approve)
        self.assertEqual(verdict.outcome, GateOutcome.TRANSPORT_UNAVAILABLE)
        self.assertEqual(verdict.blockers, ["overseer.review_scorer_unavailable"])

    def test_scorer_call_failure_blocks_by_name(self):
        from agentos.overseer import GateOutcome
        from tests.test_overseer import _StubTransport

        class BrokenScorer:
            model = "fake"
            request_profile = "fake"

            def configuration(self):
                return {"model": "fake"}

            def score(self, prompt):
                raise TimeoutError("scorer endpoint timed out")

        verdict = self._gate(review_scorer=BrokenScorer(), review_transports=[
            _StubTransport("reviewer", {"criterion_analysis": "looks fine",
                                        "findings": [], "notes": "ok"})])
        self.assertFalse(verdict.approve)
        self.assertEqual(verdict.outcome, GateOutcome.TRANSPORT_UNAVAILABLE)
        self.assertTrue(verdict.blockers and verdict.blockers[0].startswith("scorer."), verdict.blockers)

    def test_no_reviewer_or_every_reviewer_failing_blocks_by_name(self):
        from agentos.overseer import GateOutcome
        from tests.test_overseer import _FailingTransport
        verdict = self._gate(review_transports=[])
        self.assertEqual(verdict.blockers, ["overseer.review_transport_unavailable"])
        verdict = self._gate(review_transports=[_FailingTransport("a"), _FailingTransport("b")])
        self.assertFalse(verdict.approve)
        self.assertEqual(verdict.outcome, GateOutcome.TRANSPORT_UNAVAILABLE)
        self.assertEqual(verdict.blockers, ["overseer.review_failed:all_reviewers_failed"])


class ClassifierAndDriftTest(unittest.TestCase):
    def test_unclassifiable_failure_stays_failed(self):
        from agentos.failure_cause import classify_verification_failure
        self.assertEqual(classify_verification_failure(None), "command_failed")
        self.assertEqual(classify_verification_failure([{"exit_code": 1, "stderr_tail": "?"}]),
                         "command_failed")
        mixed = [{"exit_code": 1, "containment": {"available": False}},
                 {"exit_code": 1, "stderr_tail": "No space left on device"}]
        self.assertEqual(classify_verification_failure(mixed), "command_failed")

    def test_hard_drift_is_a_mechanical_block(self):
        from agentos.overseer import check_live
        live = check_live(mission={"writable_paths": ["only"], "limits": {
            "max_files": 1, "max_diff_lines": 1}},
            stats={"files": ["a", "b", "c"], "lines_added": 50, "lines_removed": 0})
        self.assertTrue(live.hard_violation)
        self.assertTrue(live.reasons)


class SpecGateTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="gate-fail-closed-")
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.root], check=False))

    def _write(self, relative, text):
        path = Path(self.root) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_unreadable_fact_file_is_unobservable_and_absent_is_not_applicable(self):
        from agentos import spec_gate
        payload = {"writable_paths": ["agentos/service.py", "tests/test_new_lane.py"]}
        for check, relative in ((spec_gate._baseline_toll, spec_gate.SLOPCHECK_BASELINES),
                                (spec_gate._ios_pins, spec_gate.PROOF_MANIFEST),
                                (spec_gate._test_lanes, spec_gate.GATE_MANIFEST)):
            absent = check(payload, self.root)
            self.assertEqual(absent["status"], "not_applicable", relative)
            self.assertEqual(absent["severity"], "none", relative)
            self.assertIn("not applicable:", json.dumps(absent["evidence"]), relative)
            self._write(relative, "{not json")
            broken = check(payload, self.root)
            self.assertEqual(broken["status"], "unobservable", relative)
            self.assertEqual(broken["severity"], "blocking", relative)
            self.assertIn(relative, broken["remedy"])


class VerificationPreflightTest(unittest.TestCase):
    def test_unavailable_base_check_blocks(self):
        from agentos.verification_preflight import preflight_verification
        findings = preflight_verification([], payload={
            "planning_verification_dry_run": {"reason": "containment_unavailable"}})
        codes = {f["code"]: f["severity"] for f in findings}
        self.assertEqual(codes.get("verification.runtime_unavailable"), "blocking")

    def test_unreadable_candidate_blocks_doc_claims(self):
        from agentos.verification_preflight import check_candidate_doc_claims
        with tempfile.TemporaryDirectory() as not_a_repo:
            findings = check_candidate_doc_claims(not_a_repo, "a" * 40, "b" * 40)
        self.assertEqual([f["code"] for f in findings], ["doc_claim_inspection_failed"])
        self.assertEqual(findings[0]["severity"], "blocking")


class CheckCellTest(unittest.TestCase):
    def test_check_cell_failure_routes_to_recovery_with_a_named_reason(self):
        from agentos import candidate_pipeline as cp
        from agentos.runner.fly_verify import CheckCellError
        events = []
        pipeline = object.__new__(cp.CandidatePipeline)
        pipeline._event = lambda run_id, kind, payload: events.append((run_id, kind, payload))
        pipeline._run = types.SimpleNamespace(id="run-1")
        pipeline._head = "h" * 40
        pipeline._stats = {"files": []}
        pipeline._changed_manifest = None
        pipeline._manifest_payload = {}
        pipeline._observations = []
        outcome = pipeline._verification_unavailable_outcome(
            CheckCellError("check_cell.create_failed"))
        self.assertEqual(outcome.kind, cp.VERIFICATION_FAILED)
        self.assertEqual(outcome.disposition.target_state, "RECOVERY_REQUIRED")
        self.assertEqual(outcome.disposition.trigger, "inspection_failed")
        self.assertEqual(outcome.disposition.blocked,
                         "verification.check_cell_unavailable: check_cell.create_failed")
        self.assertEqual(events[0][1], "verification.infrastructure_unavailable")
        self.assertEqual(events[0][2]["reason"], cp.VERIFICATION_UNAVAILABLE)

    def test_verify_catches_a_cell_that_cannot_be_reached(self):
        from agentos import candidate_pipeline as cp
        from agentos.runner.fly_verify import CheckCellError
        source = (ROOT / "agentos/candidate_pipeline.py").read_text(encoding="utf-8")
        self.assertIn("except (CheckCellError, RemoteError) as exc:", source)
        self.assertIn("return self._verification_unavailable_outcome(exc)", source)
        self.assertTrue(issubclass(CheckCellError, Exception))
        self.assertEqual(cp.VERIFICATION_UNAVAILABLE, "verification.check_cell_unavailable")


class FlyAndMacGateTest(unittest.TestCase):
    def test_lost_fly_shard_is_a_named_blocker_and_red(self):
        from agentos.runner.fly_gate import run_fly_gate
        from tests.test_fly_gate_unit import FakeTransport, config

        def never_local(request):
            raise AssertionError("no local rerun without explicit fallback")

        result = run_fly_gate(config(), [["test_linux"]],
                              transport=FakeTransport(fail_stage="boot"), local_execute=never_local)
        self.assertFalse(result.passed)
        self.assertEqual([b["reason"] for b in result.infrastructure_blockers][:1],
                         ["fly_shard_unavailable"])

    def _offloaded(self, *, mac_config, system):
        """The fail-closed path with macOS results blocking (switch off)."""
        from tools import test_gate, mac_gate
        from agentos.runner import fly_gate
        from tests.test_fly_gate_unit import config
        self.enterContext(mock.patch.object(fly_gate, "MACOS_RESULTS_ADVISORY", False))
        verdict_path = Path(tempfile.mkdtemp(prefix="mac-gate-")) / "verdict.json"
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(verdict_path.parent)], check=False))
        remote = mock.Mock()
        remote.prepared.side_effect = mac_gate.MacGateError("ssh: connect to host mac port 22: timed out")
        with mock.patch.object(mac_gate, "RemoteMac", return_value=remote), \
                mock.patch.object(fly_gate, "FlyCliTransport"), \
                mock.patch.object(fly_gate, "run_fly_gate") as run_gate, \
                mock.patch.object(test_gate.platform, "system", return_value=system), \
                mock.patch.object(test_gate, "_execute_module_group") as execute, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = test_gate._run_offloaded_gate(
                config=config(), token="fixture",
                shards=[["test_verification_policy_bridge"], ["test_service_loop_macos"]],
                python="/python", verdict_path=verdict_path, mac_config=mac_config)
        run_gate.assert_not_called()
        execute.assert_not_called()
        return code, json.loads(verdict_path.read_text())

    def test_unreachable_mac_blocks_parity_modules_by_name(self):
        code, verdict = self._offloaded(mac_config={"host": "mac"}, system="Darwin")
        self.assertEqual(code, 75)
        self.assertFalse(verdict["passed"])
        # On a Mac only the alternate parity groups go remote; the one that
        # was assigned to the unreachable Mac is wedged by name.
        self.assertEqual(verdict["wedged_modules"], ["test_service_loop_macos"])
        self.assertEqual(verdict["failed_modules"], [])
        blockers = verdict["infrastructure_blockers"]
        self.assertEqual({b["reason"] for b in blockers}, {"mac_gate_unavailable"})
        self.assertTrue(all(b["retryable"] is True for b in blockers))
        self.assertIn("timed out", blockers[0]["detail"])

    def test_linux_host_without_a_mac_blocks_instead_of_measuring_skips(self):
        code, verdict = self._offloaded(mac_config=None, system="Linux")
        self.assertEqual(code, 75)
        self.assertFalse(verdict["passed"])
        self.assertEqual(verdict["wedged_modules"],
                         ["test_service_loop_macos", "test_verification_policy_bridge"])
        self.assertTrue(all(b["retryable"] is False for b in verdict["infrastructure_blockers"]))


    def _advisory(self, *, mac_config, system, linux_passed=True, **options):
        """Owner ruling 2026-11-16: an unreachable Mac is advisory."""
        from tools import test_gate, mac_gate
        from agentos.runner import fly_gate
        from tests.test_fly_gate_unit import config
        verdict_path = Path(tempfile.mkdtemp(prefix="mac-gate-")) / "verdict.json"
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(verdict_path.parent)], check=False))
        remote = mock.Mock()
        remote.prepared.side_effect = mac_gate.MacGateError("ssh: connect to host mac port 22: timed out")
        linux = fly_gate.ShardVerdict(1, ("test_linux_only",), linux_passed, "fly",
                                      evidence=() if linux_passed else ("test_x (tests.test_linux_only.T.test_x)",))
        stdout = io.StringIO()
        with mock.patch.object(mac_gate, "RemoteMac", return_value=remote), \
                mock.patch.object(fly_gate, "FlyCliTransport"), \
                mock.patch.object(fly_gate, "run_fly_gate", return_value=fly_gate.FlyGateResult(
                    passed=linux_passed, verdicts=[linux])) as run_gate, \
                mock.patch.object(test_gate.platform, "system", return_value=system), \
                mock.patch.object(test_gate, "_execute_module_group") as execute, \
                redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            code = test_gate._run_offloaded_gate(
                config=config(), token="fixture",
                shards=[["test_linux_only", "test_verification_policy_bridge"],
                        ["test_service_loop_macos"]],
                python="/python", verdict_path=verdict_path, mac_config=mac_config, **options)
        execute.assert_not_called()
        self.mac_remote = remote
        return code, json.loads(verdict_path.read_text()), run_gate, stdout.getvalue()

    @mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', False)  # Mac results block
    def test_a_merge_gate_for_a_non_apple_change_skips_the_mac_without_blocking(self):
        code, verdict, run_gate, output = self._advisory(mac_config={"host": "mac"}, system="Linux",
                                                         skip_macos=True)
        self.assertEqual(code, 0)
        self.assertTrue(verdict["passed"])
        self.mac_remote.prepared.assert_not_called()
        self.assertEqual(run_gate.call_args.args[1], [["test_linux_only"], []])
        self.assertEqual({row["reason"] for row in verdict["macos_advisory"]},
                         {"macos_skipped_not_apple_native"})
        self.assertEqual({name for row in verdict["macos_advisory"] for name in row["modules"]},
                         {"test_service_loop_macos", "test_verification_policy_bridge"})
        self.assertIn("macos_skipped_not_apple_native", output)

    @mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', False)
    def test_skipping_the_mac_never_hides_a_linux_red(self):
        code, verdict, _, _ = self._advisory(mac_config=None, system="Linux", linux_passed=False,
                                             skip_macos=True)
        self.assertEqual(code, 1)
        self.assertEqual(verdict["failed_modules"], ["test_linux_only"])

    @mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', True)  # advisory mode
    def test_linux_host_without_a_mac_is_advisory_and_linux_shards_decide(self):
        code, verdict, run_gate, output = self._advisory(mac_config=None, system="Linux")
        self.assertEqual(code, 0)
        self.assertTrue(verdict["passed"])
        self.assertEqual(verdict["wedged_modules"], [])
        self.assertEqual(verdict["infrastructure_blockers"], [])
        # The Linux module still runs; the macOS-parity modules do not.
        self.assertEqual(run_gate.call_args.args[1], [["test_linux_only"], []])
        advisory = {name for row in verdict["macos_advisory"] for name in row["modules"]}
        self.assertEqual(advisory, {"test_service_loop_macos", "test_verification_policy_bridge"})
        self.assertEqual({row["reason"] for row in verdict["macos_advisory"]}, {"mac_gate_unavailable"})
        self.assertIn("macOS advisory (does not block)", output)

    @mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', True)  # advisory mode
    def test_unreachable_mac_is_advisory_and_recorded(self):
        code, verdict, run_gate, _ = self._advisory(mac_config={"host": "mac"}, system="Darwin")
        self.assertEqual(code, 0)
        self.assertTrue(verdict["passed"])
        self.assertEqual(verdict["macos_advisory"][0]["modules"], ["test_service_loop_macos"])
        self.assertIn("timed out", verdict["macos_advisory"][0]["detail"])
        self.assertEqual(run_gate.call_args.args[1],
                         [["test_linux_only", "test_verification_policy_bridge"], []])

    @mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', True)  # advisory mode
    def test_linux_shard_red_stays_red_when_the_mac_is_unavailable(self):
        code, verdict, _, _ = self._advisory(mac_config=None, system="Linux", linux_passed=False)
        self.assertEqual(code, 1)
        self.assertFalse(verdict["passed"])
        self.assertEqual(verdict["failed_modules"], ["test_linux_only"])
        self.assertTrue(verdict["macos_advisory"])

    @mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', True)  # advisory mode
    def test_only_macos_modules_and_no_mac_is_green_with_advisory(self):
        from tools import test_gate
        from agentos.runner import fly_gate
        from tests.test_fly_gate_unit import config
        verdict_path = Path(tempfile.mkdtemp(prefix="mac-gate-")) / "verdict.json"
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(verdict_path.parent)], check=False))
        with mock.patch.object(fly_gate, "FlyCliTransport"), \
                mock.patch.object(fly_gate, "run_fly_gate") as run_gate, \
                mock.patch.object(test_gate.platform, "system", return_value="Linux"), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = test_gate._run_offloaded_gate(
                config=config(), token="fixture", shards=[["test_service_loop_macos"]],
                python="/python", verdict_path=verdict_path, mac_config=None)
        run_gate.assert_not_called()
        verdict = json.loads(verdict_path.read_text())
        self.assertEqual(code, 0)
        self.assertTrue(verdict["passed"])
        self.assertEqual(verdict["macos_advisory"][0]["modules"], ["test_service_loop_macos"])


class RatchetAndCensusTest(unittest.TestCase):
    def test_malformed_ledger_and_missing_baseline_raise(self):
        from tools import slopcheck
        from tests import test_structure_ratchet
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.json"
            ledger.write_text("{not json")
            with self.assertRaises(ValueError):
                slopcheck.load_debt_ledger(ledger)
            with self.assertRaises((ValueError, OSError)):
                slopcheck.load_debt_ledger(Path(tmp) / "absent.json")
        messages = test_structure_ratchet.check_baselines(
            {"ceilings": {}, "hotspots": {}}, {"agentos/x.py": {"loc": 1}}, 0)
        self.assertTrue(any("missing from baselines" in m for m in messages), messages)

    def test_missing_census_baseline_raises(self):
        from agentos.limit_inventory import lower_mission_ceiling
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "tests").mkdir()
            (Path(tmp) / "tests/test_mission_contract.py").write_text("# no ceiling\n")
            with self.assertRaisesRegex(ValueError, "limits.mission_census_baseline_missing"):
                lower_mission_ceiling(tmp)


class BrowserProofTest(unittest.TestCase):
    MISSION = {"success_criteria": ["Button updates the result"], "criterion_obligations": [
        {"criterion": "Button updates the result", "required_proof_type": "browser"}]}

    def test_required_browser_proof_that_never_ran_blocks(self):
        from agentos.criterion_browser import blocking_findings
        for observed in (None, {"status": "unavailable", "reason": "browser.containment_unavailable",
                                "detail": "", "checks": []}):
            findings = blocking_findings(self.MISSION, observed)
            self.assertEqual(len(findings), 1, observed)
            self.assertTrue(findings[0].startswith("criterion.browser_unavailable: "), findings)

    def test_release_browser_proof_unavailable_is_exit_75_not_a_pass(self):
        from tools import release_gate, release_browser_proof
        with mock.patch.object(release_browser_proof, "prepare",
                               side_effect=release_browser_proof.BrowserProofUnavailable("no chromium")):
            row = release_gate.isolated_check(["test_browser_sessions_native"], 5)
        self.assertEqual(row["exit_code"], 75)
        self.assertEqual(row["classification"], "infrastructure")
        self.assertEqual(row["infrastructure_blockers"][0]["reason"], "no chromium")


class DeployGateTest(unittest.TestCase):
    def test_unreadable_verdict_is_no_verdict(self):
        from agentos.deploy import Deployer
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verdict.json"
            self.assertIsNone(Deployer._gate_verdict(path))
            path.write_text("{not json")
            self.assertIsNone(Deployer._gate_verdict(path))
            path.write_text(json.dumps({"schema": "agentos.gate-verdict.v1", "passed": "yes",
                                        "failed_modules": [], "wedged_modules": [], "shard_status": []}))
            self.assertIsNone(Deployer._gate_verdict(path))

    def test_fly_unavailable_raises_without_explicit_fallback(self):
        from agentos import deploy
        deployer = object.__new__(deploy.Deployer)
        deployer._deployment_timing = None
        with mock.patch.dict(os.environ, {deploy.FLY_GATE_FALLBACK_VAR: ""}):
            with self.assertRaisesRegex(deploy.FlyGateUnavailable, "fly_gate_unavailable: token_unreadable"):
                deployer._fly_gate_fallback("token_unreadable")

    def test_skipped_or_empty_required_check_is_red(self):
        from tools import release_gate

        class AllSkipped(unittest.TestCase):
            def test_it(self):
                self.skipTest("runtime missing")

        module = types.ModuleType("tests.test_gate_fail_closed_fixture_skipped")
        module.AllSkipped = AllSkipped
        with mock.patch.dict(sys.modules, {module.__name__: module}), \
                redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(release_gate.run_checks(["test_gate_fail_closed_fixture_skipped"]), 1)
            self.assertEqual(release_gate.run_checks([]), 2)


class GrantAndHookTest(unittest.TestCase):
    def test_unreadable_or_legacy_grant_withholds_auto_merge(self):
        from agentos.merge_grant import MergeGrantAuthority
        with tempfile.TemporaryDirectory() as tmp:
            authority = MergeGrantAuthority(Path(tmp), graph=None)
            self.assertIsNone(authority.current())
            (Path(tmp) / "merge_delegation.json").write_text("{not json")
            self.assertIsNone(authority.current())
        self.assertFalse(MergeGrantAuthority.covers({"active": True}, "btmerr/agent-os-v1"))

    def test_hook_with_unreadable_payload_blocks_by_name(self):
        hook = ROOT / "tools/hooks/session_guard.py"
        result = subprocess.run([sys.executable, str(hook)], input="{{ not json",
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertIn("session_guard.payload_unreadable", result.stderr)
        skipped = subprocess.run([sys.executable, str(hook)], input=json.dumps({"tool_name": "Read"}),
                                 capture_output=True, text=True, timeout=10)
        self.assertEqual(skipped.returncode, 0)


if __name__ == "__main__":
    unittest.main()
