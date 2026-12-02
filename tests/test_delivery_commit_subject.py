"""Delivered squash-commit subjects never truncate mid-sentence, and the
squash-commit body always carries the full mission goal plus the PR URL.
A delivered PR body also carries an in-toto attestation whose digest the
squash commit names in trailers, and attestation failures never block."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agentos import merge_attestation
from agentos.runner.deliver import (
    DeliveryError, GitHubDraftRemote, PullRequestRecord, derive_commit_subject,
)
from tests.factories import NativeGraphCase


class DeriveCommitSubjectTest(unittest.TestCase):
    def test_short_goal_is_sentence_cased_with_prefix_and_no_truncation(self):
        subject = derive_commit_subject("fix the flaky retry loop")
        self.assertEqual(subject, "agentos: Fix the flaky retry loop")

    def test_long_goal_is_capped_at_72_chars_and_cut_only_on_word_boundary(self):
        goal = (
            "implement a delivery pipeline change so squash commit subjects "
            "never trail off mid word again for every future pull request "
            "regardless of how long the original mission goal happens to be"
        )
        subject = derive_commit_subject(goal)
        self.assertLessEqual(len(subject), 72)
        self.assertTrue(subject.startswith("agentos: "))
        tail = subject[len("agentos: "):]
        self.assertFalse(tail.endswith(" "))
        sentence_cased = goal[0].upper() + goal[1:]
        self.assertTrue(sentence_cased.startswith(tail))
        boundary_index = len(tail)
        if boundary_index < len(sentence_cased):
            self.assertEqual(
                sentence_cased[boundary_index], " ",
                "truncation must land on a word boundary, never mid-word")

    def test_limit_is_hard_including_prefix(self):
        goal = "x" * 200
        subject = derive_commit_subject(goal)
        self.assertEqual(len(subject), 72)


class PrBodyCarriesFullGoalTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.service = self.make_service(oracle_transports={}, engines={})

    def test_pr_body_contains_the_complete_untruncated_goal(self):
        long_goal = (
            "a mission goal that runs on for a very long time, well past "
            "the old hard one hundred character title cut, so that any "
            "renewed truncation would be immediately obvious in the diff "
            "of this test's assertion against the rendered pull request body"
        )
        self.assertGreater(len(long_goal), 100)
        run = self.graph.put_node("Run", {}, {"creator": "test"})
        payload = {
            "goal": long_goal, "outcome": "the retry loop no longer flakes",
            "engine": "codex", "success_criteria": [], "verification_commands": [],
        }
        body = self.service._pr_body(
            "mission-x", payload, run, head="d" * 40, fast_path=True)
        self.assertIn(long_goal, body)


class MergeExactHeadSubjectBodyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.remote = GitHubDraftRemote(Path(self.tmp.name))
        self.record = PullRequestRecord(
            number=9, url="https://github.com/o/r/pull/9", repository="o/r",
            base_branch="main", head_branch="mission", head_commit="a" * 40,
            is_draft=True)
        self.observation = {
            "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
            "headRefOid": self.record.head_commit, "state": "OPEN",
            "title": "agentos: Ship the thing", "body": "full mission body text",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_primary_gh_pr_merge_argv_carries_explicit_subject_and_body(self):
        merged_view = {"state": "MERGED", "mergeCommit": {"oid": "b" * 40}}
        with patch.object(
                self.remote, "_gh_json",
                side_effect=[self.observation, merged_view]), patch.object(
                    self.remote, "_gh", return_value="") as gh:
            result = self.remote.merge_exact_head(self.record)
        self.assertTrue(result["merged"])
        argv = gh.call_args.args[0]
        self.assertEqual(argv[0:2], ["pr", "merge"])
        self.assertIn("--subject", argv)
        self.assertEqual(
            argv[argv.index("--subject") + 1], "agentos: Ship the thing")
        self.assertIn("--body", argv)
        body_arg = argv[argv.index("--body") + 1]
        self.assertIn("full mission body text", body_arg)
        self.assertIn(self.record.url, body_arg)

    def test_rest_quota_fallback_payload_carries_explicit_subject_and_body(self):
        calls = []

        def gh(args):
            calls.append(args)
            if args[:2] == ["pr", "merge"]:
                raise DeliveryError(
                    "gh.command_failed", {"stderr": "API rate limit exceeded"})
            return json.dumps({"merged": True, "sha": "c" * 40})

        with patch.object(
                self.remote, "_gh_json", return_value=self.observation), \
                patch.object(self.remote, "_gh", side_effect=gh):
            result = self.remote.merge_exact_head(self.record)
        self.assertTrue(result["merged"])
        rest = next(call for call in calls if call[:3] == ["api", "-X", "PUT"])
        self.assertIn("subject=agentos: Ship the thing", rest)
        self.assertIn(
            f"body=full mission body text\n\n{self.record.url}", rest)

    def test_missing_observed_title_and_body_never_crash_the_merge(self):
        bare = {
            "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
            "headRefOid": self.record.head_commit, "state": "OPEN",
        }
        merged_view = {"state": "MERGED", "mergeCommit": {"oid": "b" * 40}}
        with patch.object(
                self.remote, "_gh_json", side_effect=[bare, merged_view]), \
                patch.object(self.remote, "_gh", return_value="") as gh:
            result = self.remote.merge_exact_head(self.record)
        self.assertTrue(result["merged"])
        argv = gh.call_args.args[0]
        self.assertEqual(argv[argv.index("--subject") + 1], "")
        self.assertEqual(argv[argv.index("--body") + 1], self.record.url)



HEAD = "d" * 40
BASE = "e" * 40
PR_URL = "https://github.com/o/r/pull/9"


class AttestationFixture(NativeGraphCase):
    """One approved, reviewed mission recorded in a real graph."""

    def setUp(self):
        super().setUp()
        self.service = self.make_service(oracle_transports={}, engines={})
        self.payload = {
            "goal": "attest the delivery", "outcome": "statement attached",
            "engine": "codex", "model": "requested-model",
            "success_criteria": ["it attests"],
            "verification_commands": [["python3", "-m", "unittest"]],
            "repository": {"slug": "o/r", "base_branch": "main",
                           "base_commit": BASE},
        }
        put = self.graph.put_node
        self.mission = put("Mission", dict(self.payload), {"creator": "test"})
        decision = put("Decision", {
            "options": ["approve", "revise"], "mission_digest": "sha256:x",
        }, {"creator": "test"})
        self.graph.put_edge(decision.id, self.mission.id, "decides")
        self.answer = put("Answer", {"choice": "approve", "approver": "owner"},
                          {"creator": "owner"})
        self.graph.put_edge(self.answer.id, decision.id, "answers")
        template = {"id": "executor.mission", "version": 3,
                    "digest": "sha256:" + "1" * 64}
        self.run = put("Run", {
            "engine": "codex", "effective_model": "launched-model",
            "prompt": "SECRET PROMPT TEXT",
            "prompt_ref": {"template": template,
                           "prompt_digest": "sha256:" + "2" * 64,
                           "prompt_chars": 18},
        }, {"creator": "agentos"})
        self.graph.put_edge(self.mission.id, self.run.id, "executed_as")
        self.evidence = put("Evidence", {
            "kind": "verification", "stdout": "SECRET COMMAND OUTPUT"},
            {"creator": "agentos"})
        ledger = put("Evidence", {"schema": "executor-decision-ledger.v1"},
                     {"creator": "agentos"})
        for node in (self.evidence, ledger):
            self.graph.put_edge(self.run.id, node.id, "produced")
        review_template = {"id": "review.gate", "version": 2,
                           "digest": "sha256:" + "3" * 64}
        self.review = put("Review", {
            "approve": True, "outcome": "approved",
            "manifest": {"diff": "SECRET DIFF"},
            "prompt_ref": {"template": review_template,
                           "prompt_digest": "sha256:" + "4" * 64},
        }, {"creator": "overseer"})
        checkpoint = put("Review", {"approve": False, "checkpoint": True},
                         {"creator": "overseer"})
        for node in (self.review, checkpoint):
            self.graph.put_edge(self.run.id, node.id, "reviewed_by")

    def today_body(self, *, fast_path=False):
        with patch.object(merge_attestation, "pr_section", return_value=""):
            return self.service._pr_body(
                self.mission.id, self.payload, self.run, head=HEAD,
                fast_path=fast_path)

    def merge_argv(self, observed_body):
        """(gh pr merge body, REST fallback body) for one observed PR body."""
        remote = GitHubDraftRemote(Path(self.tmp.name))
        record = PullRequestRecord(
            number=9, url=PR_URL, repository="o/r", base_branch="main",
            head_branch="mission", head_commit=HEAD, is_draft=True)
        observation = {
            "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
            "headRefOid": HEAD, "state": "OPEN", "title": "agentos: Attest",
            "body": observed_body,
        }
        calls = []

        def gh(args):
            calls.append(args)
            if args[:2] == ["pr", "merge"]:
                raise DeliveryError(
                    "gh.command_failed", {"stderr": "API rate limit exceeded"})
            return json.dumps({"merged": True, "sha": "c" * 40})

        with patch.object(remote, "_gh_json", return_value=observation), \
                patch.object(remote, "_gh", side_effect=gh):
            self.assertTrue(remote.merge_exact_head(record)["merged"])
        primary = next(call for call in calls if call[:2] == ["pr", "merge"])
        rest = next(call for call in calls if call[:3] == ["api", "-X", "PUT"])
        body_field = next(item for item in rest if item.startswith("body="))
        return primary[primary.index("--body") + 1], body_field[len("body="):]


class PrBodyAttestationTest(AttestationFixture):
    def test_pr_body_ends_with_one_statement_covering_the_graph_facts(self):
        body = self.service._pr_body(
            self.mission.id, self.payload, self.run, head=HEAD)
        today = self.today_body()
        self.assertTrue(body.startswith(today + "\n\n"))
        section = body[len(today):]
        self.assertEqual(section.count("```json"), 1)
        self.assertTrue(body.endswith("```"))
        statement, digest = merge_attestation.parse_section(body)
        self.assertEqual(statement["_type"], "https://in-toto.io/Statement/v1")
        self.assertEqual(statement["subject"],
                         [{"name": "o/r", "digest": {"gitCommit": HEAD}}])
        predicate = statement["predicate"]
        from agentos.claims import engine_claim
        from agentos.mission import mission_digest
        self.assertEqual(predicate["mission_id"], self.mission.id)
        self.assertEqual(predicate["spec_digest"], mission_digest(self.payload))
        self.assertEqual((predicate["base_commit"], predicate["head_commit"]),
                         (BASE, HEAD))
        self.assertEqual((predicate["engine"], predicate["model"]),
                         ("codex", "launched-model"))
        self.assertEqual(
            [(ref["role"], ref["id"], ref["version"]) for ref in predicate["prompt_templates"]],
            [("executor", "executor.mission", 3), ("review", "review.gate", 2)])
        self.assertEqual(predicate["containment"], engine_claim("codex"))
        self.assertEqual(predicate["workflow"], "reviewed")
        self.assertEqual(predicate["verification_evidence"], [self.evidence.id])
        self.assertEqual(predicate["reviews"], [
            {"id": self.review.id, "approve": True, "outcome": "approved"}])
        self.assertEqual(predicate["approval"]["answer_id"], self.answer.id)
        self.assertEqual(predicate["approval"]["principal"], "owner")
        self.assertIn(f"Statement digest: `sha256:{digest}`", section)

    def test_statement_digest_is_stable_and_parses_back_exactly(self):
        first = merge_attestation.build_statement(
            self.graph, self.mission.id, self.payload, self.run, HEAD)
        second = merge_attestation.build_statement(
            self.graph, self.mission.id, self.payload, self.run, HEAD)
        from agentos.audit_package import _canonical, _digest
        self.assertEqual(_canonical(first), _canonical(second))
        digest = _digest(_canonical(first))
        self.assertEqual(merge_attestation.statement_digest(second), digest)
        section = merge_attestation.render_section(first)
        self.assertEqual(merge_attestation.parse_section("body" + section),
                         (first, digest))

    def test_statement_holds_refs_only(self):
        body = self.service._pr_body(
            self.mission.id, self.payload, self.run, head=HEAD)
        for secret in ("SECRET PROMPT TEXT", "SECRET COMMAND OUTPUT", "SECRET DIFF"):
            self.assertNotIn(secret, body)

    def test_fast_path_records_workflow_with_no_verification_or_reviews(self):
        body = self.service._pr_body(
            self.mission.id, self.payload, self.run, head=HEAD, fast_path=True)
        predicate = merge_attestation.parse_section(body)[0]["predicate"]
        self.assertEqual(predicate["workflow"], "fast_path")
        self.assertEqual(predicate["verification_evidence"], [])
        self.assertEqual(predicate["reviews"], [])
        self.assertEqual([ref["role"] for ref in predicate["prompt_templates"]],
                         ["executor"])


class SquashTrailerTest(AttestationFixture):
    def test_merge_sends_trailers_after_the_url_on_both_paths(self):
        body = self.service._pr_body(
            self.mission.id, self.payload, self.run, head=HEAD)
        digest = merge_attestation.parse_section(body)[1]
        expected = (
            f"{body}\n\n{PR_URL}\n\n"
            "Assisted-by: codex:launched-model\n"
            f"Agent-OS-Mission: {self.mission.id}\n"
            f"Agent-OS-Attestation: sha256:{digest}")
        self.assertEqual(self.merge_argv(body), (expected, expected))

    def test_missing_or_mismatched_section_sends_todays_body(self):
        attested = self.service._pr_body(
            self.mission.id, self.payload, self.run, head=HEAD)
        digest = merge_attestation.parse_section(attested)[1]
        tampered = attested.replace('"approve": true', '"approve": false')
        self.assertNotEqual(tampered, attested)
        malformed = attested.replace("```json\n{", "```json\n{{")
        for observed in (self.today_body(), tampered, malformed,
                         attested.replace(digest, "0" * 64)):
            with self.subTest(observed=observed[-80:]):
                today = f"{observed}\n\n{PR_URL}"
                self.assertEqual(self.merge_argv(observed), (today, today))
        self.assertEqual(merge_attestation.squash_body("", PR_URL), PR_URL)


class AttestationFailOpenTest(AttestationFixture):
    def test_build_failure_keeps_todays_body_logs_once_and_merges_plainly(self):
        today = self.today_body()
        with patch.object(merge_attestation, "build_statement",
                          side_effect=RuntimeError("graph unreadable")), \
                self.assertLogs("agentos.merge_attestation", "WARNING") as logs:
            body = self.service._pr_body(
                self.mission.id, self.payload, self.run, head=HEAD)
        self.assertEqual(body, today)
        self.assertTrue(body.endswith(
            "merge remains an exact-head human decision."))
        self.assertNotIn(merge_attestation.SECTION_HEADING, body)
        self.assertEqual(len(logs.output), 1)
        self.assertIn(self.mission.id, logs.output[0])
        self.assertIn("merge_attestation.build_failed", logs.output[0])
        self.assertIn("RuntimeError", logs.output[0])
        plain = f"{today}\n\n{PR_URL}"
        self.assertEqual(self.merge_argv(body), (plain, plain))

    def test_renderer_failure_also_keeps_todays_body(self):
        today = self.today_body(fast_path=True)
        with patch.object(merge_attestation, "render_section",
                          side_effect=ValueError("render")), \
                self.assertLogs("agentos.merge_attestation", "WARNING") as logs:
            body = self.service._pr_body(
                self.mission.id, self.payload, self.run, head=HEAD,
                fast_path=True)
        self.assertEqual(body, today)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("ValueError", logs.output[0])


if __name__ == "__main__":
    unittest.main()
