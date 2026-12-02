"""Security findings that block the exact candidate (roadmap E03)."""

import io
import json
from pathlib import Path
from subprocess import TimeoutExpired, run as _run
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import security_findings as security, security_scanners as scanners

TOKEN = "ghp_" + "Z9y8X7w6" * 5
NOW = 1_800_000_000.0


def git(repo, *args):
    return _run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                capture_output=True, text=True, check=True).stdout.strip()


class Repository(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo, self.state = self.root / "repo", self.root / "state"
        self.repo.mkdir()
        self.state.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "app.py").write_text("print('hello')\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def change(self, text, name="app.py"):
        (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / name).write_text(text)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "candidate")
        return git(self.repo, "rev-parse", "HEAD")

    def scan(self, head, **kwargs):
        options = dict(state_dir=self.state, now=NOW, which=lambda tool: None)
        options.update(kwargs)
        return security.scan_candidate(self.repo, self.base, head, **options)


class CandidateScanTest(Repository):
    def test_a_seeded_critical_secret_blocks_and_is_never_stored(self):
        head = self.change(f"print('hello')\nTOKEN = '{TOKEN}'\n")
        result = self.scan(head)
        self.assertTrue(result["blocked"])
        [finding] = result["findings"]
        self.assertEqual((finding["rule"], finding["severity"], finding["path"], finding["line"],
                          finding["revision"], finding["disposition"]),
                         ("github-token", "critical", "app.py", 2, head, "open"))
        self.assertNotIn(TOKEN, json.dumps(result))
        self.assertIn("rotate it", security.failure_text(result))

    def test_only_added_lines_count(self):
        head = self.change(f"TOKEN = '{TOKEN}'\n")
        base_with_secret = head
        self.base = base_with_secret
        later = self.change(f"TOKEN = '{TOKEN}'\nprint('more')\n")
        self.assertFalse(self.scan(later)["blocked"])

    def test_documented_example_values_never_block(self):
        head = self.change("KEY = 'AKIAIOSFODNN7EXAMPLE'\nOAUTH = 'sk-ant-oat01-fake-credential'\n")
        result = self.scan(head)
        self.assertFalse(result["blocked"])
        self.assertEqual({f["severity"] for f in result["findings"]}, {"low"})

    def test_an_unexpired_owner_exception_lifts_the_block_and_an_expired_one_does_not(self):
        head = self.change(f"TOKEN = '{TOKEN}'\n")
        fingerprint = self.scan(head)["blocking"][0]
        security.record_exception(self.state, fingerprint, reason="rotated; test fixture",
                                  approver="brian", days=7, now=NOW)
        excepted = self.scan(head)
        self.assertFalse(excepted["blocked"])
        self.assertEqual(excepted["findings"][0]["exception"]["approver"], "brian")
        self.assertTrue(self.scan(head, now=NOW + 8 * 86400)["blocked"])
        for bad in (("short", "reason", 7), (fingerprint, " ", 7), (fingerprint, "ok", 120)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                security.record_exception(self.state, bad[0], reason=bad[1], approver="b", days=bad[2])

    def test_missing_scanner_coverage_is_never_clean(self):
        head = self.change("print('changed')\n")
        result = self.scan(head)
        self.assertEqual(result["status"], "coverage_incomplete")
        self.assertEqual(result["uncovered"], ["licenses", "static_analysis"])
        self.assertEqual(result["unaffected"], ["dependencies", "infrastructure"])
        self.assertEqual(sorted(result["coverage"]),
                         ["dependencies", "infrastructure", "licenses", "secrets", "static_analysis"])
        self.assertIn("bandit is not installed", result["coverage"]["static_analysis"]["reason"])

    def test_an_unreadable_diff_reports_secrets_uncovered_without_blocking(self):
        result = security.scan_candidate(self.root / "absent", "a" * 40, "b" * 40,
                                         state_dir=self.state, which=lambda tool: None)
        self.assertFalse(result["blocked"])
        self.assertIn("secrets", result["uncovered"])

    def test_the_cli_exits_non_zero_on_a_blocked_candidate(self):
        head = self.change(f"TOKEN = '{TOKEN}'\n")
        out = io.StringIO()
        args = SimpleNamespace(security_action="scan", repo=str(self.repo), base=self.base, head=head)
        result = self.scan(head)
        with mock.patch.object(security, "scan_candidate", return_value=result):
            self.assertEqual(security.cli(args, out=out), 1)
        self.assertTrue(json.loads(out.getvalue())["blocked"])


def replay(stdout, returncode=0):
    return lambda argv, cwd: SimpleNamespace(returncode=returncode, stdout=json.dumps(stdout), stderr="")


QUIET = {"osv-scanner": {"results": []}, "pip-audit": {"dependencies": []},
         "bandit": {"results": [], "errors": []}, "semgrep": {"results": [], "errors": []},
         "scancode": {"files": []}, "checkov": [], "hadolint": []}
#: One seeded critical or high finding per external area, as each scanner reports it.
SEEDED = {
    "dependencies": ("requirements.txt", "requests==2.0.0\n", {
        "osv-scanner": {"results": [{"source": {"path": "{scratch}/requirements.txt", "type": "lockfile"},
                                     "packages": [{"package": {"name": "Requests", "version": "2.0.0",
                                                               "ecosystem": "PyPI"},
                                                   "vulnerabilities": [{"id": "GHSA-aaaa", "aliases": ["CVE-1"]}],
                                                   "groups": [{"ids": ["GHSA-aaaa"], "max_severity": "9.8"}]}]}]},
        "pip-audit": {"dependencies": [{"name": "requests", "version": "2.0.0",
                                        "vulns": [{"id": "PYSEC-1", "aliases": ["GHSA-aaaa"]}]}]}},
        ("osv-scanner", "GHSA-aaaa", "critical", "requirements.txt", 0)),
    "static_analysis": ("app.py", "print('hello')\nsubprocess.call(cmd, shell=True)  # nosec\n", {
        "bandit": {"errors": [], "results": [
            {"filename": "./app.py", "line_number": 2, "line_range": [2], "test_id": "B602",
             "issue_severity": "HIGH", "issue_text": "shell=True"},
            {"filename": "./app.py", "line_number": 1, "line_range": [1], "test_id": "B001",
             "issue_severity": "HIGH", "issue_text": "on an unchanged line"}]}},
        ("bandit", "B602", "high", "app.py", 2)),
    "licenses": ("vendor/NOTICE", "Licensed under the GNU AGPL v3\n", {
        "scancode": {"files": [{"path": "vendor", "type": "directory"},
                               {"path": "vendor/NOTICE", "type": "file", "license_detections": [
                                   {"license_expression": "agpl-3.0", "matches": [{"start_line": 1}]}]}]}},
        ("scancode", "license:agpl-3.0", "high", "vendor/NOTICE", 1)),
    "infrastructure": ("Dockerfile", "FROM python:3\nUSER root\n", {
        "checkov": [{"check_type": "dockerfile", "results": {"failed_checks": [], "skipped_checks": [
            {"check_id": "CKV_DOCKER_8", "severity": "HIGH", "file_path": "/Dockerfile",
             "file_line_range": [2, 2], "suppress_comment": "candidate skip"}]}}]},
        ("checkov", "CKV_DOCKER_8", "high", "Dockerfile", 2)),
}


class ExternalScannerTest(Repository):
    def setUp(self):
        super().setUp()
        (self.state / scanners.SEMGREP_RULES).write_text("rules: []\n")
        (self.state / scanners.LICENSE_DENY_LIST).write_text(json.dumps({"deny": ["AGPL-3.0"]}))
        self.calls, self.outputs = [], {}

    def run_tool(self, argv, *, cwd, timeout):
        tool = Path(argv[0]).name
        listing = sorted(str(path.relative_to(cwd)) for path in Path(cwd).rglob("*") if path.is_file())
        self.calls.append((tool, argv, listing, timeout))
        output = self.outputs.get(tool, QUIET[tool])
        if isinstance(output, BaseException):
            raise output
        if callable(output):
            return output(argv, cwd)
        return replay(json.loads(json.dumps(output).replace("{scratch}", cwd)))(argv, cwd)

    def scan(self, head, **kwargs):
        options = dict(which=lambda tool: f"/opt/scanners/{tool}", run=self.run_tool)
        options.update(kwargs)
        return super().scan(head, **options)

    def tools_run(self):
        return [tool for tool, *_ in self.calls]

    def test_each_area_blocks_on_a_seeded_finding_until_an_owner_exception(self):
        for area, (name, text, outputs, expected) in SEEDED.items():
            with self.subTest(area=area):
                self.setUp()
                self.outputs = outputs
                head = self.change(text, name)
                result = self.scan(head)
                self.assertTrue(result["blocked"], result)
                self.assertEqual(result["status"], "blocked")
                [finding] = [f for f in result["findings"] if f["fingerprint"] in result["blocking"]]
                self.assertEqual((finding["scanner"], finding["rule"], finding["severity"], finding["path"],
                                  finding["line"], finding["revision"], finding["disposition"]),
                                 (*expected, head, "open"))
                self.assertEqual(set(finding), {"scanner", "rule", "severity", "path", "line", "revision",
                                                "evidence", "fingerprint", "owner", "disposition"})
                self.assertEqual(len([f for f in result["findings"] if f["scanner"] != "secrets"]), 1)
                self.assertEqual(result["uncovered"], [])
                self.assertIn("fix, upgrade or remove", security.failure_text(result))
                security.record_exception(self.state, finding["fingerprint"], reason="accepted for a test",
                                          approver="brian", days=7, now=NOW)
                excepted = self.scan(head)
                self.assertFalse(excepted["blocked"])
                self.assertEqual(excepted["status"], "findings")
                self.assertEqual(excepted["findings"][0]["disposition"], "excepted")
                self.assertTrue(self.scan(head, now=NOW + 8 * 86400)["blocked"])

    def test_only_scanners_whose_inputs_changed_run(self):
        head = self.change("print('changed')\n")
        result = self.scan(head)
        self.assertEqual(self.tools_run(), ["bandit", "semgrep", "scancode"])
        self.assertEqual(result["unaffected"], ["dependencies", "infrastructure"])
        self.assertEqual((result["status"], result["uncovered"]), ("clean", []))
        self.calls.clear()
        manifest = self.change("requests==2.32.3\n", "requirements.txt")
        self.base = head
        result = self.scan(manifest)
        self.assertEqual(self.tools_run(), ["osv-scanner", "pip-audit", "scancode"])
        [(_, audit, _, _)] = [call for call in self.calls if call[0] == "pip-audit"]
        self.assertEqual(audit[1:5], ["--requirement", "requirements.txt", "--no-deps", "--disable-pip"])
        self.assertEqual(result["unaffected"], ["infrastructure", "static_analysis"])
        self.assertEqual(result["status"], "clean")

    def test_an_area_that_could_not_be_scanned_is_never_clean(self):
        failures = {
            "missing tool": dict(which=lambda tool: None if tool == "semgrep" else tool),
            "failed run": dict(outputs={"bandit": replay(QUIET["bandit"], returncode=2)}),
            "timeout": dict(outputs={"semgrep": TimeoutExpired("semgrep", 5)}),
            "unreadable output": dict(outputs={"bandit": lambda argv, cwd: SimpleNamespace(
                returncode=0, stdout="not json", stderr="")}),
            "parse errors": dict(outputs={"bandit": {"results": [], "errors": [{"filename": "app.py"}]}}),
            "missing semgrep rules": dict(remove=scanners.SEMGREP_RULES),
        }
        head = self.change("print('changed')\n")
        for case, options in failures.items():
            with self.subTest(case=case):
                self.outputs = options.get("outputs", {})
                if "remove" in options:
                    (self.state / options["remove"]).unlink()
                result = self.scan(head, **({"which": options["which"]} if "which" in options else {}))
                self.assertEqual((result["status"], result["uncovered"]), ("coverage_incomplete", ["static_analysis"]))
                self.assertFalse(result["coverage"]["static_analysis"]["covered"])
                (self.state / scanners.SEMGREP_RULES).write_text("rules: []\n")
        for policy in ("missing", "unreadable"):
            with self.subTest(policy=policy):
                deny = self.state / scanners.LICENSE_DENY_LIST
                deny.unlink() if policy == "missing" else deny.write_text("{")
                result = self.scan(head)
                self.assertEqual(result["uncovered"], ["licenses"])
                self.assertIn(policy, result["coverage"]["licenses"]["reason"])

    def test_output_without_its_report_or_with_scan_errors_is_never_clean(self):
        cases = {
            "empty osv object": ("dependencies", "requirements.txt", "requests==2.0.0\n",
                                 {"osv-scanner": {}}),
            "empty checkov object": ("infrastructure", "Dockerfile", "FROM python:3\nUSER root\n",
                                     {"checkov": {}}),
            "scancode file errors": ("licenses", "vendor/NOTICE", "Licensed under the GNU AGPL v3\n", {
                "scancode": {"headers": [{"errors": []}], "files": [
                    {"path": "vendor/NOTICE", "type": "file", "license_detections": [],
                     "scan_errors": ["ERROR: for scanner: licenses: timeout"]}]}}),
        }
        for case, (area, name, text, outputs) in cases.items():
            with self.subTest(case=case):
                self.setUp()
                self.outputs = outputs
                result = self.scan(self.change(text, name))
                self.assertIn(area, result["uncovered"])
                self.assertNotEqual(result["status"], "clean")
                self.assertFalse(result["coverage"][area]["covered"])
                self.assertIn(next(iter(outputs)), result["coverage"][area]["reason"])

    def test_scanner_policy_comes_only_from_the_state_folder(self):
        (self.repo / ".semgrep.yml").write_text("rules: []\n")
        (self.repo / ".semgrepignore").write_text("app.py\n")
        head = self.change("import os\nos.system(cmd)  # nosemgrep  # nosec\n")
        self.scan(head)
        [(_, bandit, _, _)] = [call for call in self.calls if call[0] == "bandit"]
        [(_, semgrep, listing, timeout)] = [call for call in self.calls if call[0] == "semgrep"]
        self.assertIn("--ignore-nosec", bandit)
        self.assertEqual(semgrep[semgrep.index("--config") + 1], str(self.state / scanners.SEMGREP_RULES))
        self.assertIn("--disable-nosem", semgrep)
        self.assertEqual((semgrep[-1], listing, timeout), ("app.py", ["app.py"], scanners.DEFAULT_TIMEOUT))
        self.assertFalse(any(".semgrep" in arg for arg in semgrep if not arg.startswith(str(self.state))))

    def test_checkov_summary_is_readable_only_without_failed_checks(self):
        head = self.change("FROM python:3\nUSER root\n", "Dockerfile")
        for failed in (0, 1):
            summary = {"passed": 0, "failed": failed, "parsing_errors": 0, "resource_count": 1}
            for report in (summary, [summary], {"results": {}, "summary": summary}):
                with self.subTest(report=report):
                    self.outputs = {"checkov": report}
                    result = self.scan(head)
                    if failed:
                        self.assertIn("infrastructure", result["uncovered"])
                        self.assertNotEqual(result["status"], "clean")
                        self.assertFalse(result["coverage"]["infrastructure"]["covered"])
                        self.assertIn("without their details",
                                      result["coverage"]["infrastructure"]["reason"])
                    else:
                        self.assertEqual(result["status"], "clean")
                        self.assertTrue(result["coverage"]["infrastructure"]["covered"])

    def test_pip_audit_vulnerability_blocks_the_head_when_osv_is_missing(self):
        head = self.change("requests==2.0.0\n", "requirements.txt")
        self.outputs = {"pip-audit": replay(SEEDED["dependencies"][2]["pip-audit"], returncode=1)}
        result = self.scan(head, which=lambda tool: None if tool == "osv-scanner" else tool)
        self.assertIn("pip-audit", self.tools_run())
        self.assertNotIn("osv-scanner", self.tools_run())
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(result["blocked"])
        [finding] = result["findings"]
        self.assertEqual((finding["scanner"], finding["rule"], finding["severity"], finding["path"],
                          finding["revision"], finding["disposition"]),
                         ("pip-audit", "PYSEC-1", "high", "requirements.txt", head, "open"))
        self.assertEqual(result["blocking"], [finding["fingerprint"]])
        self.assertIn("dependencies", result["uncovered"])
        security.record_exception(self.state, finding["fingerprint"], reason="accepted for a test",
                                  approver="brian", days=7, now=NOW)
        self.assertFalse(self.scan(head, which=lambda tool: None if tool == "osv-scanner" else tool)["blocked"])


class SbomTest(Repository):
    def test_pinned_python_and_npm_dependencies_become_components(self):
        (self.repo / "pyproject.toml").write_text(
            '[project]\nname = "x"\ndependencies = ["requests==2.32.3", "loose>=1"]\n'
            '[project.optional-dependencies]\npg = ["psycopg[binary]==3.3.5"]\n')
        (self.repo / "package.json").write_text(json.dumps(
            {"dependencies": {"react": "18.3.1", "ranged": "^1.0.0"}}))
        bom = security.sbom(self.repo, revision="abc")
        self.assertEqual((bom["bomFormat"], bom["specVersion"]), ("CycloneDX", "1.5"))
        self.assertEqual(sorted(c["purl"] for c in bom["components"]),
                         ["pkg:npm/react@18.3.1", "pkg:pypi/psycopg@3.3.5", "pkg:pypi/requests@2.32.3"])
        self.assertEqual(bom["metadata"]["component"]["version"], "abc")


if __name__ == "__main__":
    unittest.main()
