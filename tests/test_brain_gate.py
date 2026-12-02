"""Hermetic proofs for the pure gate-red diagnosis engine."""

from __future__ import annotations

import ast
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agentos import brain_gate
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

ROOT = Path(__file__).resolve().parents[1]


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


SHA = "a" * 40

GREEN_LOG = """\
gate: 10 shards, no wall-clock deadline (load average 1.00)
shard 1/10 PASS tests=4 modules=1 test_time=0.10s
shard 2/10 PASS tests=7 modules=2 test_time=0.20s
gate: PASS tests=11 modules=3 shards=10 elapsed=0.30s
"""

RED_LOG = """\
gate: 10 shards, no wall-clock deadline (load average 1.00)
gate shard status: 1:exit=1[test_panel_parity,test_alpha] 2:exit=1[test_beta] 3:exit=0[test_gamma]

=== shard 1/10 full output ===
FAIL: test_panel_count (tests.test_panel_parity.PanelParityTest.test_panel_count)
Ran 2 tests in 0.01s
FAILED (failures=1)

=== shard 2/10 full output ===
ERROR: test_store (tests.test_beta.StorageTest.test_store)
Ran 1 test in 0.01s
FAILED (errors=1)
test gate failed: one or more shards failed
"""

WEDGED_LOG = """\
gate: 10 shards, no wall-clock deadline (load average 1.00)
gate shard status: 1:exit=1[test_beta] 2:exit=-9(cause=wedged_shard)[test_slow] 3:STOPPED_AFTER_FAILURE[test_gamma]
=== shard 1/10 full output ===
FAIL: test_store (tests.test_beta.StorageTest.test_store)
test gate failed: cause=wedged_shard shard 2 modules=[test_slow]
"""


def red(module: str = "test_beta", evidence: str = "assertion mismatch") -> dict:
    return {
        "module": module,
        "test": f"test_case (tests.{module}.Case.test_case)",
        "evidence": evidence,
    }


class VerdictDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.use_state_root(Path(temporary.name).resolve())

    def use_state_root(self, state_root):
        self.state_root = state_root
        self.root = self.state_root / "verification-evidence"
        self.path = self.root / "deploy" / "diagnostics.json"
        self.path.parent.mkdir(parents=True)
        self.rows = [red("test_beta"), red("test_alpha"), red("test_beta", "more evidence")]
        self.verdict = {
            "schema": "agentos.gate-verdict.v1", "passed": False,
            "complete": False, "failed_modules": ["test_beta"],
            "failing_tests": [self.rows[0]["test"]], "failures": [self.rows[0]],
            "wedged_modules": [], "diagnostics_artifact": str(self.path),
        }
        self.write_diagnostics({
            "schema": "agentos.gate-diagnostics.v1", "failures": self.rows,
            # Reconstruct identities from the rows, not these summaries.
            "failing_tests": ["stale summary"], "failed_modules": [],
        })

    def write_diagnostics(self, payload):
        data = json.dumps(payload).encode()
        self.path.write_bytes(data)
        self.verdict["diagnostics_sha256"] = hashlib.sha256(data).hexdigest()

    def assert_unresolved(self, *, evidence_root=True):
        baseline = brain_gate.project_verdict(self.verdict)
        projected = brain_gate.project_verdict(
            self.verdict, evidence_root=self.root if evidence_root else None)
        self.assertFalse(projected["complete"])
        self.assertEqual(projected["failures"], [])
        self.assertFalse(projected["diagnostics_resolved"])
        self.assertTrue(projected["diagnostics_error"])
        self.assertLessEqual(len(projected["diagnostics_error"]), 80)
        for key in ("digest", "failed_modules", "failing_tests", "wedged_modules",
                    "diagnostics_artifact", "diagnostics_sha256"):
            self.assertEqual(projected.get(key), baseline.get(key))
        diagnosis = brain_gate.diagnose_gate({
            "status": "failed", "commit": SHA, "verdict": projected})
        self.assertEqual(diagnosis["disposition"], "reobserve_complete_gate")

    def test_resolves_full_rows_and_preserves_verdict_identity(self):
        original = json.loads(json.dumps(self.verdict))
        for artifact in (str(self.path), str(self.path.relative_to(self.root))):
            with self.subTest(artifact=artifact):
                verdict = {**self.verdict, "diagnostics_artifact": artifact}
                projected = brain_gate.project_verdict(verdict, evidence_root=self.root)
                self.assertTrue(projected["complete"])
                self.assertTrue(projected["diagnostics_resolved"])
                self.assertNotIn("diagnostics_error", projected)
                self.assertEqual(projected["failures"], self.rows)
                self.assertEqual(projected["failed_modules"], ["test_alpha", "test_beta"])
                self.assertEqual(projected["failing_tests"],
                                 [self.rows[0]["test"], self.rows[1]["test"]])
                self.assertEqual(projected["digest"], brain_gate.content_digest(verdict))
                diagnosis = brain_gate.diagnose_gate({
                    "status": "failed", "commit": SHA, "verdict": projected})
                self.assertEqual(diagnosis["disposition"], "queue_repair_work")
                self.assertEqual(len(diagnosis["diagnoses"]), len(self.rows))
        self.assertEqual(self.verdict, original)

    def test_requires_evidence_root(self):
        self.assert_unresolved(evidence_root=False)

    def test_refuses_missing_files_directories_and_path_escapes(self):
        outside = self.state_root / "verification-evidence-other"
        outside.mkdir()
        (outside / "diagnostics.json").write_bytes(self.path.read_bytes())
        paths = (self.path.parent / "missing.json", self.path.parent, self.root,
                 outside / "diagnostics.json", "../verification-evidence-other/diagnostics.json",
                 "deploy/../deploy/diagnostics.json")
        for path in paths:
            with self.subTest(path=path):
                self.verdict["diagnostics_artifact"] = str(path)
                self.assert_unresolved()

    def test_refuses_file_and_directory_symlinks_even_inside_root(self):
        file_link = self.root / "linked.json"
        file_link.symlink_to(self.path)
        directory_link = self.root / "linked-directory"
        directory_link.symlink_to(self.path.parent, target_is_directory=True)
        for path in (file_link, directory_link / self.path.name):
            with self.subTest(path=path):
                self.verdict["diagnostics_artifact"] = str(path)
                self.assert_unresolved()

    def test_refuses_digest_mismatch_and_missing_digest(self):
        for digest in (None, "0" * 64):
            with self.subTest(digest=digest):
                self.verdict["diagnostics_sha256"] = digest
                self.assert_unresolved()

    def test_refuses_wrong_schema_invalid_json_and_malformed_rows(self):
        payloads = [[], {"schema": "wrong", "failures": self.rows}]
        for rows in (None, [], {}, [None], ["bad"], [{}],
                     [{**red(), "module": 1}], [{**red(), "test": ""}],
                     [{**red(), "evidence": None}], [{**red(), "extra": "bad"}],
                     [red(), {"module": "test_alpha"}]):
            payloads.append({"schema": "agentos.gate-diagnostics.v1", "failures": rows})
        for payload in payloads:
            with self.subTest(payload=payload):
                self.write_diagnostics(payload)
                self.assert_unresolved()
        for data in (b"not json", b"\xff", b"[" * 2000):
            with self.subTest(data=data[:10]):
                self.path.write_bytes(data)
                self.verdict["diagnostics_sha256"] = hashlib.sha256(data).hexdigest()
                self.assert_unresolved()

    def test_sidecar_cannot_override_invalid_or_wedged_verdict(self):
        for changes in ({"schema": "wrong"}, {"passed": True},
                        {"wedged_modules": ["test_slow"]}):
            with self.subTest(changes=changes):
                original = self.verdict
                self.verdict = {**original, **changes}
                self.assert_unresolved()
                self.verdict = original

    def test_complete_inline_verdict_does_not_read_sidecar(self):
        self.verdict["complete"] = True
        with mock.patch.object(Path, "open", side_effect=AssertionError("unexpected read")):
            projected = brain_gate.project_verdict(self.verdict, evidence_root=self.root)
        self.assertTrue(projected["complete"])
        self.assertEqual(projected["failures"], self.verdict["failures"])
        self.assertNotIn("diagnostics_resolved", projected)

    def test_exact_limit_resolves_and_oversize_is_refused_without_reading(self):
        limit = 8 * 1024 * 1024
        data = self.path.read_bytes().ljust(limit, b" ")
        self.path.write_bytes(data)
        self.verdict["diagnostics_sha256"] = hashlib.sha256(data).hexdigest()
        self.assertTrue(brain_gate.project_verdict(
            self.verdict, evidence_root=self.root)["diagnostics_resolved"])
        self.path.write_bytes(data + b" ")
        self.verdict["diagnostics_sha256"] = hashlib.sha256(data + b" ").hexdigest()
        with mock.patch.object(Path, "open", side_effect=AssertionError("oversize read")):
            self.assert_unresolved()

    def test_read_stays_bounded_if_file_grows_after_stat(self):
        limit = 8 * 1024 * 1024
        stream = mock.MagicMock(wraps=io.BytesIO(b" " * (limit + 1)))
        stream.__enter__.return_value = stream
        with mock.patch.object(Path, "open", return_value=stream):
            self.assert_unresolved()
        stream.read.assert_called_once_with(limit)


class SharedGateDiagnosticsTest(NativeGraphCase):
    """The board and the Brain read one gate verdict through a real service."""

    write_diagnostics = VerdictDiagnosticsTest.write_diagnostics

    def setUp(self):
        super().setUp()
        # The verdict names resolved paths; a macOS temp dir sits behind /var.
        self.root = self.root.resolve()
        self.service = self.make_service(oracle_transports={"claude": mock.Mock()})
        # The evidence fixture reuses self.root for the evidence directory.
        VerdictDiagnosticsTest.use_state_root(self, self.service.state_root)

    def test_real_board_and_brain_share_resolved_gate_diagnostics(self):
        from agentos.brain import OperatorBrain

        service = self.service
        (self.state_root / "continuous-deploy.json").write_text(json.dumps({
            "deployed_commit": "b" * 40, "failed_candidate": {"commit": SHA},
        }))
        (self.path.parent / f"{SHA}.verdict.json").write_text(json.dumps(self.verdict))
        brain = OperatorBrain(service, self.state_root)
        for resolved in (True, False):
            with self.subTest(resolved=resolved):
                if not resolved:
                    self.path.unlink()
                board = service.operator_board(repo_root=str(self.state_root))
                projected = board["canonical_gate"]["verdict"]
                self.assertEqual(projected["diagnostics_resolved"], resolved)
                self.assertEqual(projected["failures"], self.rows if resolved else [])
                diagnosis = brain._current_gate_diagnosis()
                self.assertEqual(diagnosis, brain_gate.diagnose_gate(board["canonical_gate"]))
                self.assertEqual(diagnosis["disposition"],
                                 "queue_repair_work" if resolved else "reobserve_complete_gate")


class CandidateDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.state = Path(fixture.name).resolve()
        self.repo = self.state / "repo"
        self.repo.mkdir()
        self.directory = self.state / "verification-evidence/deploy"
        self.directory.mkdir(parents=True)
        self.rows = [red(evidence="ValueError: exact failing child traceback")]
        self.verdict = {"schema": "agentos.gate-verdict.v1", "passed": False,
                        "complete": True, "failed_modules": ["test_beta"],
                        "wedged_modules": [], "failing_tests": [self.rows[0]["test"]],
                        "failures": self.rows}
        self.receipt = {"schema": "agentos.deploy-gate-receipt.v1",
                        "binding": {"head_commit": SHA},
                        "result": {"passed": False, "exit_code": 2,
                                   "failed_modules": ["test_beta"],
                                   "failing_tests": self.verdict["failing_tests"]}}
        self.publish()

    def publish(self, *, bind=True):
        if bind:
            self.receipt["diagnostics_binding"] = brain_gate.receipt_diagnostics_binding(
                str(self.repo), SHA, self.verdict)
        for suffix, value in ((".json", self.receipt), (".verdict.json", self.verdict)):
            (self.directory / (SHA + suffix)).write_text(json.dumps(value))

    def read(self, **kwargs):
        return brain_gate.candidate_diagnostics(self.state, SHA,
            repository_identity=kwargs.get("repository_identity", str(self.repo)))

    def assert_unavailable(self, observed):
        self.assertFalse(observed["complete"])
        self.assertEqual(observed["failures"], [])
        self.assertIn("unavailable_reason", observed)

    def test_complete_evidence_is_bound_to_actual_receipt_and_verdict(self):
        observed = self.read()
        self.assertTrue(observed["complete"])
        self.assertEqual(observed["failures"], self.rows)
        self.assertEqual(observed["sources"]["verdict_digest"], brain_gate.content_digest(self.verdict))
        self.assertEqual(observed["sources"]["receipt_digest"], brain_gate.content_digest(self.receipt))

    def test_passing_browser_artifacts_and_product_findings_remain_visible(self):
        artifacts = {'check': 'tools/postgres_pipeline_recovery_browser_proof.py', 'complete': True,
                     'candidate': SHA, 'report': 'retained/report.json',
                     'product_findings': [{'code': 'response_error_screen_reader_only', 'followup': 'C02'}]}
        self.verdict.update(passed=True, failures=[], failing_tests=[], failed_modules=[],
                            checks=[{'exit_code': 0, 'proof_artifacts': artifacts}])
        self.receipt['result'].update(passed=True, exit_code=0, failed_modules=[], failing_tests=[])
        self.publish()
        observed = self.read()
        self.assertTrue(observed['complete'])
        self.assertEqual(observed['attempts'][0]['proof_artifacts'], artifacts)
        artifacts['report'] = 'changed-after-binding.json'
        self.publish(bind=False)
        self.assertNotIn('attempts', self.read())
        self.receipt['binding']['head_commit'] = 'b' * 40
        self.publish()
        self.assertNotIn('attempts', self.read())

    def test_foreign_repository_and_stale_verdict_cannot_leak_evidence(self):
        observed = self.read(repository_identity="foreign/repository")
        self.assert_unavailable(observed)
        self.assertNotIn("gate_result", observed)
        self.verdict["failures"][0]["evidence"] = "unexpected replacement"
        self.publish(bind=False)
        self.assert_unavailable(self.read())

    def test_earlier_traceback_remains_available_without_completing_missing_rerun(self):
        first = {"checks": ["test_beta"], "exit_code": 1,
                 "failing_tests": self.verdict["failing_tests"],
                 "failure_evidence_complete": True,
                 "failures": [red(evidence="Earlier ValueError: OPENAI_API_KEY=owner-secret-value")]}
        last = {**first, "failures": [], "failure_evidence_complete": False}
        self.verdict.update(failures=[], failure_evidence_complete=False,
                            checks=[first], rerun={"checks": [last], "first_attempt": first})
        for include_checks in (True, False):
            with self.subTest(include_checks=include_checks):
                if not include_checks:
                    self.verdict.pop("checks")
                self.publish()
                observed = self.read()
                self.assert_unavailable(observed)
                earlier, final = observed["attempts"]
                self.assertEqual((earlier["attempt"], final["attempt"]), ("initial", "rerun"))
                self.assertEqual(earlier["source"], "checks[0]" if include_checks else "rerun.first_attempt")
                self.assertIn("Earlier ValueError", earlier["failures"][0]["evidence"])
                self.assertNotIn("owner-secret-value", json.dumps(observed))
                self.assertEqual(final["failures"], [])
                self.assertFalse(final["recorded_failure_evidence_complete"])
                self.assertEqual(final["failing_tests"], first["failing_tests"])
                self.assertFalse(observed["gate_result"]["passed"])
                self.assertEqual(observed["gate_result"]["exit_code"], 2)
        self.verdict["rerun"]["first_attempt"]["failures"][0]["evidence"] = "changed retained attempt"
        self.publish(bind=False)
        self.assertNotIn("attempts", self.read())

    def test_wrong_receipt_and_binding_candidate_are_refused(self):
        for section, key in (("binding", "head_commit"), ("diagnostics_binding", "candidate")):
            with self.subTest(section=section):
                original = self.receipt[section][key]
                self.receipt[section][key] = "b" * 40
                self.publish(bind=False)
                self.assert_unavailable(self.read())
                self.receipt[section][key] = original

    def test_legacy_880_shape_reports_only_available_bound_summary(self):
        self.receipt.pop("diagnostics_binding")
        self.verdict["failures"] = [{"test": "test_beta", "detail":
            "sharded gate failure; see shard_status", "classification": "unknown"}]
        self.publish(bind=False)
        (self.state / "continuous-deploy.json").write_text(json.dumps({
            "source_repository": str(self.repo), "remote": {"url": ""}}))
        observed = self.read()
        self.assert_unavailable(observed)
        self.assertEqual(observed["unavailable_reason"], "legacy_receipt_has_no_verdict_binding")
        self.assertEqual(observed["gate_result"]["failed_modules"], ["test_beta"])
        self.assertNotIn("gate_result", self.read(repository_identity="foreign"))

    def test_incomplete_or_placeholder_evidence_is_never_complete(self):
        for changes in ({"failure_evidence_complete": False}, {"complete": False},
                        {"failures": [red(evidence="Fly/local aggregate failure")]}):
            with self.subTest(changes=changes):
                original = self.verdict
                self.verdict = {**original, **changes}
                self.publish()
                self.assert_unavailable(self.read())
                self.verdict = original

    def test_fixed_paths_refuse_escape_symlink_malformed_and_oversize(self):
        with self.assertRaisesRegex(ValueError, "candidate_sha_required"):
            brain_gate.candidate_diagnostics(self.state, "../../credentials",
                repository_identity=str(self.repo))
        path = self.directory / (SHA + ".verdict.json")
        data = path.read_bytes()
        outside = self.state / "outside.json"
        outside.write_bytes(data)
        path.unlink()
        path.symlink_to(outside)
        self.assert_unavailable(self.read())
        path.unlink()
        for body in (b"not JSON", b"x" * (8 * 1024 * 1024 + 1)):
            path.write_bytes(body)
            self.assert_unavailable(self.read())
        path.write_bytes(data)
        moved = self.state / "moved"
        self.directory.rename(moved)
        self.directory.symlink_to(moved, target_is_directory=True)
        self.assert_unavailable(self.read())

    def test_model_observation_is_paged_and_redacted_before_recording(self):
        from agentos.brain_senses import BrainSenses, SenseError
        secrets = ["ghp_" + "a" * 32, "bearer-owner-secret-abcdef", "owner-api-secret-123"]
        self.verdict["failures"][0]["evidence"] = (
            secrets[0] + " Authorization: Bearer " + secrets[1]
            + " OPENAI_API_KEY=" + secrets[2] + "\n" + "detail " * 6000 + "END OF TRACE")
        self.publish()
        senses = BrainSenses(repo_root=self.repo, graph=object(), state_root=self.state)
        self.assertIn("gate_diagnostics", {row["sense"] for row in senses.describe()})
        pieces, offset = [], 0
        while True:
            observation = senses.observe("gate_diagnostics", {"commit": SHA, "offset": offset})
            record = observation.as_record()
            self.assertEqual(record["trust"], "untrusted_observation")
            for secret in secrets:
                self.assertNotIn(secret, json.dumps(record))
            header, body = observation.output.split("\n", 1)
            pieces.append(body)
            next_page = header.split("next_offset=")[1].split(";")[0]
            if next_page == "None":
                break
            offset = int(next_page)
        full = json.loads("".join(pieces))
        self.assertTrue(full["complete"])
        self.assertIn("END OF TRACE", full["failures"][0]["evidence"])
        self.assertGreater(len(pieces), 1)
        for arguments in ({"commit": "../secret"}, {"commit": SHA, "path": "../secret"}):
            with self.assertRaises(SenseError):
                senses.observe("gate_diagnostics", arguments)


class GateLogParsingTest(unittest.TestCase):
    def test_green_enumerates_no_reds(self):
        result = brain_gate.parse_gate_log(GREEN_LOG)
        self.assertEqual(result["verdict"], "green")
        self.assertEqual(result["red_lanes"], [])
        self.assertEqual(result["red_modules"], [])
        self.assertTrue(result["red_list_complete"])
        self.assertFalse(result["truncated"])

    def test_full_red_enumerates_every_evidenced_lane_and_module(self):
        result = brain_gate.parse_gate_log(RED_LOG)
        self.assertEqual(result["verdict"], "red")
        self.assertEqual(result["red_lanes"], [1, 2])
        self.assertEqual(
            result["red_modules"], ["test_beta", "test_panel_parity"])
        self.assertEqual(
            [lane["verdict"] for lane in result["lanes"]],
            ["red", "red", "green"],
        )
        self.assertFalse(result["red_list_is_floor"])

    def test_wedged_and_mid_run_logs_mark_reds_as_a_floor(self):
        wedged = brain_gate.parse_gate_log(WEDGED_LOG)
        mid_run = brain_gate.parse_gate_log(
            "gate: 10 shards, no wall-clock deadline\n"
            "=== shard 4/10 full output ===\n"
            "ERROR: test_x (tests.test_alpha.Case.test_x)\n")
        for result in (wedged, mid_run):
            with self.subTest(reasons=result["truncation_reasons"]):
                self.assertTrue(result["truncated"])
                self.assertTrue(result["censored"])
                self.assertTrue(result["red_list_is_floor"])
                self.assertFalse(result["red_list_complete"])
        self.assertEqual(wedged["red_modules"], ["test_beta"])
        self.assertIn("log_ended_mid_run", mid_run["truncation_reasons"])


class ReproductionPlanTest(unittest.TestCase):
    def plan(self, parsed: dict) -> dict:
        return brain_gate.reproduction_plan(
            SHA, parsed,
            scratch_clone="/scratch/gate-red-a",
            live_deploy_checkout="/srv/agentos-live",
            canonical_checkout="/managed/agent-os-v1",
            clone_source="https://example.invalid/agent-os-v1.git",
        )

    def test_exact_sha_fresh_isolated_clone_and_conditional_discover(self):
        complete = self.plan(brain_gate.parse_gate_log(RED_LOG))
        censored = self.plan(brain_gate.parse_gate_log(WEDGED_LOG))
        self.assertEqual(complete["candidate_sha"], SHA)
        self.assertTrue(complete["fresh_scratch_clone"])
        self.assertNotIn(complete["scratch_clone"], complete["excluded_checkouts"])
        self.assertEqual(complete["preparation"][1]["argv"][-1], SHA)
        discover = ["python3", "-m", "unittest", "discover"]
        self.assertNotIn(discover, complete["verification_commands"])
        self.assertEqual(censored["verification_commands"].count(discover), 1)
        self.assertFalse(censored["executes"])

    def test_clone_location_must_be_distinct_from_both_checkouts(self):
        with self.assertRaises(ValueError):
            brain_gate.reproduction_plan(
                SHA, {}, scratch_clone="/same",
                live_deploy_checkout="/same", canonical_checkout="/other")


class ClassificationTest(unittest.TestCase):
    def test_all_four_branches_and_conservative_ambiguity(self):
        toll_evidence = (
            "structure ratchet: agentos/service.py loc grew by 1 "
            "(live 2 > baseline 1)")
        cases = (
            (red("test_panel_parity"), {}, "stale_pin", "test_panel_parity"),
            (red(evidence=toll_evidence), {}, "unpaid_toll", "structure ratchet"),
            (red(), {"candidate_sha": SHA, "green_reobservation": {
                "candidate_sha": SHA, "module": "test_beta",
                "test": "test_case (tests.test_beta.Case.test_case)",
                "verdict": "green",
            }}, "flake", "same_test_same_sha_green_reobservation"),
            (red(), {}, "real_defect", "conservative_default"),
        )
        for failure, facts, expected, marker in cases:
            with self.subTest(expected=expected):
                result = brain_gate.classify_red(failure, facts)
                self.assertEqual(result["classification"], expected)
                self.assertIn(marker, result["matched_marker"])
                self.assertEqual(result["suite"], failure["module"])
                self.assertEqual(result["gate_evidence"], failure["evidence"])

    def test_native_proof_is_stale_pin_and_flake_requires_same_test_and_sha(self):
        native = brain_gate.classify_red(red(
            "test_ios_theme",
            "FAIL: test_current (tests.test_ios_theme.NativeProofFreshnessTest.test_current)"))
        self.assertEqual(native["classification"], "stale_pin")
        self.assertEqual(native["pinning_file"], brain_gate.PROOF_MANIFEST)

        failure = red()
        for changed in ("candidate_sha", "test", "module"):
            observation = {
                "candidate_sha": SHA, "module": "test_beta",
                "test": failure["test"], "passed": True,
            }
            observation[changed] = "different"
            with self.subTest(changed=changed):
                result = brain_gate.classify_red(
                    failure, {"candidate_sha": SHA,
                              "green_reobservation": observation})
                self.assertEqual(result["classification"], "real_defect")


class ProposalTest(unittest.TestCase):
    def test_toll_names_every_measure_tree_rule_and_ask_first(self):
        rule = json.loads((ROOT / brain_gate.SLOPCHECK_BASELINES).read_text())["update_rule"]
        measures = [
            {"subject": "agentos/service.py", "measure": "loc", "from": 1, "to": 2},
            {"subject": "repo", "measure": "near_clone_lines", "from": 3, "to": 4},
        ]
        proposal = brain_gate.toll_rerecord_proposal(
            measures, SHA, update_rule=rule)
        self.assertEqual(proposal["moved_measures"], measures)
        self.assertEqual(proposal["measure_tree"], SHA)
        self.assertEqual(proposal["update_rule"], rule)
        self.assertEqual(proposal["writable_paths"], ["tools/slopcheck_baselines.json"])
        self.assert_ask_first(proposal)

    def test_stale_pin_fix_forward_is_complete_one_file_spec(self):
        evidence = "FAIL: expected literal 'old' but composed tree contains 'new'"
        diagnosis = brain_gate.classify_red(red("test_panel_parity", evidence), {
            "candidate_sha": SHA,
        })
        spec = brain_gate.fix_forward_spec(diagnosis)
        required = {
            "goal", "outcome", "why", "included_scope", "excluded_scope",
            "success_criteria", "writable_paths", "verification_commands",
        }
        self.assertTrue(required.issubset(spec))
        self.assertEqual(spec["writable_paths"], ["tests/test_panel_parity.py"])
        self.assertEqual(spec["gate_evidence"], evidence)
        self.assertIn(evidence, "\n".join(spec["included_scope"]))
        self.assertTrue(all(
            isinstance(command, list) and all(isinstance(arg, str) for arg in command)
            for command in spec["verification_commands"]))
        self.assert_ask_first(spec)

    def test_complete_verdict_becomes_one_candidate_bound_repair_work_item(self):
        gate = {
            "status": "failed", "commit": SHA,
            "verdict": {
                "digest": "sha256:" + "b" * 64,
                "complete": True,
                "failures": [red("test_ios_theme", (
                    "FAIL: test_current "
                    "(tests.test_ios_theme.NativeProofFreshnessTest.test_current)"))],
            },
        }

        diagnosis = brain_gate.diagnose_gate(gate)
        text = brain_gate.repair_idea_text(diagnosis)

        self.assertEqual(diagnosis["disposition"], "queue_repair_work")
        self.assertEqual(diagnosis["proposed_action"]["target"], {
            "candidate_sha": SHA,
            "verdict_digest": "sha256:" + "b" * 64,
        })
        self.assertIn("NativeProofFreshnessTest.test_current", text)
        self.assertIn("There is no file-count, diff-line, token", text)
        self.assertNotIn("max_diff_lines", text)

    def test_incomplete_verdict_never_proposes_repair_work(self):
        diagnosis = brain_gate.diagnose_gate({
            "status": "failed", "commit": SHA,
            "verdict": {
                "digest": "sha256:" + "c" * 64,
                "complete": False, "failures": [],
            },
        })

        self.assertEqual(diagnosis["disposition"], "reobserve_complete_gate")
        self.assertIsNone(diagnosis["proposed_action"])
        with self.assertRaises(ValueError):
            brain_gate.repair_idea_text(diagnosis)

    def assert_ask_first(self, proposal: dict) -> None:
        self.assertTrue(proposal["ask_first"])
        self.assertEqual(proposal["authorization"], {
            "mode": "ask_first", "required": True,
        })
        self.assertFalse(proposal["autonomous"])
        self.assertFalse(proposal["executes"])


class PureDataContractTest(unittest.TestCase):
    def test_module_has_no_execution_or_write_primitive(self):
        tree = ast.parse((ROOT / "agentos/brain_gate.py").read_text())
        imported = {
            alias.name.split(".")[0]
            for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        calls = {
            node.func.id for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        self.assertTrue(imported.isdisjoint({"os", "socket", "subprocess", "pathlib"}))
        self.assertTrue(calls.isdisjoint({"open", "exec", "eval", "compile"}))

    def test_lane_registered_exactly_once(self):
        manifest = json.loads(
            (ROOT / "tests" / "gate_manifest.json").read_text(encoding="utf-8"))
        registered = [
            name for lane in manifest["canonical_lanes"] for name in lane]
        self.assertEqual(registered.count("test_brain_gate"), 1)


if __name__ == "__main__":
    unittest.main()
