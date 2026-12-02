"""Socket-free authorization proof against disposable apps at exact Git heads."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from agentos import security_authz as authz
from agentos import security_findings as security
from agentos import security_triage as triage
from tests.test_security_dependencies import NO_IMPORTS, REACHABLE, UNUSED
from tests.test_security_triage import DAY, NOW, git

PROBE = {"id": "read-record", "kind": "authorization", "principal": "alice",
         "method": "GET", "path": "/records/2"}
APP = """import json
from pathlib import Path

def handle(principal, method, path):
    assert (principal, method, path) == ('alice', 'GET', '/records/2')
    print('fixture log')
    return 200, json.loads(Path('records.json').read_text())
"""
DENIED = "def handle(principal, method, path):\n    return 403, []\n"


class FixtureAuthorizationTest(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT")))
        self.root = Path(scratch)
        self.repo, self.state = self.root / "repo", self.root / "state"
        self.repo.mkdir()
        self.state.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        self.fixture = {"disposable": True, "entry": "app:handle", "probes": [dict(PROBE)]}
        self.head = self.commit({"security-fixture.json": json.dumps(self.fixture), "app.py": APP,
                                 "records.json": json.dumps([{"owner": "bob", "private": "private record"}])})

    def commit(self, files):
        for path, content in files.items():
            target = self.repo / path
            if content is None:
                target.unlink()
            else:
                target.write_text(content)
        git(self.repo, "add", "--all")
        git(self.repo, "commit", "-qm", "fixture change")
        return git(self.repo, "rev-parse", "HEAD")

    def scan(self, head=None, **options):
        return authz.check(self.repo, head or self.head, state_dir=self.state, **options)

    def test_unauthorized_read_blocks_and_enters_exact_head_in_ledger(self):
        result = self.scan("main")
        self.assertEqual((result["status"], result["blocked"], result["candidate"]),
                         ("blocked", True, self.head))
        [finding] = result["findings"]
        self.assertEqual((finding["scanner"], finding["rule"], finding["severity"], finding["path"],
                          finding["revision"]),
                         ("authz", "unauthorized-access", "high", PROBE["path"], self.head))
        identity = json.dumps({key: PROBE[key] for key in ("id", "method", "path", "principal")},
                              sort_keys=True, separators=(",", ":"))
        sha = hashlib.sha256(identity.encode()).hexdigest()
        self.assertEqual(finding["evidence"]["sha256"], sha)
        [row] = triage.history(self.state)[finding["fingerprint"]]
        self.assertEqual((row["status"], row["candidate"], row["evidence_sha256"], row["scanner"]),
                         ("unknown", self.head, sha, "authz"))
        self.assertNotIn("private record", (self.state / triage.LEDGER).read_text())
        self.assertEqual(authz.failing_probe_hashes(self.repo, self.head), {sha})
        self.scan()
        self.assertEqual(len(triage.history(self.state)[finding["fingerprint"]]), 1)

    def test_data_access_lists_detect_foreign_records_and_accept_own_records(self):
        self.fixture["probes"][0]["kind"] = "data_access"
        for records, blocked in (([{"owner": "alice"}, {"owner": "bob"}], True),
                                 ([{"owner": "alice"}], False), ([], False)):
            with self.subTest(records=records):
                head = self.commit({"security-fixture.json": json.dumps(self.fixture),
                                    "records.json": json.dumps(records)})
                result = self.scan(head)
                self.assertEqual(result["blocked"], blocked)
                self.assertEqual(result["finding_count"], int(blocked))

    def test_retest_requires_denial_at_the_repaired_head(self):
        [fingerprint] = self.scan()["blocking"]
        repaired = self.commit({"app.py": DENIED})
        still_open = triage.retest(self.state, fingerprint, root=self.repo, head=self.head)
        self.assertFalse(still_open["fixed"])
        self.assertEqual(still_open["status"], "unknown")
        fixed = triage.retest(self.state, fingerprint, root=self.repo, head=repaired)
        self.assertEqual((fixed["status"], fixed["candidate"]), ("fixed", repaired))
        self.assertFalse(self.scan(repaired)["blocked"])
        self.scan(self.head)
        self.assertEqual(triage.report(self.state)[0]["status"], "reopened")

    def test_retest_without_fixture_or_original_probe_keeps_finding_open(self):
        [fingerprint] = self.scan()["blocking"]
        original_ledger = (self.state / triage.LEDGER).read_bytes()
        for declaration in (None, {**self.fixture, "disposable": False},
                            {**self.fixture, "probes": [{**PROBE, "id": "replacement"}]}):
            with self.subTest(declaration=declaration):
                head = self.commit({"security-fixture.json": None if declaration is None
                                    else json.dumps(declaration), "app.py": DENIED})
                result = triage.retest(self.state, fingerprint, root=self.repo, head=head)
                self.assertEqual((result["fixed"], result["status"]), (False, "unknown"))
                self.assertEqual((self.state / triage.LEDGER).read_bytes(), original_ledger)

    def test_nondeclared_targets_refused_before_materialization_or_import(self):
        self.scan()
        ledger = (self.state / triage.LEDGER).read_bytes()
        marker = self.root / "import-ran"
        app = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n" + DENIED
        for disposable in (None, False, 1, "true"):
            with self.subTest(disposable=disposable):
                head = self.commit({"app.py": app, "security-fixture.json": None if disposable is None
                                    else json.dumps({**self.fixture, "disposable": disposable})})
                with mock.patch.object(authz.tempfile, "TemporaryDirectory") as materialize:
                    with self.assertRaisesRegex(ValueError, "^security.authz_target_not_fixture$"):
                        self.scan(head)
                    materialize.assert_not_called()
                self.assertFalse(marker.exists())
                self.assertEqual((self.state / triage.LEDGER).read_bytes(), ledger)

    def test_requested_head_ignores_worktree_code_and_untracked_files(self):
        (self.repo / "security-fixture.json").unlink()
        (self.repo / "app.py").write_text("raise AssertionError('worktree ran')\n")
        (self.repo / "records.json").write_text('[{"owner": "alice"}]')
        (self.repo / "sitecustomize.py").write_text("raise AssertionError('untracked ran')\n")
        result = self.scan()
        self.assertTrue(result["blocked"])
        self.assertEqual(result["findings"][0]["revision"], self.head)

    def test_each_probe_runs_once_in_a_separate_python_subprocess(self):
        calls = self.root / "calls.jsonl"
        self.fixture["probes"] = [PROBE, {**PROBE, "id": "list", "kind": "data_access", "path": "/records"}]
        app = f"""import json
from pathlib import Path
calls = 0
def handle(principal, method, path):
    global calls
    calls += 1
    assert calls == 1
    with Path({str(calls)!r}).open('a') as stream:
        stream.write(json.dumps([principal, method, path]) + '\\n')
    return 206, [{{'owner': 'bob'}}]
"""
        head = self.commit({"app.py": app, "security-fixture.json": json.dumps(self.fixture)})
        result = self.scan(head)
        self.assertEqual(result["finding_count"], 2)
        self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()],
                         [[probe[key] for key in ("principal", "method", "path")]
                          for probe in self.fixture["probes"]])

    def test_denied_responses_do_not_report_foreign_records(self):
        head = self.commit({"app.py": "def handle(*args):\n    return 403, [{'owner': 'bob'}]\n"})
        self.assertEqual(self.scan(head)["status"], "clean")
        self.assertEqual(triage.history(self.state), {})

    def test_timeout_and_invalid_response_do_not_close_a_finding(self):
        [fingerprint] = self.scan()["blocking"]
        stalled = self.commit({"app.py": "def handle(*args):\n    while True: pass\n"})
        with self.assertRaises(subprocess.TimeoutExpired):
            self.scan(stalled, timeout=0.1)
        broken = self.commit({"app.py": "def handle(*args):\n    return 200, [{}]\n"})
        with self.assertRaises(subprocess.CalledProcessError):
            self.scan(broken)
        result = triage.retest(self.state, fingerprint, root=self.repo, head=broken)
        self.assertFalse(result["fixed"])
        self.assertEqual(triage.report(self.state)[0]["status"], "unknown")

    def test_invalid_declaration_never_runs_fixture_code(self):
        invalid = [dict(self.fixture, entry="app"), dict(self.fixture, probes=[]),
                   dict(self.fixture, probes=[dict(PROBE, kind="live")]),
                   dict(self.fixture, probes=[dict(PROBE, path="https://example.invalid")]),
                   dict(self.fixture, probes=[PROBE, PROBE])]
        for declaration in invalid:
            with self.subTest(declaration=declaration):
                head = self.commit({"security-fixture.json": json.dumps(declaration)})
                with mock.patch.object(authz, "_copy_tree") as copy:
                    with self.assertRaisesRegex(ValueError, "security.authz_fixture_invalid"):
                        self.scan(head)
                    copy.assert_not_called()
        self.assertEqual(triage.history(self.state), {})

    def test_combined_application_and_dependency_lifecycle(self):
        # Dependency imports stay inside functions: the socket-free fixture needs
        # no installed packages, while the real dependency scanner reads the tree.
        app = APP + """
def render_template(template):
    from insecure_lib.render import unsafe_render
    return unsafe_render(template)

def unused_example():
    from safe_lib.parser import parse
    return parse('constant example')
"""
        self.fixture["probes"][0]["kind"] = "data_access"
        vulnerable = self.commit({
            "security-fixture.json": json.dumps(self.fixture), "app.py": app,
            "requirements.txt": "insecure-lib==1.0.0\nsafe-lib==2.0.0\n",
            "package.json": json.dumps({"dependencies": {"leftpad-x": "1.2.3"}})})
        advisories = self.root / "advisories.json"
        advisories.write_text(json.dumps([REACHABLE, UNUSED, NO_IMPORTS]))

        def dependencies(head, when):
            return security.scan_dependencies(self.repo, head, advisories=advisories,
                                              state_dir=self.state, now=when, which=lambda tool: None)

        def reported(when):
            return {row["fingerprint"]: row for row in triage.report(self.state, now=when)}

        access = self.scan(vulnerable, now=NOW)
        [unauthorized] = access["findings"]
        authorization = unauthorized["fingerprint"]
        identity = json.dumps({key: PROBE[key] for key in authz.IDENTITY},
                              sort_keys=True, separators=(",", ":"))
        evidence = hashlib.sha256(identity.encode()).hexdigest()
        self.assertEqual((access["candidate"], access["blocking"]), (vulnerable, [authorization]))
        self.assertEqual(unauthorized["evidence"]["sha256"], evidence)
        initial = dependencies(vulnerable, NOW)
        by_rule = {finding["rule"]: finding for finding in initial["findings"]}
        reachable, disputed, excepted = (by_rule[rule]["fingerprint"] for rule in
                                        ("PYSEC-0001", "PYSEC-0002", "GHSA-aaaa-bbbb-cccc"))
        self.assertCountEqual(initial["blocking"], [reachable, disputed, excepted])
        self.assertEqual(by_rule["PYSEC-0001"]["reachability"]["status"], "reachable")
        self.assertEqual(by_rule["PYSEC-0002"]["reachability"]["status"], "reachable")
        history = triage.history(self.state)
        self.assertEqual(set(history), {authorization, reachable, disputed, excepted})
        for fingerprint, rows in history.items():
            [row] = rows
            self.assertEqual((row["status"], row["candidate"], row["at"]), ("unknown", vulnerable, NOW))
            self.assertEqual(row["scanner"], "authz" if fingerprint == authorization else "dependencies")
        self.assertEqual(history[authorization][0]["evidence_sha256"], evidence)
        self.assertNotIn("private record", (self.state / triage.LEDGER).read_text())

        dispute = triage.triage(
            self.state, disputed, "disputed", actor="fixture-owner", now=NOW + 1,
            evidence="app.py: unused_example has no callers; parse receives only a constant example")
        exception = security.record_exception(self.state, excepted, reason="temporary fixture exception",
                                              approver="fixture-owner", days=1, now=NOW + 1)
        held = dependencies(vulnerable, NOW + 2)
        self.assertEqual(held["blocking"], [reachable])
        self.assertEqual(reported(NOW + 2)[disputed]["status"], "disputed")

        # Neither a proposed repair nor a retest of the vulnerable head closes
        # either finding. Even a clean scan leaves closure to an explicit retest.
        repaired = self.commit({"app.py": app.replace(APP, DENIED),
                                "requirements.txt": "insecure-lib==1.0.1\nsafe-lib==2.0.0\n"})
        for fingerprint in (authorization, reachable):
            retained = triage.retest(self.state, fingerprint, root=self.repo, head=vulnerable, now=NOW + 3)
            self.assertEqual((retained["fixed"], retained["status"]), (False, "unknown"))
        self.assertEqual(dependencies(vulnerable, NOW + 3)["blocking"], [reachable])
        self.assertEqual(self.scan(vulnerable, now=NOW + 3)["blocking"], [authorization])
        self.assertEqual(self.scan(repaired, now=NOW + 4)["status"], "clean")
        self.assertEqual(dependencies(repaired, NOW + 4)["blocking"], [])
        before_retest = reported(NOW + 4)
        self.assertEqual([before_retest[fp]["status"] for fp in (authorization, reachable)],
                         ["unknown", "unknown"])
        for fingerprint, scanner in ((authorization, "authz"), (reachable, "dependencies")):
            fixed = triage.retest(self.state, fingerprint, root=self.repo, head=repaired, now=NOW + 5)
            self.assertEqual((fixed["status"], fixed["candidate"], fixed["scanner"]),
                             ("fixed", repaired, scanner))
        self.assertEqual(authz.failing_probe_hashes(self.repo, repaired, required_sha=evidence), set())

        # The same repaired candidate is nonblocking before expiry and blocks
        # again at the exact expiry, while the false positive remains visible.
        settled_history = triage.history(self.state)
        for when, blocking in ((exception["expires_at"] - 1, []),
                               (exception["expires_at"], [excepted])):
            result = dependencies(repaired, when)
            self.assertEqual((result["candidate"], result["blocking"], result["blocked"]),
                             (repaired, blocking, bool(blocking)))
            self.assertEqual(result["status"], "blocked" if blocking else "findings")
            findings = {finding["fingerprint"]: finding for finding in result["findings"]}
            self.assertEqual(set(findings), {disputed, excepted})
            self.assertEqual(findings[disputed]["disposition"], "disputed")
            self.assertEqual(findings[disputed]["dispute"],
                             {key: dispute[key] for key in ("actor", "evidence", "at")})
            self.assertEqual(findings[excepted]["disposition"], "open" if blocking else "excepted")
            self.assertEqual(reported(when)[disputed]["history"], 2)
            self.assertEqual(reported(when)[disputed]["status"], "disputed")
            self.assertEqual(triage.history(self.state), settled_history)
        self.assertEqual(security.load_exceptions(self.state), [exception])
        final = reported(NOW + 2 * DAY)
        self.assertEqual({fp: row["status"] for fp, row in final.items()},
                         {authorization: "fixed", reachable: "fixed", disputed: "disputed", excepted: "unknown"})
        for fingerprint in (authorization, reachable, disputed):
            self.assertEqual([row["status"] for row in settled_history[fingerprint]],
                             ["unknown", "disputed" if fingerprint == disputed else "fixed"])


if __name__ == "__main__":
    unittest.main()
