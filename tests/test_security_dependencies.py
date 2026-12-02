"""Pinned dependencies with known advisories block the exact candidate (roadmap C13)."""

import argparse
import io
import json
import os
from pathlib import Path
from subprocess import run as _run
import tempfile
import unittest
from unittest import mock

from agentos import security_dependencies as dependencies
from agentos import security_findings as security
from agentos import security_triage as triage

NOW = 1_800_000_000.0
DAY = 86400
REACHABLE = {
    "id": "PYSEC-0001", "summary": "unsafe_render evaluates templates", "aliases": ["CVE-0000-0001"],
    "affected": [{"package": {"ecosystem": "PyPI", "name": "Insecure_Lib"}, "versions": ["1.0.0"],
                  "ecosystem_specific": {"imports": [{"path": "insecure_lib.render", "symbols": ["unsafe_render"]}]},
                  "database_specific": {"severity": "CRITICAL"}}]}
UNUSED = {
    "id": "PYSEC-0002",
    "affected": [{"package": {"ecosystem": "PyPI", "name": "safe-lib"}, "versions": ["2.0.0"],
                  "ecosystem_specific": {"imports": [{"path": "safe_lib.parser", "symbols": ["parse"]}]}}],
    "database_specific": {"severity": "HIGH"}}
NO_IMPORTS = {"id": "GHSA-aaaa-bbbb-cccc",
              "affected": [{"package": {"ecosystem": "npm", "name": "leftpad-x"}, "versions": ["1.2.3"]}]}
OTHER_VERSION = {"id": "PYSEC-0003", "database_specific": {"severity": "LOW"},
                 "affected": [{"package": {"ecosystem": "PyPI", "name": "insecure-lib"}, "versions": ["0.9.0"]}]}
APP = "from insecure_lib.render import unsafe_render\n\n\nprint(unsafe_render('{{ x }}'))\n"


def git(repo, *args):
    return _run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                capture_output=True, text=True, check=True).stdout.strip()


class VulnerableProject(unittest.TestCase):
    """A disposable project pinning vulnerable PyPI and npm packages, with app.py using one."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo, self.state = root / "repo", root / "state"
        self.repo.mkdir()
        self.state.mkdir()
        self.advisories = root / "osv.json"
        self.write_advisories(REACHABLE, UNUSED, NO_IMPORTS, OTHER_VERSION)
        git(self.repo, "init", "-q", "-b", "main")
        self.head = self.commit({
            "requirements.txt": "insecure-lib==1.0.0\nsafe-lib==2.0.0\n",
            "package.json": json.dumps({"dependencies": {"leftpad-x": "1.2.3"}}, indent=2),
            "app.py": APP, "tools/other.py": "import os\n"})

    def commit(self, files):
        for name, text in files.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(text)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "change")
        return git(self.repo, "rev-parse", "HEAD")

    def write_advisories(self, *records):
        self.advisories.write_text(json.dumps(list(records)))

    def scan(self, head=None, **kwargs):
        options = dict(advisories=self.advisories, state_dir=self.state, now=NOW, which=lambda tool: None)
        options.update(kwargs)
        return security.scan_dependencies(self.repo, head or self.head, **options)

    def by_rule(self, result):
        return {finding["rule"]: finding for finding in result["findings"]}


class ReachabilityTest(VulnerableProject):
    def test_each_finding_names_the_head_and_its_reachability(self):
        result = self.scan("main")
        found = self.by_rule(result)
        self.assertEqual(sorted(found), ["GHSA-aaaa-bbbb-cccc", "PYSEC-0001", "PYSEC-0002"])
        self.assertEqual(result["candidate"], self.head)
        for finding in found.values():
            self.assertEqual((finding["scanner"], finding["revision"], finding["reachability"]["candidate"]),
                             ("dependencies", self.head, self.head))
        reachable = found["PYSEC-0001"]
        self.assertEqual((reachable["severity"], reachable["path"], reachable["line"], reachable["package"]),
                         ("critical", "requirements.txt", 1,
                          {"ecosystem": "pypi", "name": "insecure-lib", "version": "1.0.0"}))
        self.assertEqual(reachable["reachability"]["status"], "reachable")
        self.assertEqual(reachable["reachability"]["evidence"], [
            "app.py:1: from insecure_lib.render import unsafe_render",
            "app.py:4: print(unsafe_render('{{ x }}'))"])
        self.assertEqual(reachable["fingerprint"],
                         security.fingerprint("PYSEC-0001", "pypi:insecure-lib", "1.0.0"))
        self.assertEqual(reachable["evidence"]["sha256"],
                         dependencies.evidence_sha256("pypi", "insecure-lib", "1.0.0"))
        unused = found["PYSEC-0002"]["reachability"]
        self.assertEqual((unused["status"], unused["searched"], unused["searched_count"]),
                         ("not_reachable", ["app.py", "tools/other.py"], 2))
        unknown = found["GHSA-aaaa-bbbb-cccc"]
        self.assertEqual((unknown["severity"], unknown["path"], unknown["line"]), ("high", "package.json", 3))
        self.assertEqual(unknown["reachability"]["status"], "unknown")
        self.assertIn("lists no affected imports", unknown["reachability"]["reason"])

    def test_a_symbol_used_through_a_module_import_is_reachable(self):
        head = self.commit({"app.py": "import insecure_lib.render as r\n\nr.unsafe_render('x')\n"})
        reach = self.by_rule(self.scan(head))["PYSEC-0001"]["reachability"]
        self.assertEqual(reach["evidence"], ["app.py:1: import insecure_lib.render as r",
                                             "app.py:3: r.unsafe_render('x')"])
        other = self.commit({"app.py": "from insecure_lib.render import safe_render\n"})
        self.assertEqual(self.by_rule(self.scan(other))["PYSEC-0001"]["reachability"]["status"], "not_reachable")

    def test_an_unreadable_head_leaves_reachability_unknown(self):
        reach = dependencies.reachability("f" * 40, "pypi", [("insecure_lib", ())], OSError("gone"))
        self.assertEqual((reach["status"], reach["candidate"]), ("unknown", "f" * 40))
        self.assertIn("could not be read", reach["reason"])
        unparsed = self.commit({"broken.py": "def (:\n", "app.py": "print('nothing')\n"})
        reach = self.by_rule(self.scan(unparsed))["PYSEC-0001"]["reachability"]
        self.assertEqual((reach["status"], reach["unparsed"]), ("unknown", ["broken.py"]))

    def test_osv_scanner_output_is_read_like_a_record_list(self):
        self.advisories.write_text(json.dumps({"results": [{"source": {"path": "requirements.txt"}, "packages": [
            {"package": {"name": "insecure-lib"}, "vulnerabilities": [REACHABLE]}]}]}))
        self.assertEqual(list(self.by_rule(self.scan())), ["PYSEC-0001"])
        self.advisories.write_text(json.dumps({"vulns": "not osv"}))
        result = self.scan()
        self.assertFalse(result["coverage"]["dependencies"]["covered"])
        self.assertNotEqual(result["status"], "clean")


class VerdictTest(VulnerableProject):
    def test_disputed_dependency_is_reported_without_blocking_until_confirmed(self):
        self.write_advisories(REACHABLE)
        initial = self.scan()
        fingerprint = self.by_rule(initial)["PYSEC-0001"]["fingerprint"]
        self.assertEqual(initial["blocking"], [fingerprint])
        disputed = triage.triage(self.state, fingerprint, "disputed", actor="brian",
                                  evidence="The affected template input is owner controlled", now=NOW + 1)
        history = triage.history(self.state)
        for when in (NOW + 2, NOW + 3):
            result = self.scan(now=when)
            finding = self.by_rule(result)["PYSEC-0001"]
            self.assertEqual((result["blocked"], result["blocking"], result["status"]),
                             (False, [], "findings"))
            self.assertEqual(finding["disposition"], "disputed")
            self.assertEqual(finding["dispute"], {key: disputed[key] for key in ("actor", "evidence", "at")})
            self.assertEqual(triage.history(self.state), history)
        self.assertEqual([row["status"] for row in history[fingerprint]], ["unknown", "disputed"])
        [reported] = triage.report(self.state, now=NOW + 3)
        self.assertEqual((reported["status"], reported["history"]), ("disputed", 2))

        triage.triage(self.state, fingerprint, "confirmed", actor="brian",
                      evidence="Untrusted input reaches the template after all", now=NOW + 4)
        confirmed = self.scan(now=NOW + 5)
        self.assertTrue(confirmed["blocked"])
        self.assertEqual(confirmed["blocking"], [fingerprint])
        finding = self.by_rule(confirmed)["PYSEC-0001"]
        self.assertEqual(finding["disposition"], "open")
        self.assertNotIn("dispute", finding)
        self.assertEqual([row["status"] for row in triage.history(self.state)[fingerprint]],
                         ["unknown", "disputed", "confirmed"])

    def test_disputed_secret_still_blocks_the_candidate(self):
        head = self.commit({"credentials.py": "TOKEN = '" + "ghp_" + "M5n6B7v8" * 5 + "'\n"})

        def scan():
            return security.scan_candidate(self.repo, self.head, head, state_dir=self.state,
                                           now=NOW, which=lambda tool: None)

        [fingerprint] = scan()["blocking"]
        triage.triage(self.state, fingerprint, "disputed", actor="brian",
                      evidence="Owner believes this credential is inactive", now=NOW + 1)
        result = scan()
        self.assertTrue(result["blocked"])
        self.assertEqual(result["blocking"], [fingerprint])
        [finding] = result["findings"]
        self.assertEqual((finding["scanner"], finding["disposition"]), ("secrets", "open"))
        self.assertNotIn("dispute", finding)
        self.assertEqual(triage.history(self.state)[fingerprint][-1]["status"], "disputed")

    def test_reachable_and_unknown_block_and_not_reachable_is_only_reported(self):
        result = self.scan()
        found = self.by_rule(result)
        self.assertTrue(result["blocked"])
        self.assertEqual(sorted(result["blocking"]),
                         sorted(found[rule]["fingerprint"] for rule in ("PYSEC-0001", "GHSA-aaaa-bbbb-cccc")))
        self.assertEqual(found["PYSEC-0002"]["disposition"], "open")
        self.write_advisories(UNUSED)
        reported = self.scan()
        self.assertEqual((reported["blocked"], reported["status"], reported["finding_count"]),
                         (False, "findings", 1))

    def test_no_advisories_and_no_scanner_is_never_clean(self):
        result = self.scan(advisories=None)
        self.assertFalse(result["coverage"]["dependencies"]["covered"])
        self.assertEqual((result["status"], result["uncovered"]), ("coverage_incomplete", ["dependencies"]))
        self.write_advisories()
        self.assertEqual(self.scan()["status"], "clean")
        missing = self.scan("f" * 40)
        self.assertEqual((missing["status"], missing["candidate"]), ("coverage_incomplete", None))

    def test_an_unexpired_owner_exception_excepts_and_an_expired_one_blocks(self):
        for fingerprint in self.scan()["blocking"]:
            security.record_exception(self.state, fingerprint, reason="no fix released yet", approver="brian",
                                      days=7, now=NOW)
        excepted = self.scan()
        self.assertFalse(excepted["blocked"])
        self.assertEqual(self.by_rule(excepted)["PYSEC-0001"]["disposition"], "excepted")
        self.assertEqual(self.by_rule(excepted)["PYSEC-0001"]["exception"]["approver"], "brian")
        expired = self.scan(now=NOW + 8 * DAY)
        self.assertTrue(expired["blocked"])
        self.assertEqual(self.by_rule(expired)["PYSEC-0001"]["disposition"], "open")


class RetestTest(VulnerableProject):
    def test_non_low_findings_enter_the_ledger_with_their_scanner(self):
        self.scan()
        rows = {row["rule"]: row for row in triage.report(self.state, now=NOW)}
        self.assertEqual(sorted(rows), ["GHSA-aaaa-bbbb-cccc", "PYSEC-0001", "PYSEC-0002"])
        self.assertEqual({row["scanner"] for row in rows.values()}, {"dependencies"})
        self.assertEqual({row["status"] for row in rows.values()}, {"unknown"})

    def test_only_a_head_without_the_vulnerable_pin_is_fixed(self):
        fingerprint = self.by_rule(self.scan())["PYSEC-0001"]["fingerprint"]
        unused = self.commit({"app.py": "print('no longer imported')\n"})
        still = triage.retest(self.state, fingerprint, root=self.repo, head=unused, now=NOW)
        self.assertEqual((still["fixed"], still["status"]), (False, "unknown"))
        repaired = self.commit({"requirements.txt": "insecure-lib==1.0.1\nsafe-lib==2.0.0\n"})
        fixed = triage.retest(self.state, fingerprint, root=self.repo, head=repaired, now=NOW + 1)
        self.assertEqual((fixed["status"], fixed["candidate"], fixed["scanner"]), ("fixed", repaired, "dependencies"))
        npm = self.by_rule(self.scan(repaired))["GHSA-aaaa-bbbb-cccc"]["fingerprint"]
        self.assertFalse(triage.retest(self.state, npm, root=self.repo, head=repaired, now=NOW + 2)["fixed"])
        rows = {row["fingerprint"]: row["status"] for row in triage.report(self.state, now=NOW + 3)}
        self.assertEqual((rows[fingerprint], rows[npm]), ("fixed", "unknown"))

    def test_the_cli_prints_the_verdict_and_exits_non_zero_only_when_blocked(self):
        parser = argparse.ArgumentParser()
        security.add_cli(parser.add_subparsers(dest="command"))

        def run(*argv):
            out = io.StringIO()
            code = security.cli(parser.parse_args(["security", "dependencies", "--repo", str(self.repo),
                                                   "--head", self.head, *argv]), out=out)
            return code, json.loads(out.getvalue())

        with mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(self.state)}):
            code, blocked = run("--advisories", str(self.advisories))
            self.assertEqual((code, blocked["status"], blocked["candidate"]), (1, "blocked", self.head))
            self.write_advisories()
            code, clean = run("--advisories", str(self.advisories))
            self.assertEqual((code, clean["status"]), (0, "clean"))


if __name__ == "__main__":
    unittest.main()
