"""Disposable native graph, gate files and Git history for the read-only check ledger."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from agentos.brain_gate import receipt_diagnostics_binding
from agentos.release_checks import SUPPORT_CHECKS
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tools import check_ledger as ledger

END = datetime(2026, 11, 15, tzinfo=timezone.utc).timestamp()
START = END - 30 * 86400
AT = END - 5 * 86400
TREE = "c" * 40
REPOSITORY = "github.com/example/check-ledger"


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}).stdout.strip()


def commit(root, files, message):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)
    return git(root, "rev-parse", "HEAD")


def write_gate(root, candidate, *, at, failed=(), rerun_passed=(), executed=(), infrastructure=(), release=True):
    """A deploy receipt, verdict and (optionally) release record dated by recorded_at."""
    directory = root / "verification-evidence/deploy"
    directory.mkdir(parents=True, exist_ok=True)
    verdict = {"schema": "agentos.gate-verdict.v1", "executed_checks": sorted(executed),
               "checks": [{"checks": sorted(executed), "failed_modules": sorted(failed), "wedged_modules": []}],
               "failed_modules": sorted(set(failed) - set(rerun_passed)), "wedged_modules": [],
               "infrastructure_blockers": [{"reason": reason, "modules": []} for reason in infrastructure]}
    if rerun_passed:
        verdict["rerun"] = {"checks": [{"checks": sorted(rerun_passed), "failed_modules": []}]}
    receipt = {"schema": "agentos.deploy-gate-receipt.v1",
               "binding": {"head_commit": candidate, "tree": TREE, "environment": "e" * 64},
               "result": {"passed": not failed, "duration_seconds": 600},
               "diagnostics_binding": receipt_diagnostics_binding(REPOSITORY, candidate, verdict)}
    (directory / (candidate + ".json")).write_text(json.dumps(receipt))
    (directory / (candidate + ".verdict.json")).write_text(json.dumps(verdict))
    os.utime(directory / (candidate + ".json"), (at, at))
    if release:
        (directory / (candidate + ".release.json")).write_text(json.dumps(
            {"schema": "agentos.core-release.v1", "commit": candidate, "recorded_at": at}))


def digest_files(root):
    return {str(path.relative_to(root)): (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
            for path in root.rglob("*") if path.is_file() and ".git" not in path.parts}


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class GraphFixture:
    """Real native graph nodes and edges written at chosen times."""

    def __init__(self, graph):
        self.graph = graph

    def put(self, kind, payload, at):
        with patch("agentos.storage.graph.utc_now", return_value=ledger.iso(at)):
            return self.graph.put_node(kind, payload, {"creator": "check-ledger-fixture"}).id

    def link(self, src, dst, kind, at=AT):
        with patch("agentos.storage.graph.utc_now", return_value=ledger.iso(at)):
            self.graph.put_edge(src, dst, kind)

    def mission(self, at=AT - 3600):
        mission = self.put("Mission", {"goal": "fixture"}, at)
        run = self.put("Run", {"status": "running"}, at)
        self.link(mission, run, "executed_as", at)
        return mission, run

    def review(self, run, at, *, approve, content, head):
        review = self.put("Review", {"approve": approve, "outcome": "approved" if approve else "reviewer_blocked",
            "head_commit": head, "manifest": {"entries": [
                {"new_path": path, "after": {"content_sha256": digest}} for path, digest in content.items()]}}, at)
        self.link(run, review, "reviewed_by", at)

    def event(self, run, payload, at):
        event = self.put("Event", payload, at)
        self.link(run, event, "produced", at)


class CheckLedgerTests(NativeGraphCase):
    def setUp(self):
        super().setUp()
        base = self.root
        self.root = base / "state"
        self.repo = base / "repo"
        self.root.mkdir()
        self.repo.mkdir()
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
        git(self.repo, "init", "-q")
        self.base = commit(self.repo, {
            "agentos/__init__.py": "", "agentos/example.py": "VALUE = 1\n", "agentos/user.py": "from . import example\n",
            "agentos/architecture_modules.json": json.dumps({"modules": [
                {"path": "agentos/user.py", "focused_test_modules": ["test_other"]}]}),
            "tests/__init__.py": "", "tests/fixture.json": "{}\n", "docs/notes.md": "notes\n",
            "tests/test_example.py": "from agentos import example\nDATA = 'tests/fixture.json'\n",
            "tests/test_other.py": "import json\n"}, "base")

    def native_graph(self):
        """Point the state root at this test's native project; the ledger then reads PostgreSQL."""
        self.configure_native_state(self.root)
        return GraphFixture(self.graph)

    def report(self, **options):
        return ledger.report(self.root, as_of=END, repository=self.repo, **options)

    def events(self, report):
        return {(group["check"], event["ref"]): (event["attribution"], event["rule"])
                for group in report["checks"] for event in group["events"]}

    def test_covered_code_change_is_a_catch_and_data_file_counts_as_covered(self):
        fixed = commit(self.repo, {"agentos/example.py": "VALUE = 2\n"}, "fix")
        data = commit(self.repo, {"tests/fixture.json": "{\"a\": 1}\n"}, "data")
        write_gate(self.root, self.base, at=AT, failed={"test_example"}, executed={"test_example"})
        write_gate(self.root, fixed, at=AT + 600, failed={"test_example"}, executed={"test_example"})
        write_gate(self.root, data, at=AT + 1200, executed={"test_example"})
        report = self.report()
        groups = {g["check"]: g for g in report["checks"]}
        self.assertEqual((groups["test_example"]["catches"], groups["test_example"]["stalls"]), (2, 0))
        self.assertEqual(groups["test_example"]["rules"], {"changed_covered_paths": 2})
        self.assertEqual(report["sources"]["deploy_gate"]["date_sources"], {"release_record.recorded_at": 3})
        self.assertEqual(report["sources"]["coverage"]["commit"], data)

    def test_pure_retry_and_uncovered_change_are_stalls(self):
        later = commit(self.repo, {"docs/notes.md": "changed\n", "tests/test_other.py": "X = 1\n"}, "docs")
        write_gate(self.root, self.base, at=AT, failed={"test_example", "test_other"},
                   rerun_passed={"test_other"}, executed={"test_example", "test_other"},
                   infrastructure={"fly_shard_unavailable"})
        write_gate(self.root, later, at=AT + 600, executed={"test_example"}, release=False)
        report = self.report()
        self.assertEqual(self.events(report), {
            ("test_other", f"verification-evidence/deploy/{self.base}.verdict.json"):
                ("stall", "rerun_same_candidate_passed"),
            ("test_example", f"verification-evidence/deploy/{self.base}.verdict.json"):
                ("stall", "changed_outside_coverage"),
            ("gate_infrastructure:fly_shard_unavailable", f"verification-evidence/deploy/{self.base}.verdict.json"):
                ("stall", "no_code_verdict")})
        self.assertEqual(report["sources"]["deploy_gate"]["date_sources"],
                         {"release_record.recorded_at": 1, "receipt_mtime": 1})
        example = next(g for g in report["checks"] if g["check"] == "test_example")
        self.assertEqual(example["stall_blocked_hours"], round(600 / 3600, 2))
        self.assertEqual(example["gate_hours"], round(600 / 3600, 2))
        # A registry declaration on a direct importer of the changed module also covers.
        repository = ledger.Repository(self.repo)
        self.assertTrue(repository.covers("test_other", ["agentos/example.py"]))
        self.assertTrue(repository.covers("test_other.OtherTest.test_one", ["agentos/example.py"]))
        self.assertFalse(repository.covers("test_other", ["docs/notes.md", "agentos/user.pyc"]))

    def test_missing_data_is_unknown(self):
        later = commit(self.repo, {"agentos/example.py": "VALUE = 3\n"}, "fix")
        write_gate(self.root, self.base, at=AT, failed={"test_example", "test_unmapped"},
                   executed={"test_example", "test_unmapped"})
        write_gate(self.root, later, at=AT + 600, executed={"test_example", "test_unmapped"})
        rules = {check: rule for (check, _), (_, rule) in self.events(self.report()).items()}
        self.assertEqual(rules, {"test_example": "changed_covered_paths", "test_unmapped": "coverage_unavailable"})
        without = ledger.report(self.root, as_of=END)
        self.assertEqual(without["totals"], {"refusals": 2, "catches": 0, "stalls": 0, "unknown": 2})
        self.assertEqual({g["check"]: g["rules"] for g in without["checks"]},
                         {"test_example": {"change_unavailable": 1}, "test_unmapped": {"change_unavailable": 1}})
        write_gate(self.root, later, at=AT + 600, failed={"test_example"}, executed={"test_example"})
        self.assertIn("not_cleared_in_window", ledger.report(self.root, as_of=END)["rules"])

    def test_window_bounds_hold_for_refusals_clearing_and_graph_reads(self):
        later = commit(self.repo, {"agentos/example.py": "VALUE = 4\n"}, "fix")
        write_gate(self.root, self.base, at=START - 1, failed={"test_example"}, executed={"test_example"})
        write_gate(self.root, later, at=END + 1, executed={"test_example"})
        self.assertEqual(self.report()["totals"]["refusals"], 0)
        write_gate(self.root, self.base, at=END, failed={"test_example"}, executed={"test_example"})
        report = self.report()
        self.assertEqual(report["checks"][0]["rules"], {"not_cleared_in_window": 1})
        fixture = self.native_graph()
        for at in (START - ledger.LOOKBACK_SECONDS - 1, START + 1, END + 1):
            fixture.put("Event", {"kind": "oracle.readiness_correction", "planning_job_id": str(at),
                "accepted": False, "blocking": [{"id": "spec_lint", "severity": "blocking"}]}, at)
        fixture.put("Event", {"kind": "engine.canary"}, START + 2)
        report = self.report()
        self.assertEqual(report["sources"]["graph"]["records_read"], 1)
        self.assertEqual(report["categories"]["readiness_rule"]["refusals"], 1)
        with patch.object(ledger, "MAX_RECORDS", 0):
            self.assertFalse(self.report()["sources"]["graph"]["complete"])

    def test_graph_readiness_review_and_merge_gate_rules(self):
        fixture = self.native_graph()
        fixture.put("Event", {"kind": "oracle.readiness_correction", "planning_job_id": "job-1",
            "accepted": False, "blocking": [{"id": "spec_lint", "severity": "blocking"},
                                           {"id": "canonical_preflight", "severity": "blocking"}]}, AT)
        fixture.put("Event", {"kind": "oracle.readiness_correction", "planning_job_id": "job-1",
            "accepted": True, "proof_changes": [{"action": "removed"}],
            "blocking": [{"id": "canonical_preflight", "severity": "blocking"}]}, AT + 60)
        same, same_run = fixture.mission()
        fixture.review(same_run, AT, approve=False, content={"a.py": "1"}, head="1" * 40)
        fixture.review(same_run, AT + 60, approve=True, content={"a.py": "1"}, head="1" * 40)
        fixed, fixed_run = fixture.mission()
        fixture.review(fixed_run, AT, approve=False, content={"agentos/example.py": "1"}, head="2" * 40)
        fixture.review(fixed_run, AT + 60, approve=True, content={"agentos/example.py": "2"}, head="3" * 40)
        fixture.event(fixed_run, {"kind": "delivery.gate_corrective_requested", "reviewed_head": "2" * 40,
            "red_modules": ["test_example", "test_base_red"], "own_red_modules": ["test_example"]}, AT + 10)
        fixture.event(fixed_run, {"kind": "delivery.merge_observed"}, AT + 120)
        block = fixture.put("Decision", {"kind": "auto_merge_blocked", "blocker": "composition_gate",
            "why_now": "canonical composition gate blocked auto-merge: operational_failure; command: x"}, AT + 30)
        fixture.link(block, fixed, "decides", AT + 30)
        fixture.put("Decision", {"verification_preflight": [{"code": "verification.runtime_unavailable"}]}, AT)
        before = digest_files(self.root)
        report = self.report()
        self.assertEqual(before, digest_files(self.root))
        rules = {(g["category"], g["check"]): g["rules"] for g in report["checks"]}
        self.assertEqual(rules, {
            ("readiness_rule", "spec_lint"): {"correction_change_unrecorded": 1},
            ("readiness_rule", "canonical_preflight"): {"correction_changed_proof": 1},
            ("binding_review", "review:reviewer_blocked"): {"same_content_approved": 1,
                                                            "content_changed_then_approved": 1},
            ("merge_gate", "test_example"): {"changed_covered_paths": 1},
            ("merge_gate", "test_base_red"): {"red_on_base_not_candidate": 1},
            ("merge_gate", "composition_gate:operational_failure"): {"no_code_verdict": 1},
            ("preflight_finding", "verification.runtime_unavailable"): {"spec_change_unrecorded": 1}})
        self.assertEqual(report["sources"]["graph"]["backend"], "postgresql")

    def test_landing_records_are_merge_gate_verdicts(self):
        directory = self.root / "verification-evidence/landing" / self.base / "records"
        directory.mkdir(parents=True)
        for index, failed in enumerate((["test_example"], [])):
            (directory / (f"{index:032x}.json")).write_text(json.dumps({
                "schema": "agentos.release-record.v1", "binding": {"head_commit": self.base, "tree": TREE},
                "executed_checks": ["test_example"], "attempts": [{"checks": ["test_example"],
                                                                  "failed_modules": failed}],
                "result": {"failed_modules": failed, "recorded_at": AT + index * 60}}))
        report = self.report()
        self.assertEqual(report["checks"][0]["category"], "merge_gate")
        self.assertEqual(report["checks"][0]["rules"], {"rerun_same_candidate_passed": 1})
        self.assertEqual(report["sources"]["landing"]["date_sources"], {"result.recorded_at": 2})

    def test_invalid_receipt_binding_is_reported_not_counted(self):
        write_gate(self.root, self.base, at=AT, failed={"test_example"}, executed={"test_example"})
        path = self.root / "verification-evidence/deploy" / (self.base + ".verdict.json")
        path.write_text(json.dumps({"checks": []}))
        report = self.report()
        self.assertEqual(report["checks"], [])
        self.assertEqual(len(report["sources"]["deploy_gate"]["invalid"]), 1)

    def test_cli_table_and_validation(self):
        later = commit(self.repo, {"agentos/example.py": "VALUE = 5\n"}, "fix")
        write_gate(self.root, self.base, at=AT, failed={"test_example"}, executed={"test_example"})
        write_gate(self.root, later, at=AT + 600, executed={"test_example"})
        result = subprocess.run([sys.executable, str(ledger.REPO_ROOT / "tools/check_ledger.py"),
            "--state-root", str(self.root), "--repository", str(self.repo), "--format", "table",
            "--as-of", "2026-11-15T01:00:00+01:00"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("deploy_gate/test_example", result.stdout)
        self.assertIn("catches 1", result.stdout)
        self.assertNotIn("WARNING", result.stdout)
        bare = subprocess.run([sys.executable, str(ledger.REPO_ROOT / "tools/check_ledger.py"),
            "--state-root", str(self.root), "--format", "table", "--as-of", "2026-11-15T01:00:00+01:00"],
            capture_output=True, text=True)
        self.assertEqual(bare.returncode, 0, bare.stderr)
        self.assertIn("WARNING: No --repository was given", bare.stdout)
        self.assertEqual(ledger.report(self.root, as_of=END)["limitations"][0], ledger.NO_REPOSITORY)
        for value in ("2026-11-15T00:00:00", "invalid", float("nan")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ledger.report(self.root, as_of=value)
        for days in (0, -1, float("inf"), True):
            with self.subTest(days=days), self.assertRaises(ValueError):
                ledger.report(self.root, as_of=END, days=days)

    def test_gate_registration_and_single_existing_lane_membership(self):
        self.assertIn("test_check_ledger", SUPPORT_CHECKS["tools/check_ledger.py"])
        manifest = json.loads((ledger.REPO_ROOT / "tests/gate_manifest.json").read_text())
        self.assertEqual(sum(lane.count("test_check_ledger") for lane in manifest["canonical_lanes"]), 1)


if __name__ == "__main__":
    unittest.main()
