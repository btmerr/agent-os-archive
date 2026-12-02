"""Native receipt projections over disposable files; no services or providers."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from agentos.brain_gate import receipt_diagnostics_binding
from tools.maintenance_history import collect


class NativeHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.directory = self.root / "verification-evidence/deploy"
        self.directory.mkdir(parents=True)
        self.candidate = "a" * 40
        self.repository = "github.com/example/project"

    def write(self, name, value):
        path = self.directory / name
        path.write_text(json.dumps(value))
        os.utime(path, (1000, 1000))

    def fixture(self):
        checks = lambda passed: [{"module_results": [{"check": "test_example",
            "passed": passed, "exit_code": 0 if passed else 1}],
            "shard_status": [{"modules": ["test_example"], "status": "PASS:fly"}]}]
        verdict = {"checks": checks(False), "rerun": {"checks": checks(True)},
                   "proof_artifact": {"image": "image@sha256:" + "b" * 64}}
        receipt = {"schema": "agentos.deploy-gate-receipt.v1",
            "binding": {"head_commit": self.candidate, "tree": "c" * 40, "environment": "e" * 64},
            "result": {"duration_seconds": 12}, "deployment_timing": {"outcome": "releasing"},
            "diagnostics_binding": receipt_diagnostics_binding(self.repository, self.candidate, verdict)}
        self.write(self.candidate + ".json", receipt)
        self.write(self.candidate + ".verdict.json", verdict)
        self.write(self.candidate + ".release.json", {"commit": self.candidate, "status": "deployed"})
        return receipt, verdict

    def collect(self, **changes):
        return collect(self.root, **{"repository_identity": self.repository, "as_of": 1001,
                                     **changes})

    def test_keeps_attempts_separate_and_does_not_invent_runner_or_test_timings(self):
        self.fixture()
        result = self.collect()
        self.assertEqual(len(result["runs"]), 1)
        self.assertEqual(len(result["records"]), 2)
        group = result["flakes"]["groups"][0]
        self.assertEqual((group["passes"], group["failures"], group["classification"]), (1, 1, "unknown"))
        self.assertIsNone(result["ci"]["baseline"]["runner_minutes_per_day"])
        self.assertEqual(result["runs"][0]["wall_seconds"], 12)
        self.assertEqual(len(result["findings"]), 1)
        self.assertIn("sha256:", result["sources"][0]["receipt"])

    def test_changed_verdict_wrong_repository_and_symlinks_do_not_count(self):
        receipt, verdict = self.fixture()
        self.assertEqual(len(self.collect(repository_identity="wrong")["unavailable"]), 1)
        verdict["checks"] = []
        self.write(self.candidate + ".verdict.json", verdict)
        self.assertEqual(len(self.collect()["unavailable"]), 1)
        path = self.directory / (self.candidate + ".verdict.json")
        path.unlink()
        target = self.root / "untrusted.json"
        target.write_text(json.dumps(verdict))
        path.symlink_to(target)
        self.assertEqual(self.collect()["runs"], [])

    def test_missing_directory_is_unavailable_and_window_and_limit_are_explicit(self):
        with self.assertRaises(ValueError):
            collect(self.root / "missing", repository_identity=self.repository)
        self.fixture()
        self.assertEqual(self.collect(as_of=1000 + 8 * 86400)["runs"], [])
        self.assertFalse(self.collect(limit=1)["truncated"])
        for changes in ({"days": 0}, {"limit": 0}, {"as_of": float("nan")}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.collect(**changes)

    def test_large_history_refuses_without_emitting_partial_totals(self):
        receipt, verdict = self.fixture()
        verdict["checks"][0]["module_results"] = [
            {"check": f"test_large_{index}", "passed": True, "exit_code": 0}
            for index in range(10_001)]
        receipt["diagnostics_binding"] = receipt_diagnostics_binding(
            self.repository, self.candidate, verdict)
        self.write(self.candidate + ".json", receipt)
        self.write(self.candidate + ".verdict.json", verdict)
        with self.assertRaisesRegex(ValueError, "observation_budget_exceeded"):
            self.collect()
