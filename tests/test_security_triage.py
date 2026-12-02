"""Findings close only after a verified fix (roadmap C13, first slice)."""

import argparse
import io
import os
from pathlib import Path
from subprocess import run as _run
import subprocess
import tempfile
import unittest
from unittest import mock

from agentos import security_findings as findings
from agentos import security_triage as triage

TOKEN = "ghp_" + "M5n6B7v8" * 5
NOW = 1_800_000_000.0
DAY = 86400


def git(repo, *args):
    return _run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                capture_output=True, text=True, check=True).stdout.strip()


class TriageTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo, self.state = root / "repo", root / "state"
        self.repo.mkdir()
        self.state.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "app.py").write_text("print('hi')\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def commit(self, text):
        (self.repo / "app.py").write_text(text)
        git(self.repo, "commit", "-qam", "change")
        return git(self.repo, "rev-parse", "HEAD")

    def scanned(self):
        self.leaky = self.commit(f"TOKEN = '{TOKEN}'\n")
        result = findings.scan_candidate(self.repo, self.base, self.leaky, state_dir=self.state,
                                         now=NOW, which=lambda tool: None)
        return result["blocking"][0]

    def test_a_scan_opens_the_finding_as_unknown(self):
        fingerprint = self.scanned()
        [row] = triage.report(self.state, now=NOW)
        self.assertEqual((row["fingerprint"], row["status"], row["rule"]), (fingerprint, "unknown", "github-token"))

    def test_judgements_need_evidence_and_never_close(self):
        fingerprint = self.scanned()
        with self.assertRaisesRegex(ValueError, "evidence_required"):
            triage.triage(self.state, fingerprint, "confirmed", actor="brian", evidence=" ")
        with self.assertRaisesRegex(ValueError, "status_invalid"):
            triage.triage(self.state, fingerprint, "fixed", actor="brian", evidence="merged the fix")
        with self.assertRaisesRegex(ValueError, "needs_expiry"):
            triage.triage(self.state, fingerprint, "accepted_risk", actor="brian", evidence="test key")
        triage.triage(self.state, fingerprint, "confirmed", actor="brian", evidence="live token",
                      owner="brian", due=NOW + DAY, now=NOW)
        [row] = triage.report(self.state, now=NOW + 2 * DAY)
        self.assertEqual((row["status"], row["owner"], row["overdue"]), ("confirmed", "brian", True))

    def test_only_a_clean_retest_of_the_repaired_candidate_fixes_it(self):
        fingerprint = self.scanned()
        still = triage.retest(self.state, fingerprint, root=self.repo, head=self.leaky, now=NOW)
        self.assertFalse(still["fixed"])
        repaired = self.commit("TOKEN = os.environ['TOKEN']\n")
        fixed = triage.retest(self.state, fingerprint, root=self.repo, head=repaired, now=NOW + 10)
        self.assertEqual((fixed["status"], fixed["candidate"]), ("fixed", repaired))
        [row] = triage.report(self.state, now=NOW + 20)
        self.assertEqual(row["status"], "fixed")

    def test_failed_candidate_blob_reads_never_append_fixed(self):
        fingerprint = self.scanned()
        before = (self.state / triage.LEDGER).read_bytes()
        for partial in (b"", b"print('partial clean output')\n"):
            with self.subTest(partial=partial):
                def failed_show(argv, **kwargs):
                    if argv[3] == "show":
                        return subprocess.CompletedProcess(argv, 128, partial, b"fixture unreadable blob")
                    return _run(argv, **kwargs)
                with mock.patch.object(triage.subprocess, "run", side_effect=failed_show):
                    with self.assertRaises(subprocess.CalledProcessError):
                        triage.retest(self.state, fingerprint, root=self.repo, head=self.leaky, now=NOW)
                self.assertEqual((self.state / triage.LEDGER).read_bytes(), before)

    def test_failed_deployed_blob_read_preserves_the_finding_history(self):
        fingerprint, _ = self.deployed()
        repaired = self.commit("print('clean')\n")
        shipped = self.commit("print('shipped')\n")
        before = (self.state / triage.LEDGER).read_bytes()
        def failed_show(argv, **kwargs):
            if argv[3:5] == ["show", f"{shipped}:app.py"]:
                return subprocess.CompletedProcess(argv, 128, b"", b"fixture missing object")
            return _run(argv, **kwargs)
        with mock.patch.object(triage.subprocess, "run", side_effect=failed_show):
            with self.assertRaises(subprocess.CalledProcessError):
                triage.retest(self.state, fingerprint, root=self.repo, head=repaired, deployed=shipped, now=NOW)
        self.assertEqual((self.state / triage.LEDGER).read_bytes(), before)

    def test_a_fixed_finding_seen_again_is_reopened_with_its_history(self):
        fingerprint = self.scanned()
        triage.retest(self.state, fingerprint, root=self.repo, head=self.commit("print('clean')\n"), now=NOW)
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.scanned(), fingerprint)
        [row] = triage.report(self.state, now=NOW)
        self.assertEqual((row["status"], row["reopened"], row["history"]), ("reopened", True, 3))

    def test_an_accepted_risk_past_its_expiry_is_open_again(self):
        fingerprint = self.scanned()
        triage.triage(self.state, fingerprint, "accepted_risk", actor="brian", evidence="rotated, test only",
                      expires=NOW + DAY, now=NOW)
        self.assertEqual(triage.report(self.state, now=NOW)[0]["status"], "accepted_risk")
        self.assertEqual(triage.report(self.state, now=NOW + 2 * DAY)[0]["status"], "open_again")

    def deployed(self, release="v1", now=NOW):
        fingerprint = self.scanned()
        return fingerprint, triage.record_deployment(self.state, fingerprint, release, actor="brian", now=now)

    def test_a_deployment_keeps_the_status_and_names_the_release(self):
        fingerprint, row = self.deployed()
        self.assertEqual((row["fingerprint"], row["status"], row["deployed"], row["actor"]),
                         (fingerprint, "unknown", "v1", "brian"))
        self.assertTrue(row["evidence_sha256"])
        with self.assertRaisesRegex(ValueError, "security.finding_unknown"):
            triage.record_deployment(self.state, "f" * 24, "v1", actor="brian")

    def test_a_clean_candidate_leaves_a_deployed_finding_open(self):
        fingerprint, _ = self.deployed()
        triage.record_deployment(self.state, fingerprint, "v2", actor="brian", now=NOW + 1)
        repaired = self.commit("print('clean')\n")
        result = triage.retest(self.state, fingerprint, root=self.repo, head=repaired, now=NOW + 2)
        self.assertFalse(result["fixed"])
        self.assertIn("deployed release v2", result["detail"])
        [row] = triage.report(self.state, now=NOW + 3)
        self.assertEqual((row["status"], row["deployed"]), ("unknown", "v2"))

    def test_only_a_clean_deployment_descending_from_the_repair_fixes_it(self):
        fingerprint, _ = self.deployed()
        repaired = self.commit("print('clean')\n")
        apart = triage.retest(self.state, fingerprint, root=self.repo, head=repaired, deployed=self.base, now=NOW)
        self.assertFalse(apart["fixed"])
        self.assertIn("does not descend", apart["detail"])
        leaky_again = self.commit(f"TOKEN = '{TOKEN}'\n")
        held = triage.retest(self.state, fingerprint, root=self.repo, head=repaired, deployed=leaky_again, now=NOW)
        self.assertFalse(held["fixed"])
        self.assertIn("still in deployed head", held["detail"])
        shipped = self.commit("print('shipped')\n")
        fixed = triage.retest(self.state, fingerprint, root=self.repo, head=repaired, deployed=shipped, now=NOW + 1)
        self.assertEqual((fixed["status"], fixed["deployment"]), ("fixed", {"release": "v1", "head": shipped}))
        [row] = triage.report(self.state, now=NOW + 2)
        self.assertEqual((row["status"], row["deployed"]), ("fixed", "v1"))

    def test_the_cli_exits_non_zero_until_the_deployment_is_verified(self):
        fingerprint = self.scanned()
        repaired = self.commit("print('clean')\n")
        parser = argparse.ArgumentParser()
        findings.add_cli(parser.add_subparsers(dest="command"))

        def run(*argv):
            return findings.cli(parser.parse_args(["security", *argv]), out=io.StringIO())

        retest = ("retest", fingerprint, "--repo", str(self.repo), "--head", repaired)
        with mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(self.state)}):
            self.assertEqual(run("deployed", fingerprint, "--release", "v1"), 0)
            self.assertEqual(run(*retest), 1)
            self.assertEqual(run(*retest, "--deployed", self.base), 1)
            self.assertEqual(run(*retest, "--deployed", repaired), 0)
        [row] = triage.report(self.state)
        self.assertEqual((row["status"], row["deployed"]), ("fixed", "v1"))


if __name__ == "__main__":
    unittest.main()
