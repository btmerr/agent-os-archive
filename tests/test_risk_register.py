"""Risk register and control coverage (roadmap E08)."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from agentos import risk_register, security_findings, security_triage
from agentos.release_checks import LANDING_RECEIPT_SCHEMA, landing_receipt_path

ROOT = Path(__file__).resolve().parents[1]
NOW = time.time()
SANDBOX_TEST = "tests/test_sandbox.py::SandboxExecIntegrationTest.test_write_outside_is_denied"
SANDBOX_CONTROL = "Darwin host write profile limits wrapped executor writes"


def write_receipt(state, candidate, covered, *, passed=True, recorded_at=NOW, head=None, mtime=None):
    """A landing gate receipt in the layout release_checks defines."""
    path = landing_receipt_path(state, candidate)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "schema": LANDING_RECEIPT_SCHEMA, "binding": {"head_commit": head or candidate},
        "result": {"passed": passed, "exit_code": 0 if passed else 1,
                   "covered_checks": covered, "recorded_at": recorded_at}}))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def finding(path, rule, value):
    return security_findings.normalized("secrets", rule, "critical", path, 1, value, "c" * 40)


def snapshot(directory):
    return {str(path): (path.stat().st_mtime_ns, path.stat().st_size) for path in Path(directory).rglob("*")}


def run_cli(repo, *argv):
    """The exit status, printed JSON and diagnostics of ``risk-register`` parsed by its own parser."""
    parser = argparse.ArgumentParser()
    risk_register.add_cli(parser.add_subparsers(dest="command"))
    out, err = io.StringIO(), io.StringIO()
    with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": state}), \
            contextlib.redirect_stderr(err):
        code = risk_register.cli(parser.parse_args(["risk-register", "--repo", str(repo), *argv]), out)
    return code, (json.loads(out.getvalue()) if out.getvalue() else None), err.getvalue()


def write_fixture(repo):
    """A disposable repository whose one widget control the domain owner ``security`` owns."""
    (repo / "docs").mkdir()
    (repo / "agentos").mkdir()
    (repo / "tests").mkdir()
    (repo / risk_register.DOC).write_text(
        "## Enforcement mapping\n\n| Mechanism | Class | Component | Test |\n|---|---|---|---|\n"
        "| Widget guard refuses foreign widgets | code | `agentos/widget.py` "
        "| `tests/test_widget.py::WidgetTest.test_guard` |\n")
    (repo / "agentos/architecture_modules.json").write_text(json.dumps(
        {"modules": [{"path": "agentos/widget.py", "domain_owner": "security"}]}))
    (repo / "tests/gate_manifest.json").write_text(json.dumps({"canonical_lanes": [["test_widget"]]}))


class RegisterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.state = state = Path(directory.name)
        # Evidence: the newest green receipt covering test_sandbox wins; a newer red one and a
        # receipt bound to another commit never count.
        write_receipt(state, "1" * 40, ["test_sandbox"], recorded_at=NOW - 300)
        write_receipt(state, "2" * 40, ["test_sandbox.SandboxExecIntegrationTest", "test_egress"],
                      recorded_at=NOW - 200)
        write_receipt(state, "3" * 40, ["test_sandbox"], passed=False, recorded_at=NOW - 100)
        write_receipt(state, "4" * 40, ["test_sandbox"], recorded_at=NOW - 50, head="5" * 40)
        # Exceptions: one joined to an API path, one with no triage history, one expired.
        api = finding("agentos/api_server.py", "github-token", "ghp_live")
        security_triage.record_finding(state, api, now=NOW)
        security_findings.record_exception(state, api["fingerprint"], reason="rotating this week",
                                           approver="brian", days=3, now=NOW)
        security_findings.record_exception(state, "a" * 24, reason="never triaged", approver="brian",
                                           days=3, now=NOW)
        expired = finding("agentos/api_server.py", "github-token", "ghp_old")
        security_triage.record_finding(state, expired, now=NOW)
        security_findings.record_exception(state, expired["fingerprint"], reason="lapsed", approver="brian",
                                           days=1, now=NOW - 2 * 86400)
        # Accepted risks: one live on an unmatched path, one expired.
        notes = finding("docs/notes.md", "private-key", "key")
        security_triage.record_finding(state, notes, now=NOW)
        security_triage.triage(state, notes["fingerprint"], "accepted_risk", actor="owner-a",
                               evidence="sample key, revoked", owner="security", expires=NOW + 86400, now=NOW)
        old = finding("agentos/graph.py", "private-key", "old")
        security_triage.record_finding(state, old, now=NOW - 100)
        security_triage.triage(state, old["fingerprint"], "accepted_risk", actor="owner-a",
                               evidence="lapsed", owner="security", expires=NOW - 10, now=NOW - 100)
        cls.fingerprints = {"api": api["fingerprint"], "expired": expired["fingerprint"],
                            "notes": notes["fingerprint"], "old": old["fingerprint"]}
        before = snapshot(state)
        cls.register = risk_register.register(ROOT, state_dir=state, now=NOW)
        cls.change = risk_register.change_effect(ROOT, ["agentos/runner/sandbox.py"], state, now=NOW)
        cls.unchanged = snapshot(state) == before
        cls.assets = {row["asset"]: row for row in cls.register["assets"]}

    def test_every_asset_names_brian_as_its_explicit_accountable_owner(self):
        self.assertEqual(len(risk_register.ASSETS), 8)
        self.assertEqual(set(risk_register.ACCOUNTABLE_OWNERS), set(risk_register.ASSETS))
        self.assertEqual(list(self.assets), list(risk_register.ASSETS))
        for name, asset in self.assets.items():
            with self.subTest(asset=name):
                self.assertEqual(asset["accountable_owner"], "Brian")
                self.assertEqual(risk_register.ACCOUNTABLE_OWNERS[name], "Brian")
                self.assertEqual(asset["basis"]["accountable_owner"], "observed")
                self.assertIn("ACCOUNTABLE_OWNERS in agentos/risk_register.py", asset["inputs"]["accountable_owner"])
                self.assertIsInstance(asset["owners"], list)
                self.assertEqual(asset["basis"]["owners"], "estimate")
        self.assertTrue(self.assets["repository and history"]["owners"])
        self.assertEqual(self.register["unowned_assets"], [])
        self.assertEqual(self.register["basis"]["unowned_assets"], "observed")
        self.assertEqual(risk_register.unowned_assets(), [])

    def test_every_control_has_an_existing_gated_test(self):
        controls = risk_register.controls(ROOT)
        self.assertGreater(len(controls), 10)
        self.assertEqual([c["test"] for c in controls if not (c["test_exists"] and c["in_gate"])], [])

    def test_an_asset_lists_controls_owners_risks_and_why_they_match(self):
        self.assertEqual(self.register["schema"], "agentos.risk-register.v2")
        repository = self.assets["repository and history"]
        self.assertTrue(repository["controls"])
        self.assertTrue(all(control["matched"] for control in repository["controls"]))
        self.assertTrue(repository["owners"])
        self.assertTrue(all(risk["id"].startswith("RR-") for risk in repository["residual_risks"]))

    def test_assets_list_threat_scenarios_and_trust_boundaries_with_matched_words(self):
        scenarios = risk_register.threat_scenarios(ROOT)
        self.assertEqual(len(scenarios), 7)
        self.assertTrue(all("\n" not in text and text.endswith(".") for text in scenarios))
        webhook = next(text for text in scenarios if "webhook" in text)
        grant = self.assets["merge grant and remote credentials"]
        self.assertIn({"scenario": webhook, "matched": ["remote"]},
                      [{key: row[key] for key in ("scenario", "matched")} for row in grant["threat_scenarios"]])
        labels = {row["label"]: row["class"] for row in risk_register.trust_boundaries(ROOT)}
        self.assertEqual(labels["KERNEL: write sandbox"], "kernel")
        self.assertEqual(labels["CODE: digest/base binding"], "code")
        host = self.assets["host integrity and availability"]
        self.assertIn(("KERNEL: write sandbox", ["sandbox"]),
                      [(row["label"], row["matched"]) for row in host["trust_boundaries"]])
        attached = {row["scenario"] for asset in self.assets.values() for row in asset["threat_scenarios"]}
        self.assertEqual(sorted(attached | set(self.register["unmapped_threat_scenarios"])), sorted(scenarios))
        bounded = {row["label"] for asset in self.assets.values() for row in asset["trust_boundaries"]}
        self.assertEqual(bounded | set(self.register["unmapped_trust_boundaries"]), set(labels))

    def test_a_control_reports_the_newest_green_receipt_covering_its_test(self):
        control = next(row for row in self.assets["host integrity and availability"]["controls"]
                       if row["test"] == SANDBOX_TEST)
        evidence = control["latest_evidence"]
        self.assertEqual((evidence["candidate"], evidence["recorded_at"], evidence["covered_by"]),
                         ("2" * 40, NOW - 200, "test_sandbox.SandboxExecIntegrationTest"))
        self.assertEqual(evidence["receipt"], f"verification-evidence/landing/{'2' * 40}/gate-receipt.json")
        self.assertIsNone(control["evidence_reason"])

    def test_a_red_receipt_never_counts_and_none_gives_a_reason(self):
        state = Path(tempfile.mkdtemp(dir=self.state))
        write_receipt(state, "6" * 40, ["test_sandbox"], passed=False)
        receipts, total = risk_register.landing_receipts(state)
        self.assertEqual(risk_register.latest_evidence(SANDBOX_TEST, receipts, total),
                         (None, "no green landing gate receipt among the 1 newest covers test_sandbox"))
        self.assertEqual(risk_register.latest_evidence(SANDBOX_TEST, [], 0),
                         (None, "no landing gate receipt is in the state root"))
        bare = {row["test"]: row for row in risk_register.controls(ROOT)}[SANDBOX_TEST]
        self.assertEqual((bare["latest_evidence"], bare["evidence_reason"]), (None, "no state root was read"))
        uncovered = next(row for row in self.assets["provider credentials and host secrets"]["controls"] if "test_sandbox" not in row["test"]
                         and "test_egress" not in row["test"])
        self.assertIsNone(uncovered["latest_evidence"])
        self.assertIn("no green landing gate receipt among the 4 newest covers", uncovered["evidence_reason"])

    def test_a_receipt_naming_checks_with_the_tests_prefix_is_evidence(self):
        state = Path(tempfile.mkdtemp(dir=self.state))
        write_receipt(state, "9" * 40, ["tests.test_sandbox"], recorded_at=NOW - 30)
        receipts, total = risk_register.landing_receipts(state)
        evidence, reason = risk_register.latest_evidence(SANDBOX_TEST, receipts, total)
        self.assertEqual((evidence["candidate"], evidence["recorded_at"], evidence["covered_by"], reason),
                         ("9" * 40, NOW - 30, "tests.test_sandbox", None))
        self.assertEqual(set(evidence["basis"].values()), {"observed"})
        sandbox = {row["test"]: row for row in risk_register.controls(ROOT, state_dir=state)}[SANDBOX_TEST]
        self.assertEqual((sandbox["latest_evidence"]["candidate"], sandbox["latest_evidence"]["recorded_at"]),
                         ("9" * 40, NOW - 30))

        def covering(check):
            return [(name, {**receipt, "result": {**receipt["result"], "covered_checks": [check]}})
                    for name, receipt in receipts]
        level = "tests.test_sandbox.SandboxExecIntegrationTest"
        for check in (level, level + ".test_write_outside_is_denied",
                      "test_sandbox.SandboxExecIntegrationTest.test_write_outside_is_denied"):
            self.assertEqual(risk_register.latest_evidence(SANDBOX_TEST, covering(check), total)[0]["covered_by"],
                             check)
        for check in ("tests.test_sandboxy", "test_sandboxy", "tests.test_sandbox.Other", "tests.tests.test_sandbox"):
            self.assertIsNone(risk_register.latest_evidence(SANDBOX_TEST, covering(check), total)[0], check)

    def test_at_most_the_newest_receipts_are_read(self):
        state = Path(tempfile.mkdtemp(dir=self.state))
        write_receipt(state, "7" * 40, ["test_sandbox"], recorded_at=NOW, mtime=NOW - 1000)
        write_receipt(state, "8" * 40, ["test_alpha"], mtime=NOW - 10)
        with mock.patch.object(risk_register, "MAX_RECEIPTS", 1):
            receipts, total = risk_register.landing_receipts(state)
        self.assertEqual(([name for name, _ in receipts], total),
                         ([f"verification-evidence/landing/{'8' * 40}/gate-receipt.json"], 2))
        self.assertEqual(risk_register.latest_evidence(SANDBOX_TEST, receipts, total)[1],
                         "no green landing gate receipt among the 1 newest covers test_sandbox; 1 older were not read")

    def test_open_exceptions_are_listed_individually_on_their_assets(self):
        api = self.assets["Agent API bearer token"]["open_exceptions"]
        self.assertEqual([(row["kind"], row["fingerprint"], row["matched"]) for row in api],
                         [("security_exception", self.fingerprints["api"], ["api"])])
        row = api[0]
        self.assertEqual((row["reason"], row["approver"], row["path"], row["rule"], row["history"]),
                         ("rotating this week", "brian", "agentos/api_server.py", "github-token", 1))
        self.assertAlmostEqual(row["expires_at"], NOW + 3 * 86400)
        secrets = self.assets["provider credentials and host secrets"]["open_exceptions"]
        self.assertEqual([(item["fingerprint"], item["matched"]) for item in secrets],
                         [(self.fingerprints["api"], ["token"])])

    def test_unmatched_exceptions_are_unassigned_and_expired_ones_are_absent(self):
        unassigned = {row["fingerprint"]: row for row in self.register["unassigned_exceptions"]}
        self.assertEqual(set(unassigned), {"a" * 24, self.fingerprints["notes"]})
        self.assertEqual((unassigned["a" * 24]["kind"], unassigned["a" * 24]["path"],
                          unassigned["a" * 24]["history"]), ("security_exception", None, 0))
        accepted = unassigned[self.fingerprints["notes"]]
        self.assertEqual((accepted["kind"], accepted["reason"], accepted["approver"], accepted["owner"],
                          accepted["expires_at"], accepted["path"], accepted["rule"]),
                         ("accepted_risk", "sample key, revoked", "owner-a", "security", NOW + 86400,
                          "docs/notes.md", "private-key"))
        listed = {row["fingerprint"] for asset in self.assets.values() for row in asset["open_exceptions"]}
        self.assertNotIn(self.fingerprints["expired"], listed | set(unassigned))
        self.assertNotIn(self.fingerprints["old"], listed | set(unassigned))

    def test_an_asset_no_control_names_is_missing_coverage(self):
        rows = [row for row in self.register["assets"] if not row["controls"]]
        for row in rows:
            self.assertEqual([gap["gaps"] for gap in row["missing_coverage"]],
                             [["no enforcement-mapping control names this asset"]])

    def test_a_control_without_green_evidence_is_missing_coverage(self):
        host = self.assets["host integrity and availability"]
        gaps = {gap["control"]: gap["gaps"] for gap in host["missing_coverage"]}
        self.assertNotIn(SANDBOX_CONTROL, gaps)
        self.assertTrue(gaps)
        self.assertTrue(all(reasons[-1].startswith("no green landing gate receipt") for reasons in gaps.values()))

    def test_a_control_whose_test_is_gone_is_missing_coverage(self):
        self.assertFalse(risk_register._test_exists(ROOT, "tests/test_sandbox.py::NoSuchTest.test_nothing"))
        self.assertTrue(risk_register._test_exists(
            ROOT, "tests/test_approval_binding.py::MissionLaunchTest.test_expired_answer_is_refused"))

    def test_the_register_writes_nothing(self):
        self.assertTrue(self.unchanged)

    def test_every_field_is_marked_estimate_or_observed_with_its_inputs(self):
        def walk(value):
            if isinstance(value, list):
                for item in value:
                    walk(item)
            elif isinstance(value, dict):
                fields = set(value) - {"schema", "basis", "inputs"}
                self.assertEqual(set(value["basis"]), fields)
                self.assertTrue(set(value["basis"].values()) <= {"estimate", "observed"})
                self.assertEqual(set(value["inputs"]), fields)
                self.assertTrue(all(isinstance(text, str) and text for text in value["inputs"].values()))
                for key in fields:
                    walk(value[key])
        walk(self.register)
        walk(self.change)
        host = self.assets["host integrity and availability"]
        self.assertEqual(host["basis"]["controls"], "estimate")
        self.assertEqual(host["controls"][0]["basis"]["matched"], "estimate")
        self.assertEqual(host["controls"][0]["basis"]["latest_evidence"], "observed")


class ChangeEffectTest(unittest.TestCase):
    def test_a_changed_component_reports_controls_assets_risks_and_required_proof(self):
        change = risk_register.change_effect(ROOT, ["agentos/runner/sandbox.py"])
        self.assertEqual(change["schema"], "agentos.risk-register-change.v1")
        touched = {row["mechanism"]: row for row in change["touched_controls"]}
        self.assertEqual(touched[SANDBOX_CONTROL]["touched_by"], ["agentos/runner/sandbox.py"])
        assets = {row["asset"]: row for row in change["affected_assets"]}
        self.assertIn(SANDBOX_CONTROL, [row["mechanism"] for row in
                                        assets["host integrity and availability"]["touched_controls"]])
        self.assertIn("RR-001", [risk["id"] for asset in assets.values() for risk in asset["residual_risks"]])
        proof = {row["test"]: row for row in change["required_proof"]}
        self.assertEqual(proof[SANDBOX_TEST]["basis"]["test"], "observed")
        self.assertIn(SANDBOX_CONTROL, proof[SANDBOX_TEST]["reason"])
        self.assertEqual(proof["test_sandbox"]["reason"], "focused test module of agentos/runner/sandbox.py")
        self.assertEqual(proof["test_sandbox"]["basis"]["test"], "estimate")

    def test_a_changed_test_file_touches_its_controls_and_an_unrelated_path_touches_none(self):
        change = risk_register.change_effect(ROOT, ["tests/test_egress.py"])
        self.assertTrue(change["touched_controls"])
        self.assertTrue(all(row["test"].startswith("tests/test_egress.py::") for row in change["touched_controls"]))
        quiet = risk_register.change_effect(ROOT, ["docs/no-such-file.md"])
        self.assertEqual((quiet["touched_controls"], quiet["affected_assets"], quiet["unmapped_paths"]),
                         ([], [], ["docs/no-such-file.md"]))

    def cli(self, *argv):
        return run_cli(ROOT, *argv)[:2]

    def test_cli_changed_is_repeatable_and_base_head_reads_the_diff(self):
        code, result = self.cli("--changed", "agentos/runner/sandbox.py", "--changed", "tests/test_egress.py")
        self.assertEqual((code, result["changed"]), (0, ["agentos/runner/sandbox.py", "tests/test_egress.py"]))
        self.assertIn("required_proof", result)
        with mock.patch("agentos.impact_map.changed_paths", return_value=["agentos/runner/sandbox.py"]) as diff:
            code, result = self.cli("--base", "B", "--head", "H", "--asset", "availability")
        diff.assert_called_once_with(ROOT, "B", "H")
        self.assertEqual([row["asset"] for row in result["affected_assets"]], ["host integrity and availability"])
        self.assertEqual(self.cli("--base", "B"), (2, None))

    def test_cli_without_a_change_prints_the_register(self):
        code, result = self.cli("--asset", "graph")
        self.assertEqual((code, result["schema"]), (0, "agentos.risk-register.v2"))
        self.assertEqual([row["asset"] for row in result["assets"]], ["graph database and hash chain"])


class AccountableOwnerCheckTest(unittest.TestCase):
    """The CLI on disposable repositories whose assets are patched in, owned and ownerless."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name)
        write_fixture(self.repo)

    def check(self, owners, *argv):
        assets = {name: ("widget",) for name in ("owned widget", "absent widget", "empty widget", "blank widget")}
        with mock.patch.object(risk_register, "ASSETS", assets), \
                mock.patch.object(risk_register, "ACCOUNTABLE_OWNERS", owners):
            return run_cli(self.repo, *argv)

    def test_owned_assets_pass_with_their_owner_and_control_owners(self):
        owners = dict.fromkeys(["owned widget", "absent widget", "empty widget", "blank widget"], "Brian")
        code, result, err = self.check(owners)
        self.assertEqual((code, err, result["unowned_assets"]), (0, "", []))
        for asset in result["assets"]:
            self.assertEqual((asset["accountable_owner"], asset["owners"]), ("Brian", ["security"]))

    def test_each_ownerless_asset_fails_by_name_without_inferring_a_control_owner(self):
        code, result, err = self.check({"owned widget": "Brian", "empty widget": "", "blank widget": " \t "})
        self.assertEqual(code, 1)
        unowned = ["absent widget", "empty widget", "blank widget"]
        self.assertEqual(result["unowned_assets"], unowned)
        self.assertEqual(err.splitlines(), [f"risk-register: asset {name!r} has no accountable owner"
                                            for name in unowned])
        self.assertNotIn("'owned widget'", err)
        assets = {row["asset"]: row for row in result["assets"]}
        self.assertEqual(assets["owned widget"]["accountable_owner"], "Brian")
        for name in unowned:
            self.assertEqual((assets[name]["accountable_owner"], assets[name]["owners"]), (None, ["security"]))

    def test_an_asset_filter_or_change_effect_still_fails_on_ownerless_assets(self):
        for argv in (("--asset", "owned"), ("--changed", "docs/no-such-file.md")):
            with self.subTest(argv=argv):
                code, _, err = self.check({"owned widget": "Brian"}, *argv)
                self.assertEqual(code, 1)
                self.assertIn("'absent widget' has no accountable owner", err)


if __name__ == "__main__":
    unittest.main()
