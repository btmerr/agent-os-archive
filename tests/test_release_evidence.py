"""Release evidence binds destination identity and a disposable rollback rehearsal."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import argparse
import errno
import io
import json
import os
from pathlib import Path
from subprocess import run as _run
import sys
import threading
import unittest
from unittest.mock import patch
import urllib.error

from agentos import audit_package, release_evidence as release
from tests.factories import NativeGraphCase
from tests.support import requires_ssh_keygen


def git(repo, *args):
    return _run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                capture_output=True, text=True, check=True).stdout.strip()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        status, body = self.server.responses.get(self.path, (503, b""))
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ReleaseEvidenceTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.state = self.configure_native_state(self.root / "state")
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        self.commits = []
        for n in range(3):
            (self.repo / "f.txt").write_text(f"{n}\n")
            git(self.repo, "add", ".")
            git(self.repo, "commit", "-qm", f"c{n}")
            self.commits.append(git(self.repo, "rev-parse", "HEAD"))
        self.base = "http://destination.test"
        self.responses = {"/ready": (200, b'{"ready": true}'),
                          "/version": (200, json.dumps({"commit": self.commits[2]}).encode()),
                          "/f.txt": (200, b"2\n"),
                          "/api/v1/feature": (200, b'{"items": [{"enabled": true}], "text": "released"}')}
        self.mission = self.graph.put_node("Mission", {"criterion_obligations": []}, {"creator": "test"})
        self.acceptance = self.accept()

    def accept(self, *, candidate=None, mission=None, kind="outcome.accepted", node_type="Event"):
        return self.graph.put_node(node_type, {
            "kind": kind, "actor": "fixture-owner", "at": "2026-11-07T12:00:00Z",
            "mission_id": (mission or self.mission).id,
            "binding": {"candidate_head": candidate or self.commits[1]}}, {"creator": "test"}).id

    def live_build(self, probes=None):
        self.live_probe = {"kind": "http", "method": "GET", "path": "/api/v1/feature",
                           "expect": {"status": 200, "body_contains": "released",
                                      "json_path": {"items.0.enabled": True}}}
        obligations = [{"criterion": f"feature {index}", "required_proof_type": "live", "probe": probe}
                       for index, probe in enumerate(probes if probes is not None else [self.live_probe])]
        obligations.append({"criterion": "local check", "required_proof_type": "test", "probe": None})
        self.mission = self.graph.put_node("Mission", {"criterion_obligations": obligations}, {"creator": "test"})
        self.acceptance = self.accept()

    def serve(self):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EACCES):
                self.skipTest("sandbox denies loopback sockets")
            raise
        server.responses = self.responses
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def opener(self, url, *, timeout):
        status, body = self.responses.get(url.removeprefix(self.base), (503, b""))
        if not 200 <= status < 300:
            raise urllib.error.HTTPError(url, status, "fixture failure", {}, None)
        response = io.BytesIO(body)
        response.status = status
        return response

    def profile(self, kind="http_version", **overrides):
        identity = ({"version_url": self.base + "/version", "commit_field": "commit"}
                    if kind == "http_version" else {"url": self.base + "/", "files": ["f.txt"]})
        return {"name": "fixture", "kind": kind, **identity,
                "probes": [{"url": self.base + "/ready", "expect": '"ready": true'}],
                "rollback": {"compensation": ["Restore external data from its separate backup."]}, **overrides}

    def record(self, **overrides):
        options = dict(accepted=self.commits[1], deployed=self.commits[2],
                       graph=self.graph, acceptance=self.acceptance,
                       probes=[(self.base + "/ready", '"ready": true')], rollback_to=self.commits[1],
                       opener=self.opener)
        options.update(overrides)
        return release.evidence(self.repo, **options)

    def test_a_deployment_that_descends_and_answers_its_probes_is_ok(self):
        record = self.record()
        self.assertTrue(record["ok"])
        self.assertTrue(record["descends_from_accepted"])
        self.assertEqual(record["probes"][0]["status"], 200)
        self.assertIn("does not restore external data", record["rollback"]["data"])
        self.assertEqual(record["schema"], "agentos.release-evidence.v3")
        self.assertEqual(set(record), {"schema", "recorded_at", "accepted_candidate", "deployed_commit",
                                      "descends_from_accepted", "probes", "owner_acceptance", "rollback", "ok"})
        self.assertIsNone(self.record(rollback_to=None)["rollback"])
        with self.assertRaisesRegex(ValueError, "--deployed is required"):
            self.record(deployed=None)

    def test_each_failure_is_reported_on_its_own(self):
        self.assertFalse(self.record(accepted=self.commits[2], deployed=self.commits[1])["descends_from_accepted"])
        failing = self.record(probes=[(self.base + "/broken", ""), (self.base + "/ready", "missing text")])
        self.assertEqual([(p["ok"], p.get("detail")) for p in failing["probes"]],
                         [(False, "unexpected status"), (False, "expected text missing")])
        self.assertFalse(self.record(acceptance="missing")["ok"])
        unreachable = release.probe("http://127.0.0.1:9/ready", timeout=1)
        self.assertEqual((unreachable["ok"], unreachable["status"]), (False, None))

    def test_acceptance_is_bound_to_the_resolved_candidate_and_records_its_owner(self):
        record = self.record(accepted=self.commits[1][:12])
        self.assertTrue(record["ok"])
        self.assertEqual(record["accepted_candidate"], self.commits[1])
        self.assertEqual(record["owner_acceptance"], {
            "ok": True, "node_id": self.acceptance, "accepted_by": "fixture-owner",
            "at": "2026-11-07T12:00:00Z", "candidate": self.commits[1], "mission_id": self.mission.id})

    def test_missing_wrong_kind_wrong_type_and_other_candidate_acceptances_fail(self):
        cases = [("missing", "missing"), (self.accept(kind="other"), "outcome.accepted"),
                 (self.accept(node_type="Receipt"), "Event"),
                 (self.accept(candidate=self.commits[0]), "candidate differs")]
        for node_id, reason in cases:
            with self.subTest(node_id=node_id):
                record = self.record(acceptance=node_id)
                self.assertFalse(record["ok"])
                self.assertFalse(record["owner_acceptance"]["ok"])
                self.assertIn(reason, record["owner_acceptance"]["reason"])

    def test_build_checks_decode_json_text_and_run_every_live_obligation(self):
        self.live_build()
        expected = self.live_probe
        self.live_build([expected, json.dumps(expected)])
        self.assertEqual([row["probe"] for row in release.build_checks(self.graph, self.mission.id)],
                         [expected, expected])
        record = self.record(base_url=self.base)
        self.assertTrue(record["ok"])
        rows = record["probes"][1:]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["url"] == self.base + expected["path"] and row["ok"] for row in rows))
        self.responses[expected["path"]] = (200, b'{"items": [{"enabled": false}], "text": "released"}')
        failed = self.record(base_url=self.base)
        self.assertFalse(failed["ok"])
        self.assertTrue(all(row["reason"] == "JSON path mismatch" for row in failed["probes"][1:]))

    def test_build_probe_status_body_json_and_fetch_failures(self):
        self.live_build()
        for payload, reason in [((503, b""), "503"), ((201, b"released"), "status"),
                                ((200, b"missing"), "text"), ((200, b"released"), "Expecting"),
                                ((200, b'{"text":"released"}'), "JSON path"),
                                ((200, b'{"text":"released","items":[{"enabled":1}]}'), "JSON path")]:
            with self.subTest(payload=payload):
                self.responses[self.live_probe["path"]] = payload
                record = self.record(base_url=self.base)
                self.assertFalse(record["ok"])
                self.assertIn(reason, record["probes"][-1]["reason"])
                self.assertEqual(record["probes"][-1]["status"], payload[0])
        with patch.object(self, "opener", side_effect=urllib.error.URLError("offline")):
            failed = self.record(base_url=self.base)["probes"][-1]
        self.assertFalse(failed["ok"])
        self.assertIn("offline", failed["reason"])

    def test_build_probes_honor_success_status_other_than_200(self):
        self.live_build()
        probe = {**self.live_probe, "expect": {"status": 201, "body_contains": "created"}}
        self.live_build([probe])
        self.responses[probe["path"]] = (201, b"created")
        self.assertTrue(self.record(base_url=self.base)["ok"])

    def test_invalid_build_probes_fail_without_losing_cli_or_destination_probes(self):
        invalid = [None, "not JSON", "[]", {"kind": "http", "method": "POST", "path": "/api/x", "expect": {}},
                   {"kind": "http", "method": "GET", "path": "https://other.test/api/x", "expect": {}}]
        self.live_build(invalid)
        record = self.record(destination=self.profile())
        self.assertFalse(record["ok"])
        self.assertEqual(len(record["probes"]), len(invalid) + 2)
        self.assertTrue(all(row["ok"] for row in record["probes"][:2]))
        self.assertTrue(all(not row["ok"] and row["reason"] for row in record["probes"][2:]))

    def test_missing_or_invalid_base_url_is_a_failed_build_row(self):
        self.live_build()
        for base_url in (None, "", "file:///tmp/fixture", "http://[broken"):
            with self.subTest(base_url=base_url):
                record = self.record(base_url=base_url)
                self.assertFalse(record["ok"])
                self.assertTrue(record["probes"][0]["ok"])
                self.assertFalse(record["probes"][-1]["ok"])
                self.assertTrue(record["probes"][-1]["reason"])

    def test_base_url_defaults_to_destination_origin_and_can_be_overridden(self):
        self.live_build()
        for kind in ("http_version", "static_files"):
            with self.subTest(kind=kind):
                record = self.record(destination=self.profile(kind))
                self.assertTrue(record["ok"])
                self.assertEqual(record["probes"][-1]["url"], self.base + self.live_probe["path"])
        self.responses["/nested/version"] = self.responses["/version"]
        record = self.record(destination=self.profile(version_url=self.base + "/nested/version?ref=main"),
                             opener=lambda url, **kw: self.opener(url.split("?", 1)[0], **kw))
        self.assertTrue(record["ok"])
        self.assertEqual(record["probes"][-1]["url"], self.base + self.live_probe["path"])
        override = self.record(destination=self.profile(), base_url=self.base + "/missing")
        self.assertFalse(override["ok"])
        self.assertEqual(override["probes"][-1]["url"], self.base + "/missing" + self.live_probe["path"])

    def test_acceptance_without_a_build_cannot_hide_checks(self):
        self.graph.put_node("Event", {"kind": "outcome.accepted", "mission_id": "absent",
                            "binding": {"candidate_head": self.commits[1]}}, {"creator": "test"}, node_id="orphan")
        record = self.record(acceptance="orphan", base_url=self.base)
        self.assertFalse(record["ok"])
        self.assertIn("Build is missing", record["probes"][-1]["reason"])

    def test_qualification_is_offline_and_rejects_malformed_profiles(self):
        with patch.object(release, "_fetch", side_effect=AssertionError("qualification used network")):
            for kind in ("http_version", "static_files"):
                self.assertEqual(release.validate_destination(self.profile(kind))["kind"], kind)
        invalid = [None, [], self.profile(name=""), self.profile(kind="kubernetes"),
                   self.profile(rollback={}), self.profile(rollback={"compensation": "manual"}),
                   self.profile(probes=[{}]), self.profile(commit_field=""), self.profile(version_url="file:///tmp/x"),
                   self.profile(rollback={"compensation": [], "rehearsal": "echo ok"}),
                   self.profile(rollback={"compensation": [], "rehearsal": []})]
        invalid += [self.profile("static_files", files=[name]) for name in ("../f.txt", "a/b", "..", "x?y")]
        invalid += [self.profile("static_files", url=self.base), self.profile("static_files", files=[])]
        for profile in invalid:
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                release.validate_destination(profile)

    def test_http_identity_is_observed_and_cross_checked(self):
        profile = self.profile()
        observed = self.record(destination=profile, deployed=None)
        self.assertTrue(observed["ok"])
        self.assertEqual(observed["deployed_commit"], self.commits[2])
        self.assertEqual(observed["identity"]["observed_commit"], self.commits[2])
        mismatch = self.record(destination=profile, deployed=self.commits[1])
        self.assertFalse(mismatch["ok"])
        self.assertEqual(mismatch["deployed_commit"], self.commits[2])
        self.assertIn("identity differs", mismatch["identity"]["reason"])
        self.responses["/version"] = (200, b'{"commit": "unavailable-commit"}')
        invalid = self.record(destination=profile)
        self.assertFalse(invalid["ok"])
        self.assertIn("identity commit does not resolve", invalid["identity"]["reason"])

    def test_http_identity_fetch_and_payload_failures_are_recorded(self):
        for payload in ((503, b""), (200, b"invalid json"), (200, b"{}"), (200, b'{"commit": null}')):
            with self.subTest(payload=payload):
                self.responses["/version"] = payload
                record = self.record(destination=self.profile())
                self.assertFalse(record["ok"])
                self.assertIn("identity:", record["identity"]["reason"])

    def test_static_assets_are_compared_at_the_deployed_commit(self):
        profile = self.profile("static_files")
        matched = self.record(destination=profile)
        self.assertTrue(matched["ok"])
        asset = matched["identity"]["files"][0]
        self.assertEqual(asset["expected_sha256"], asset["observed_sha256"])
        self.assertTrue(self.record(destination=profile, deployed=None, accepted=self.commits[2],
                                    acceptance=self.accept(candidate=self.commits[2]))["ok"])
        for payload in ((200, b"tampered"), (503, b"")):
            with self.subTest(payload=payload):
                self.responses["/f.txt"] = payload
                record = self.record(destination=profile)
                self.assertFalse(record["ok"])
                self.assertIn("f.txt", record["identity"]["reason"])
        missing = self.record(destination=self.profile("static_files", files=["absent.txt"]))
        self.assertFalse(missing["ok"])
        self.assertIn("absent.txt", missing["identity"]["reason"])

    def test_rehearsal_runs_at_rollback_commit_and_always_cleans_up(self):
        witness = self.root / "witness.json"
        script = ("import json,pathlib,subprocess; "
                  f"pathlib.Path({str(witness)!r}).write_text(json.dumps([str(pathlib.Path.cwd()), "
                  "subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(), "
                  "pathlib.Path('f.txt').read_text()])); pathlib.Path('untracked').touch()")
        before = git(self.repo, "worktree", "list", "--porcelain")
        for code in (0, 7):
            argv = [sys.executable, "-c", script + f"; raise SystemExit({code})"]
            profile = self.profile(rollback={"compensation": ["Manual data restore."], "rehearsal": argv})
            record = self.record(destination=profile)
            self.assertEqual(record["rehearsal"]["exit_code"], code)
            self.assertEqual(record["ok"], code == 0)
            directory, commit, content = json.loads(witness.read_text())
            self.assertEqual((commit, content), (self.commits[1], "1\n"))
            self.assertFalse(Path(directory).exists())
            self.assertEqual(git(self.repo, "worktree", "list", "--porcelain"), before)
            self.assertEqual(record["rollback"]["compensation"], ["Manual data restore."])
            self.assertIn("does not restore external data", record["rollback"]["data"])

    def test_rehearsal_timeout_missing_target_and_spawn_failure(self):
        before = git(self.repo, "worktree", "list", "--porcelain")
        cases = [(self.commits[1], [sys.executable, "-c", "import time; time.sleep(10)"], "TimeoutExpired"),
                 (None, [sys.executable], "identity commit is missing"),
                 ("unknown-commit", [sys.executable], "does not resolve"),
                 (self.commits[1], [str(self.root / "missing-program")], "FileNotFoundError")]
        for target, argv, reason in cases:
            with self.subTest(reason=reason):
                result = release.rehearse(self.repo, target, argv, timeout=0.05)
                self.assertFalse(result["ok"])
                self.assertIsNone(result["exit_code"])
                self.assertIn(reason, result["reason"])
                self.assertEqual(git(self.repo, "worktree", "list", "--porcelain"), before)
        profile = self.profile(rollback={"compensation": [], "rehearsal": [sys.executable]})
        self.assertFalse(self.record(destination=profile, rollback_to=None)["ok"])

    def command(self, *args):
        return _run([sys.executable, "-m", "agentos", "release", *args], capture_output=True, text=True,
                    env={**os.environ, "AGENTOS_STATE_ROOT": str(self.state)}, timeout=60)

    def test_qualify_cli_accepts_only_qualified_profiles(self):
        path = self.root / "destination.json"
        for profile, expected in ((self.profile(), True), (self.profile("static_files"), True),
                                  (self.profile(kind="cloud"), False), (self.profile(rollback={}), False)):
            path.write_text(json.dumps(profile))
            result = self.command("qualify", "--destination", str(path))
            self.assertEqual(result.returncode, 0 if expected else 1, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["qualified"], expected)
            self.assertTrue(payload["reason"])
        path.write_text("not JSON")
        self.assertEqual(self.command("qualify", "--destination", str(path)).returncode, 1)

    @requires_ssh_keygen
    def test_evidence_cli_uses_acceptance_and_rejects_missing_deployed(self):
        args = ["evidence", "--repo", str(self.repo), "--accepted", self.commits[1],
                "--acceptance", self.acceptance, "--out", str(self.root / "cli-evidence")]
        missing = self.command(*args)
        self.assertEqual(missing.returncode, 1, missing.stderr)
        self.assertIn("--deployed", json.loads(missing.stdout)["reason"])
        result = self.command(*args, "--deployed", self.commits[2])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(json.loads(result.stdout)["ok"])

    @requires_ssh_keygen
    def test_cli_live_checks_and_signing_with_socket_free_responses(self):
        self.live_build()
        parser = argparse.ArgumentParser()
        release.add_cli(parser.add_subparsers())
        out_dir = self.root / "socket-free-cli"
        args = parser.parse_args(["release", "evidence", "--repo", str(self.repo),
                                  "--accepted", self.commits[1][:12], "--deployed", self.commits[2],
                                  "--acceptance", self.acceptance, "--base-url", self.base,
                                  "--probe", self.base + "/ready|ready", "--out", str(out_dir)])
        evidence = release.evidence
        from agentos.storage.runtime import open_graph
        with patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(self.state)}), \
                patch.object(release, "evidence", side_effect=lambda *a, **kw: evidence(*a, **kw, opener=self.opener)), \
                patch("agentos.storage.runtime.open_graph", wraps=open_graph) as opened:
            status = release.cli(args, out=io.StringIO())
        self.assertEqual(status, 0)
        self.assertEqual(opened.call_args.args[0], self.state)
        record = json.loads((out_dir / "release-evidence.json").read_text())
        self.assertTrue(record["ok"])
        self.assertEqual(record["schema"], "agentos.release-evidence.v3")
        self.assertEqual(record["owner_acceptance"]["node_id"], self.acceptance)
        self.assertEqual(len(record["probes"]), 2)
        self.assertTrue(audit_package.verify(out_dir, audit_package.public_key(self.state))["integrity"]["ok"])

    @requires_ssh_keygen
    def test_loopback_destination_and_evidence_cli(self):
        self.live_build()
        self.serve()
        path = self.root / "destination.json"
        path.write_text(json.dumps(self.profile()))
        out = self.root / "destination-evidence"
        result = self.command("evidence", "--destination", str(path), "--repo", str(self.repo),
                              "--accepted", self.commits[1][:12], "--acceptance", self.acceptance,
                              "--probe", self.base + "/ready|ready", "--out", str(out))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record = json.loads((out / "release-evidence.json").read_text())
        self.assertEqual(record["deployed_commit"], self.commits[2])
        self.assertTrue(record["ok"])
        self.assertEqual(record["schema"], "agentos.release-evidence.v3")
        self.assertEqual(record["owner_acceptance"], release.owner_acceptance(self.graph, self.acceptance, self.commits[1]))
        self.assertEqual(len(record["probes"]), 3)
        self.assertEqual(record["probes"][-1]["url"], self.base + "/api/v1/feature")
        self.assertTrue(audit_package.verify(out, audit_package.public_key(self.state))["integrity"]["ok"])
        static = self.record(destination=self.profile("static_files"), opener=release.urllib.request.urlopen)
        self.assertTrue(static["ok"])

    @requires_ssh_keygen
    def test_the_record_is_signed_and_verifies_offline(self):
        out = self.root / "evidence"
        release.write_signed(self.record(), out, state_dir=self.state)
        report = audit_package.verify(out, audit_package.public_key(self.state))
        self.assertTrue(report["integrity"]["ok"])
        self.assertTrue(json.loads((out / "release-evidence.json").read_text())["ok"])


if __name__ == "__main__":
    unittest.main()
