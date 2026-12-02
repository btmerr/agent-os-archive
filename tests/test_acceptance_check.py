"""Policy-bound publishing and protection, using only fixture provider responses."""

import argparse
import contextlib
import copy
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agentos import acceptance_check as check
from tools import acceptance_check_proof as proof

SLUG = "acme/app"
HEAD = "a" * 40
BASE = "b" * 40
DIGEST = "1234567890abcdef" * 4
EVIDENCE = "https://core.example/evidence/acceptance"
CLASSIC = f"repos/{SLUG}/branches/main/protection"
RULES = f"repos/{SLUG}/rules/branches/main"
LATEST = f"repos/{SLUG}/commits/{HEAD}/statuses"
ENFORCED = {"required_status_checks": {"contexts": [check.CONTEXT], "strict": True,
                                      "checks": [{"context": check.CONTEXT, "app_id": 123}]},
            "enforce_admins": {"enabled": True}, "allow_force_pushes": {"enabled": False}}
RULESET = {"type": "required_status_checks", "parameters": {
    "strict_required_status_checks_policy": True,
    "required_status_checks": [{"context": check.CONTEXT, "integration_id": 123}]}}
FAULTS = [(FileNotFoundError("secret"), "gh_missing"),
          (subprocess.TimeoutExpired("gh", 60), "gh_timeout"),
          (OSError("secret"), "gh_unavailable"),
          ((1, "secret"), "gh_failed"), ((0, "invalid JSON"), "gh_invalid_response"),
          ((0, ["malformed row"]), "gh_invalid_response")]


class FakeGitHub:
    def __init__(self, responses=None):
        self.responses, self.calls = responses or {}, []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv[1:])
        assert kwargs == dict(capture_output=True, text=True, timeout=60, check=False)
        response = self.responses.get("POST" if argv[2] == "-X" else argv[2], (0, []))
        if isinstance(response, Exception):
            raise response
        code, body = response
        return SimpleNamespace(returncode=code, stdout=body if isinstance(body, str) else json.dumps(body))

    @property
    def posted(self):
        return [call for call in self.calls if call[:3] == ["api", "-X", "POST"]]


class StatusTest(unittest.TestCase):
    def test_four_categories_and_policy_digest(self):
        cases = {"accepted_checks_passed": ("success", "accepted"), "failed": ("failure", "failed"),
                 "unverified": ("failure", "failed"), "no_checks": ("error", "unsupported"),
                 "stale": ("pending", "pending"), "not_imported": ("pending", "pending"),
                 "verifier_unavailable": ("pending", "pending"), "unknown": ("error", "unsupported"),
                 None: ("error", "unsupported")}
        for verdict, (state, category) in cases.items():
            with self.subTest(verdict=verdict):
                payload = check.status_payload({"state": verdict, "policy_digest": DIGEST})
                self.assertEqual(payload["state"], state)
                self.assertTrue(payload["description"].startswith(category))
                self.assertIn(DIGEST[:12], payload["description"])
        payload = check.status_payload({"verdict": "accepted_checks_passed", "policy_digest": "sha256:" + DIGEST},
                                       target_url=EVIDENCE)
        self.assertEqual(payload["target_url"], EVIDENCE)
        self.assertIn(DIGEST[:12], payload["description"])

    def test_only_https_evidence_is_linked_and_missing_evidence_cannot_pass(self):
        for url in (None, "", "http://core/evidence", "file:///secret", "javascript:alert(1)",
                    "https:///missing-host", "https://user:secret@core/evidence", "https://core/\nbad"):
            with self.subTest(url=url):
                payload = check.status_payload({"state": "accepted_checks_passed"}, target_url=url)
                self.assertNotIn("target_url", payload)
                result = check.publish(SLUG, HEAD, {**payload, "target_url": url}, post=True, runner=FakeGitHub())
                self.assertNotEqual(result["payload"]["state"], "success")
                self.assertNotIn("target_url", result["payload"])

    def test_dry_run_post_and_three_field_deduplication(self):
        payload = check.status_payload({"state": "failed"}, target_url=EVIDENCE)
        github = FakeGitHub()
        self.assertFalse(check.publish(SLUG, HEAD, payload, runner=github)["posted"])
        self.assertEqual(github.posted, [])
        self.assertTrue(check.publish(SLUG, HEAD, payload, post=True, runner=github)["posted"])
        self.assertIn(f"target_url={EVIDENCE}", github.posted[0])
        self.assertIn(f"repos/{SLUG}/statuses/{HEAD}", github.posted[0])
        for key, replacement in ((None, None), ("state", "pending"), ("description", "old"),
                                 ("target_url", "https://core.example/old"), ("target_url", None)):
            with self.subTest(key=key, replacement=replacement):
                previous = {**payload, **({key: replacement} if key else {})}
                github = FakeGitHub({LATEST: (0, [previous])})
                result = check.publish(SLUG, HEAD, payload, post=True, runner=github)
                self.assertEqual(result["posted"], key is not None)
                self.assertEqual(bool(github.posted), key is not None)
                if key is None:
                    self.assertEqual(result["reason"], "duplicate")

    def test_provider_read_failures_are_named_and_nonpassing(self):
        payload = check.status_payload({"state": "accepted_checks_passed"}, target_url=EVIDENCE)
        for fault, reason in FAULTS:
            with self.subTest(reason=reason, fault=fault):
                github = FakeGitHub({LATEST: fault})
                result = check.publish(SLUG, HEAD, payload, post=True, runner=github)
                self.assertEqual(result["reason"], reason)
                self.assertFalse(result["posted"])
                self.assertEqual(result["payload"]["state"], "pending")
                self.assertEqual(github.posted, [])
                self.assertNotIn("secret", json.dumps(result))

    def test_provider_post_failures_are_named_and_nonpassing(self):
        payload = check.status_payload({"state": "accepted_checks_passed"}, target_url=EVIDENCE)
        for fault, reason in FAULTS[:4]:
            with self.subTest(reason=reason):
                github = FakeGitHub({"POST": fault})
                result = check.publish(SLUG, HEAD, payload, post=True, runner=github)
                self.assertEqual(result["reason"], reason)
                self.assertFalse(result["posted"])
                self.assertEqual(result["payload"]["state"], "pending")


class PublishCliTest(unittest.TestCase):
    def arguments(self, **changes):
        parser = argparse.ArgumentParser()
        check.add_cli(parser.add_subparsers())
        options = dict(repository=SLUG, repo="/fixture", head=HEAD, base=BASE,
                       policy="/owner/policy.json", policy_digest=DIGEST, evidence_url=EVIDENCE)
        options.update(changes)
        argv = ["acceptance-check", "publish", "--post"]
        for key, value in options.items():
            if value is not None:
                argv.extend(["--" + key.replace("_", "-"), value])
        return parser.parse_args(argv)

    def run_cli(self, args, verifier):
        github, out = FakeGitHub(), io.StringIO()
        publish = check.publish
        with patch("agentos.external_candidate.status", side_effect=verifier) as status, patch.object(
                check, "publish", side_effect=lambda *a, **kw: publish(*a, **kw, runner=github)):
            self.assertEqual(check.cli(args, out), 0)
        return json.loads(out.getvalue()), github, status

    @staticmethod
    def verifier(repo, head, *, state_dir, policy, policy_digest, base):
        state = "accepted_checks_passed"
        if head != HEAD or base != BASE or policy_digest != DIGEST or policy != "/owner/policy.json":
            state = "stale"
        if not policy or not policy_digest:
            state = "unverified"
        return dict(state=state, head_commit=head, base_commit=base, policy_digest=policy_digest)

    def test_cli_forwards_all_bindings_and_posts_on_the_requested_head(self):
        result, github, status = self.run_cli(self.arguments(), self.verifier)
        self.assertEqual(result["payload"]["state"], "success")
        self.assertIn(f"target_url={EVIDENCE}", github.posted[0])
        self.assertEqual(status.call_args.args, ("/fixture", HEAD))
        self.assertEqual({k: v for k, v in status.call_args.kwargs.items() if k != "state_dir"},
                         dict(policy="/owner/policy.json", policy_digest=DIGEST, base=BASE))

    def test_changed_or_missing_bindings_never_publish_success(self):
        cases = [dict(head="c" * 40), dict(base="d" * 40), dict(policy_digest="f" * 64),
                 dict(policy="/owner/other.json"), dict(policy=None), dict(policy_digest=None)]
        for changes in cases:
            with self.subTest(changes=changes):
                result, github, _ = self.run_cli(self.arguments(**changes), self.verifier)
                self.assertNotEqual(result["payload"]["state"], "success")
                self.assertIn(f"repos/{SLUG}/statuses/{changes.get('head', HEAD)}", github.posted[0])
                self.assertNotIn("state=success", github.posted[0])

    def test_missing_policy_is_fail_closed_even_if_verifier_claims_accepted(self):
        result, _, _ = self.run_cli(self.arguments(policy=None), lambda *a, **kw: {
            "state": "accepted_checks_passed", "head_commit": HEAD})
        self.assertEqual(result["payload"]["state"], "failure")
        self.assertEqual(result["verdict"]["reason"], "policy_required")

    def test_verifier_failure_publishes_pending_with_a_named_reason(self):
        for failure in (RuntimeError("secret"), subprocess.TimeoutExpired("verifier", 60)):
            with self.subTest(failure=failure):
                result, github, _ = self.run_cli(self.arguments(), failure)
                self.assertTrue(result["posted"])
                self.assertEqual(result["payload"]["state"], "pending")
                self.assertEqual(result["verdict"]["reason"], "verifier_unavailable")
                self.assertIn("state=pending", github.posted[0])
                self.assertNotIn("secret", json.dumps(result))


class ProtectionTest(unittest.TestCase):
    def report(self, classic=ENFORCED, rules=None):
        github = FakeGitHub({CLASSIC: (0, classic), RULES: (0, rules or [])})
        return check.protection(SLUG, "main", runner=github), github

    def test_required_enforced_classic_context_with_observable_rules_blocks(self):
        report, github = self.report()
        self.assertTrue(report["blocks_release"])
        self.assertEqual(report["gaps"], [])
        self.assertEqual(github.calls, [["api", CLASSIC], ["api", RULES]])
        self.assertIn("Administration: read (classic protection)", report["token_permissions"])
        self.assertIn("Contents: read (effective branch rules)", report["token_permissions"])
        self.assertEqual(report["token"], "<redacted>")

    def test_contexts_without_checks_still_count_but_have_an_unpinned_source(self):
        classic = copy.deepcopy(ENFORCED)
        classic["required_status_checks"].pop("checks")
        report, _ = self.report(classic)
        self.assertTrue(report["required"])
        self.assertFalse(report["blocks_release"])
        self.assertTrue(any("status_source_unpinned" in gap for gap in report["gaps"]))

    def test_ruleset_required_context_counts_but_bypass_actors_are_unobserved(self):
        for classic in ({}, ENFORCED):
            with self.subTest(classic=classic):
                report, _ = self.report(classic, [RULESET])
                self.assertTrue(report["required"])
                self.assertTrue(report["ruleset_required"])
                self.assertFalse(report["blocks_release"])
                self.assertIn("ruleset_bypass_actors_unobserved", " ".join(report["gaps"]))

    def test_all_classic_gaps_are_named(self):
        classic = {"required_status_checks": {"contexts": ["ci"]},
                   "allow_force_pushes": {"enabled": True}, "required_pull_request_reviews": {
                       "bypass_pull_request_allowances": {"users": [{"login": "exempt"}]}}}
        report, _ = self.report(classic)
        self.assertFalse(report["blocks_release"])
        for gap in ("acceptance_not_required", "admins_not_enforced", "force_pushes_allowed",
                    "base_not_strict", "pull_request_bypass_actors"):
            self.assertIn(gap, " ".join(report["gaps"]))
        self.assertIn("Direct pushes by exempt actors", report["note"])

    def test_provider_failures_on_either_endpoint_never_claim_blocking(self):
        for endpoint in (CLASSIC, RULES):
            for fault, reason in FAULTS:
                with self.subTest(endpoint=endpoint, reason=reason):
                    github = FakeGitHub({CLASSIC: (0, ENFORCED), RULES: (0, []), endpoint: fault})
                    report = check.protection(SLUG, "main", runner=github)
                    self.assertFalse(report["blocks_release"])
                    self.assertIn(reason, " ".join(report["gaps"]))
                    self.assertNotIn("secret", json.dumps(report))

    def test_branch_names_are_encoded_as_one_path_segment(self):
        github = FakeGitHub()
        check.protection(SLUG, "release/v1", runner=github)
        self.assertTrue(all("release%2Fv1" in call[1] for call in github.calls))

    def test_protection_cli_is_successful_offline_without_claiming_blocking(self):
        out = io.StringIO()
        github = FakeGitHub({CLASSIC: FileNotFoundError(), RULES: FileNotFoundError()})
        protection = check.protection
        args = SimpleNamespace(acceptance_action="protection", repository=SLUG, branch="main")
        with patch.object(check, "protection", side_effect=lambda *a: protection(*a, runner=github)):
            self.assertEqual(check.cli(args, out), 0)
        report = json.loads(out.getvalue())
        self.assertFalse(report["blocks_release"])
        self.assertIn("gh_missing", " ".join(report["gaps"]))


REPLAY = Path(__file__).resolve().parent / "fixtures" / "acceptance_check_proof_replay.json"
THROWAWAY = "acme/agentos-throwaway"


class ProofToolTest(unittest.TestCase):
    """tools/acceptance_check_proof.py: guards, post, exact read-back and record."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.fixture = json.loads(REPLAY.read_text(encoding="utf-8"))

    def argv(self, replay=True, **changes):
        options = {"repository": THROWAWAY, "confirm_throwaway": THROWAWAY, "head": HEAD,
                   "evidence_url": EVIDENCE, **changes}
        if replay:
            path = self.root / f"replay-{len(list(self.root.iterdir()))}.json"
            path.write_text(json.dumps(self.fixture), encoding="utf-8")
            options.setdefault("replay", str(path))
        return [part for key, value in options.items() if value is not None
                for part in ("--" + key.replace("_", "-"), value)]

    def run_tool(self, argv, runner=None):
        out, err = io.StringIO(), io.StringIO()
        offline = FakeGitHub({"POST": RuntimeError("the network is not used")})
        with contextlib.redirect_stderr(err), patch("subprocess.run", side_effect=AssertionError("network")):
            code = proof.main(argv, runner=runner or offline, out=out)
        return code, (json.loads(out.getvalue()) if out.getvalue() else None), err.getvalue(), offline

    def readback(self, rows):
        self.fixture["exchanges"][-1]["stdout"] = rows

    def live_record(self, **changes):
        return {"repository": THROWAWAY, "commit": HEAD, "context": check.CONTEXT,
                "status_id": 123, "status_url": f"https://api.github.com/repos/{THROWAWAY}/statuses/{HEAD}",
                "evidence_url": EVIDENCE, "source": "github", "result": "matched", "posted": True,
                **changes}

    def check_record(self, path):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), patch(
                "subprocess.run", side_effect=AssertionError("gh must not run")) as blocked:
            code = proof.main(["--check-record", str(path)], runner=blocked, out=out)
            blocked.assert_not_called()
        return code, (json.loads(out.getvalue()) if out.getvalue() else None), err.getvalue()

    def test_check_record_accepts_live_matched_record_and_prints_retained_fields(self):
        path = self.root / "record.json"
        for commit in (HEAD, HEAD.upper()):
            with self.subTest(commit=commit):
                record = self.live_record(commit=commit,
                                          status_url=f"https://api.github.com/repos/{THROWAWAY}/statuses/{commit}")
                path.write_text(json.dumps(record), encoding="utf-8")
                code, retained, err = self.check_record(path)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(retained, {key: record[key] for key in (
                    "repository", "commit", "context", "status_id", "status_url", "evidence_url", "result")})

    def test_check_record_refuses_each_invalid_field_without_gh(self):
        cases = [("source", "replay"), ("result", "mismatch"), ("posted", False), ("posted", 1),
                 ("commit", "abc"), ("commit", "g" * 40), ("commit", 123),
                 ("context", "ci/tests"), ("status_id", "123"), ("status_id", True),
                 ("status_id", 1.5), ("evidence_url", "http://core.example/evidence"),
                 ("evidence_url", "https:///evidence"), ("evidence_url", "https://user:secret@core.example/e"),
                 ("evidence_url", 123), ("repository", "../invalid"),
                 ("status_url", f"https://api.github.com/repos/{THROWAWAY}/statuses/{BASE}"),
                 ("status_url", f"https://api.github.com/repos/acme/other/statuses/{HEAD}"),
                 ("status_url", f"https://api.github.com/repos/{THROWAWAY}/statuses/{HEAD}?extra=1")]
        path = self.root / "record.json"
        for key, value in cases + [(key, None) for key in self.live_record()]:
            with self.subTest(key=key, value=value):
                record = self.live_record(**{key: value})
                if value is None:
                    del record[key]
                path.write_text(json.dumps(record), encoding="utf-8")
                code, retained, err = self.check_record(path)
                self.assertEqual((code, retained), (1, None))
                self.assertIn(key, err)

    def test_check_record_refuses_non_object_json(self):
        path = self.root / "record.json"
        for value in ([], None, "record", 123):
            with self.subTest(value=value):
                path.write_text(json.dumps(value), encoding="utf-8")
                code, retained, err = self.check_record(path)
                self.assertEqual((code, retained), (1, None))
                self.assertIn("record must be a JSON object", err)

    def test_check_record_reports_unreadable_or_non_json_file(self):
        path = self.root / "record.json"
        for content in (None, b"not JSON", b"\xff"):
            with self.subTest(content=content):
                if content is not None:
                    path.write_bytes(content)
                code, retained, err = self.check_record(path)
                self.assertEqual((code, retained), (2, None))
                self.assertIn("record_read_failed", err)
        with patch.object(Path, "read_text", side_effect=PermissionError("unreadable")):
            code, retained, err = self.check_record(path)
        self.assertEqual((code, retained), (2, None))
        self.assertIn("record_read_failed", err)

    def test_replay_fixture_posts_and_matches_offline(self):
        code, record, _, offline = self.run_tool(["--replay", str(REPLAY), *self.argv(replay=False)])
        self.assertEqual(code, 0)
        self.assertEqual(offline.calls, [])
        posted = self.fixture["exchanges"][3]["stdout"]
        self.assertEqual({key: record[key] for key in ("repository", "commit", "context", "posted_state",
                                                       "status_id", "status_url", "evidence_url",
                                                       "source", "result")},
                         {"repository": THROWAWAY, "commit": HEAD, "context": "agentos/acceptance",
                          "posted_state": "success", "status_id": posted["id"], "status_url": posted["url"],
                          "evidence_url": EVIDENCE, "source": "replay", "result": "matched"})
        self.assertTrue(record["posted"])
        self.assertFalse(record["protection"]["blocks_release"])
        self.assertEqual(record["token"], "<redacted>")

    def test_guards_refuse_before_any_gh_call_or_verification(self):
        cases = [dict(confirm_throwaway=None), dict(confirm_throwaway="acme/production"),
                 dict(repository="acme/production"), dict(repository="../x", confirm_throwaway="../x"),
                 dict(head="abc123"), dict(head="g" * 40), dict(head=HEAD.upper()), dict(head=HEAD + "a"),
                 dict(evidence_url="http://core.example/evidence"), dict(evidence_url="file:///evidence"),
                 dict(evidence_url="https://user:secret@core.example/e"), dict(evidence_url="")]
        for changes in cases:
            for replay in (True, False):
                with self.subTest(changes=changes, replay=replay), patch.object(
                        check, "_candidate_verdict") as verdict:
                    github = FakeGitHub()
                    code, record, err, _ = self.run_tool(self.argv(replay=replay, **changes), github)
                    self.assertNotEqual(code, 0)
                    self.assertIsNone(record)
                    self.assertIn("refused", err)
                    self.assertEqual(github.calls, [])
                    verdict.assert_not_called()

    def test_only_the_newest_acceptance_status_with_all_three_fields_matches(self):
        posted = self.fixture["exchanges"][3]["stdout"]
        older = self.fixture["exchanges"][2]["stdout"][0]
        cases = {"state": {**posted, "state": "failure"}, "description": {**posted, "description": "other"},
                 "target_url": {**posted, "target_url": "https://core.example/other"},
                 "no_target_url": {key: value for key, value in posted.items() if key != "target_url"}}
        for label, newest in cases.items():
            with self.subTest(label=label):
                self.readback([newest, posted, older])
                code, record, _, _ = self.run_tool(self.argv())
                self.assertEqual((code, record["result"]), (1, "mismatch"))
        for label, rows in (("absent", [{**posted, "context": "ci/tests"}]), ("empty", [])):
            with self.subTest(label=label):
                self.readback(rows)
                code, record, _, _ = self.run_tool(self.argv())
                self.assertEqual((code, record["result"], record["status_id"]), (1, "mismatch", None))

    def test_read_back_judges_the_newest_acceptance_row_whatever_order_rows_arrive_in(self):
        posted = self.fixture["exchanges"][3]["stdout"]
        conflicting = {**posted, "id": posted["id"] + 1, "state": "failure", "created_at": "2026-11-09T12:00:09Z"}
        with self.subTest(label="older matching served before newer conflicting"):
            self.readback([posted, conflicting])
            code, record, _, _ = self.run_tool(self.argv())
            self.assertEqual((code, record["result"], record["status_id"]), (1, "mismatch", conflicting["id"]))
        with self.subTest(label="older conflicting served before newer matching"):
            stale = {**conflicting, "id": posted["id"] - 1, "created_at": "2026-11-09T11:59:30Z"}
            self.readback([stale, posted])
            code, record, _, _ = self.run_tool(self.argv())
            self.assertEqual((code, record["result"], record["status_id"]), (0, "matched", posted["id"]))
        with self.subTest(label="rows without created_at or id rank below dated rows"):
            self.readback([{key: value for key, value in conflicting.items() if key != "created_at"},
                           {key: value for key, value in conflicting.items() if key != "id"}, posted])
            code, record, _, _ = self.run_tool(self.argv())
            self.assertEqual((code, record["result"]), (0, "matched"))

    def test_equal_created_at_is_decided_by_the_higher_id(self):
        posted = self.fixture["exchanges"][3]["stdout"]
        for label, other_id, expected in (("higher id conflicts", posted["id"] + 1, (1, "mismatch")),
                                          ("lower id conflicts", posted["id"] - 1, (0, "matched"))):
            other = {**posted, "id": other_id, "description": "other"}
            for rows in ([posted, other], [other, posted]):
                with self.subTest(label=label, first=rows[0]["id"]):
                    self.readback(rows)
                    code, record, _, _ = self.run_tool(self.argv())
                    self.assertEqual((code, record["result"]), expected)

    def test_provider_failures_name_the_gh_reason_without_leaking_bodies(self):
        for index, label in ((2, "statuses before post"), (3, "post"), (4, "read-back")):
            with self.subTest(label=label):
                self.fixture = json.loads(REPLAY.read_text(encoding="utf-8"))
                self.fixture["exchanges"][index].update(returncode=1, stdout="token secret")
                code, record, err, _ = self.run_tool(self.argv())
                self.assertEqual((code, record["result"]), (1, "gh_failed"))
                self.assertEqual(record["posted"], index == 4)
                self.assertNotIn("secret", json.dumps(record) + err)
        with self.subTest(label="unexpected call"):
            self.fixture = json.loads(REPLAY.read_text(encoding="utf-8"))
            code, record, _, _ = self.run_tool(self.argv(head="b" * 40))
            self.assertNotEqual(code, 0)
            self.assertNotEqual(record["result"], "matched")

    def test_identical_existing_status_is_not_a_proof_of_this_post(self):
        self.fixture["exchanges"][2]["stdout"] = [self.fixture["exchanges"][3]["stdout"]]
        code, record, _, _ = self.run_tool(self.argv())
        self.assertEqual((code, record["result"], record["posted"]), (1, "duplicate", False))

    def test_out_writes_the_record_and_refuses_an_existing_file(self):
        target = self.root / "record.json"
        code, record, _, _ = self.run_tool(self.argv(out=str(target)))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), record)
        before = target.read_bytes()
        github = FakeGitHub()
        code, record, err, _ = self.run_tool(self.argv(replay=False, out=str(target)), github)
        self.assertEqual((code, record), (2, None))
        self.assertIn("--out already exists", err)
        self.assertEqual((github.calls, target.read_bytes()), ([], before))

    def test_live_runs_use_the_candidate_verifier_and_report_github_as_source(self):
        github = proof.Replay(self.fixture["exchanges"])
        with patch.object(check, "_candidate_verdict", return_value=self.fixture["verdict"]) as verdict:
            code, record, _, _ = self.run_tool(self.argv(replay=False, repo="/fixture"), github)
        self.assertEqual((code, record["source"], record["result"]), (0, "github", "matched"))
        self.assertEqual((verdict.call_args.args[0].repo, verdict.call_args.args[0].head), ("/fixture", HEAD))
        posts = [call for call in github.calls if call[:3] == ["api", "-X", "POST"]]
        self.assertEqual(posts, [self.fixture["exchanges"][3]["argv"]])

    def test_unavailable_verifier_posts_pending_and_never_success(self):
        github = FakeGitHub()
        with patch("agentos.external_candidate.status", side_effect=RuntimeError("secret")):
            code, record, _, _ = self.run_tool(self.argv(replay=False), github)
        self.assertEqual((record["verdict_state"], record["posted_state"]), ("verifier_unavailable", "pending"))
        self.assertIn("state=pending", github.posted[0])
        self.assertEqual((code, record["result"]), (1, "mismatch"))
        self.assertNotIn("secret", json.dumps(record))


if __name__ == "__main__":
    unittest.main()
