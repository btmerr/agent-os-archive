"""Drift beside the diff: drift classes, spotlight ordering, surfaces.

Fixture diffs are literal unified-diff text so every drift class is proved
without a repository; one test observes a real git repository end to end,
and the web tests execute the cockpit's renderers under node.
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from agentos import review_drift
from agentos.overseer import gate
from agentos.manifest import generate_manifest

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "agentos/web/app.js").read_text()


def _diff(path: str, added: list[str], removed: list[str] = (), *, new=False,
          deleted=False) -> str:
    old = "/dev/null" if new else f"a/{path}"
    newp = "/dev/null" if deleted else f"b/{path}"
    body = "".join(f"-{line}\n" for line in removed) + "".join(f"+{line}\n" for line in added)
    return (f"diff --git a/{path} b/{path}\n--- {old}\n+++ {newp}\n"
            f"@@ -1,{len(removed)} +1,{len(added)} @@\n{body}")


MISSION = {
    "goal": "Add a drift record",
    "outcome": "agentos/review_drift.py computes drift",
    "included_scope": [],
    "writable_paths": ["agentos/review_drift.py", "tests/test_review_drift.py"],
    "success_criteria": [
        "agentos/review_drift.py exposes compute() returning a schema-versioned record",
        "tests/test_review_drift.py covers the spotlight ordering",
        "The reviewer prompt includes the drift addendum via prompt_addendum",
        "Everything feels fine",
    ],
}


class DriftClassTests(unittest.TestCase):
    def test_addressed_criteria_and_prose_only_criteria(self):
        diff = (_diff("agentos/review_drift.py", ["def compute(mission):", "    return {}"], new=True)
                + _diff("tests/test_review_drift.py", ["def test_spotlight_order():", "    pass"], new=True))
        record = review_drift.compute(MISSION, diff, guarded_paths=[])
        self.assertEqual(record["schema"], review_drift.SCHEMA)
        self.assertEqual(record["status"], "computed")
        drift = record["drift"]
        self.assertEqual([row["index"] for row in drift["criteria_unaddressed"]], [2])
        self.assertIn("prompt_addendum", drift["criteria_unaddressed"][0]["identifiers"])
        self.assertEqual([row["index"] for row in drift["criteria_unassessable"]], [3])
        self.assertEqual(drift["counts"]["criteria_unaddressed"], 1)
        self.assertEqual(drift["top"][0][:28], "criterion 3 not addressed: T")

    def test_identifier_in_added_lines_addresses_a_criterion(self):
        diff = _diff("agentos/overseer.py", ["    prompt += prompt_addendum(record)"])
        mission = dict(MISSION, writable_paths=["agentos/overseer.py"],
                       success_criteria=[MISSION["success_criteria"][2]])
        drift = review_drift.compute(mission, diff, guarded_paths=[])["drift"]
        self.assertEqual(drift["criteria_unaddressed"], [])

    def test_unrequested_changes_outside_envelope_and_unreferenced(self):
        diff = (_diff("agentos/review_drift.py", ["x = 1"], new=True)
                + _diff("agentos/service.py", ["y = 2"])
                + _diff("tests/test_review_drift.py", ["import os"], new=True))
        mission = dict(MISSION, writable_paths=["agentos/", "tests/test_review_drift.py"])
        drift = review_drift.compute(mission, diff, guarded_paths=[])["drift"]
        kinds = {row["path"]: row["kind"] for row in drift["unrequested_changes"]}
        self.assertEqual(kinds, {"agentos/service.py": "unreferenced"})
        drift = review_drift.compute(MISSION, diff, guarded_paths=[])["drift"]
        kinds = {row["path"]: row["kind"] for row in drift["unrequested_changes"]}
        self.assertEqual(kinds, {"agentos/service.py": "outside_envelope"})
        self.assertEqual(drift["counts"]["unrequested_changes"], 1)
        self.assertEqual(drift["unrequested_changes"][0]["hunks"], 1)

    def test_glob_writable_paths_cover_matching_files(self):
        diff = _diff("agentos/web/app.js", ["const x = 1;"])
        mission = dict(MISSION, writable_paths=["agentos/web/*"], success_criteria=[],
                       outcome="the cockpit renders drift")
        drift = review_drift.compute(mission, diff, guarded_paths=[])["drift"]
        self.assertEqual(drift["unrequested_changes"], [])

    def test_transcript_no_changes_claim_against_a_real_diff(self):
        diff = _diff("agentos/review_drift.py", ["x = 1"], new=True)
        record = review_drift.compute(
            MISSION, diff, guarded_paths=[],
            executor_decision_ledger={"completion_kind": "no_changes"})
        rows = record["drift"]["transcript"]
        self.assertEqual([row["kind"] for row in rows], ["no_changes_claimed"])
        self.assertEqual(record["drift"]["transcript_source"], "executor_decision_ledger")
        empty = review_drift.compute(
            MISSION, "", guarded_paths=[],
            executor_decision_ledger={"completion_kind": "changed"})
        self.assertEqual([row["kind"] for row in empty["drift"]["transcript"]],
                         ["changes_claimed"])

    def test_transcript_final_summary_paths_versus_diff(self):
        diff = (_diff("agentos/review_drift.py", ["x = 1"], new=True)
                + _diff("agentos/service.py", ["y = 2"]))
        record = review_drift.compute(
            MISSION, diff, guarded_paths=[],
            final_message="I changed agentos/review_drift.py and docs/MCP.md; "
                          "see https://example.com/owner/repo/pull/7 for the PR.")
        rows = {row["kind"]: row for row in record["drift"]["transcript"]}
        self.assertEqual(rows["claimed_not_changed"]["path"], "docs/MCP.md")
        self.assertEqual(rows["changed_not_claimed"]["paths"], ["agentos/service.py"])
        self.assertNotIn("owner/repo/pull/7", json.dumps(rows))
        self.assertEqual(record["drift"]["transcript_source"], "executor_final_message")
        self.assertEqual(record["drift"]["counts"]["transcript_mismatch"], 2)

    def test_no_transcript_sources_is_reported_not_counted(self):
        record = review_drift.compute(MISSION, _diff("a.py", ["x"]), guarded_paths=[])
        self.assertEqual(record["drift"]["transcript_source"], "unavailable")
        self.assertEqual(record["drift"]["counts"]["transcript_mismatch"], 0)


class VerificationTestDriftTests(unittest.TestCase):
    def setUp(self):
        self.mission = dict(MISSION, verification_commands=[
            ["python3", "-m", "unittest", "tests.test_widget", "-v"]])

    def compute(self, added=(), removed=(), **kwargs):
        return review_drift.compute(
            self.mission, _diff("tests/test_widget.py", added, removed, **kwargs),
            guarded_paths=[])

    def test_removed_assertion_is_the_first_drift_item(self):
        record = self.compute(removed=["    self.assertEqual(actual, expected)"])
        drift = record["drift"]
        self.assertEqual(drift["counts"]["verification_test_edited"], 1)
        self.assertEqual(drift["verification_test_edited"], [{
            "path": "tests/test_widget.py", "deleted": False,
            "lines_added": 0, "lines_removed": 1,
            "removed_assertions": ["self.assertEqual(actual, expected)"], "added_skips": [],
        }])
        self.assertTrue(drift["top"][0].startswith(
            "verification test edited: tests/test_widget.py"))
        self.assertIn("1 removed assertions/skips", drift["top"][0])
        self.assertTrue(drift["top"][1].startswith("criterion"))
        without_commands = review_drift.compute(
            MISSION, _diff("tests/test_widget.py", [], ["    self.assertEqual(actual, expected)"]),
            guarded_paths=[])
        self.assertEqual(record["spotlight"], without_commands["spotlight"])

    def test_only_adding_a_test_and_deleting_the_module_are_recorded(self):
        added = self.compute(["    def test_new(self):", "        self.assertTrue(True)"])
        row = added["drift"]["verification_test_edited"][0]
        self.assertEqual(row["removed_assertions"], [])
        self.assertEqual((row["deleted"], row["lines_added"], row["lines_removed"]),
                         (False, 2, 0))
        deleted = self.compute(removed=["    self.assertEqual(1, 1)"], deleted=True)
        row = deleted["drift"]["verification_test_edited"][0]
        self.assertEqual(row["path"], "tests/test_widget.py")
        self.assertIs(row["deleted"], True)
        self.assertEqual((row["lines_added"], row["lines_removed"]), (0, 1))
        self.assertIn("(deleted)", deleted["drift"]["top"][0])

    def test_assertion_and_skip_evidence(self):
        removed = ["    assert actual == expected", "    self.assertRaises(ValueError, run)",
                   "    @unittest.skipUnless(enabled, 'off')", "    @unittest.expectedFailure",
                   "    result = run()"]
        added = ["    @unittest.skip('pending')", "    @unittest.expectedFailure",
                 "    @pytest.mark.skipif(disabled, reason='off')", "    self.assertTrue(True)"]
        row = self.compute(added, removed)["drift"]["verification_test_edited"][0]
        self.assertEqual(row["removed_assertions"], [line.strip() for line in removed[:4]])
        self.assertEqual(row["added_skips"], [line.strip() for line in added[:3]])

    def test_unexecuted_modules_and_non_python_files_are_not_flagged(self):
        diff = (_diff("tests/test_other.py", [], ["assert False"])
                + _diff("tests/test_widget.txt", ["@unittest.skip('pending')"]))
        for commands in (self.mission["verification_commands"], [],
                         [["echo", "tests.test_other"]]):
            with self.subTest(commands=commands):
                drift = review_drift.compute(
                    dict(MISSION, verification_commands=commands), diff, guarded_paths=[])["drift"]
                self.assertEqual(drift["verification_test_edited"], [])
                self.assertEqual(drift["counts"]["verification_test_edited"], 0)

    def test_runner_matching_uses_spec_gate_selection(self):
        diff = _diff("tests/test_widget.py", ["pass"])
        for command in (["python3", "-m", "pytest", "tests/test_widget.py::test_new"],
                        ["python3", "tests/test_widget.py"],
                        ["python3", "-m", "unittest", "discover"]):
            with self.subTest(command=command):
                record = review_drift.compute(dict(MISSION, verification_commands=[command]), diff)
                self.assertEqual(record["drift"]["counts"]["verification_test_edited"], 1)

    def test_scanned_lines_and_evidence_are_bounded_per_file(self):
        lines = ["    assert value, '" + "x" * 400 + "'"] * (review_drift.MAX_SCANNED_LINES + 1)
        diff = (_diff("tests/test_widget.py", lines, lines)
                + _diff("tests/test_other.py", ["next added"], ["next removed"]))
        files = review_drift.parse_unified_diff(diff)
        for key in ("added_lines", "removed_lines"):
            self.assertEqual(len(files[0][key]), review_drift.MAX_SCANNED_LINES)
            self.assertEqual(len(files[1][key]), 1)
        row = review_drift.compute(self.mission, diff)["drift"]["verification_test_edited"][0]
        self.assertEqual(row["lines_removed"], len(lines))
        self.assertEqual(len(row["removed_assertions"]), review_drift.MAX_TEST_EVIDENCE_LINES)
        self.assertTrue(all(len(line) == review_drift.MAX_TEST_EVIDENCE_LENGTH
                            for line in row["removed_assertions"]))
        skips = ["    @unittest.skip('" + "x" * 400 + "')"] * len(lines)
        row = self.compute(skips)["drift"]["verification_test_edited"][0]
        self.assertEqual(len(row["added_skips"]), review_drift.MAX_TEST_EVIDENCE_LINES)
        self.assertTrue(all(len(line) == review_drift.MAX_TEST_EVIDENCE_LENGTH
                            for line in row["added_skips"]))

    def test_prompt_lists_all_verification_rows_before_other_drift_and_spotlight(self):
        count = review_drift.TOP_N + 1
        diff = "".join(_diff(f"tests/test_widget_{i}.py", ["@unittest.skip('pending')"],
                             ["self.assertTrue(value)"]) for i in range(count))
        mission = dict(MISSION, verification_commands=[["python3", "-m", "unittest", "discover"]])
        record = review_drift.compute(mission, diff, guarded_paths=[])
        self.assertTrue(all(item.startswith("verification test edited:")
                            for item in record["drift"]["top"]))
        text = review_drift.prompt_addendum(record)
        self.assertTrue(text.splitlines()[2].startswith(f"verification tests edited: {count};"))
        self.assertEqual(text.count("- verification test edited:"), count)
        self.assertIn("removed assertion/skip: self.assertTrue(value)", text)
        self.assertIn("added skip: @unittest.skip('pending')", text)
        self.assertLess(text.index(f"tests/test_widget_{count - 1}.py"), text.index("Spotlight ("))
        single = review_drift.prompt_addendum(self.compute(removed=["assert False"]))
        self.assertLess(single.index("verification test edited:"), single.index("- criterion"))


class SpotlightTests(unittest.TestCase):
    def test_ordering_and_reasons(self):
        diff = (_diff("agentos/review_drift.py", ["x = 1"], new=True)
                + _diff("agentos/policy.py", ["token = os.environ['API_KEY']",
                                              "subprocess.run(['sh'], shell=True)"])
                + _diff("README.md", ["hello"] * 300)
                + _diff("tests/test_review_drift.py", ["from agentos import review_drift",
                                                       "def test_spotlight_order(): pass"], new=True)
                + _diff("old.txt", [], ["gone"], deleted=True))
        record = review_drift.compute(
            MISSION, diff, guarded_paths=["agentos/policy.py", "agentos/web/*"],
            base_commit="b" * 40, head_commit="h" * 40, manifest_digest="sha256:x")
        files = record["spotlight"]["files"]
        self.assertEqual(record["spotlight"]["top"][0], "agentos/policy.py")
        self.assertEqual([row["path"] for row in files][:2],
                         ["agentos/policy.py", "README.md"])
        policy = files[0]
        self.assertTrue(policy["guarded"])
        self.assertEqual(policy["security"], ["credentials", "subprocess"])
        self.assertIn("guarded path", policy["reason"])
        self.assertIn("adds credentials/subprocess code", policy["reasons"])
        self.assertEqual(policy["test_coverage"], "no changed test names it")
        by_path = {row["path"]: row for row in files}
        self.assertEqual(by_path["agentos/review_drift.py"]["test_coverage"],
                         "a changed test names it")
        self.assertEqual(by_path["agentos/review_drift.py"]["criteria"], [0])
        self.assertEqual(by_path["tests/test_review_drift.py"]["tests_added"], 1)
        self.assertEqual(by_path["old.txt"]["kind"], "deleted")
        self.assertIn("deleted", by_path["old.txt"]["reasons"])
        self.assertEqual(by_path["README.md"]["lines_added"], 300)
        self.assertEqual(record["lines_added"], 305)
        self.assertEqual(record["head_commit"], "h" * 40)
        self.assertEqual(sorted(files, key=lambda row: (-row["score"], row["path"])), files)

    def test_scores_are_deterministic_and_links_point_at_first_changed_line(self):
        diff = ("diff --git a/pkg/mod.py b/pkg/mod.py\n--- a/pkg/mod.py\n+++ b/pkg/mod.py\n"
                "@@ -10,3 +10,4 @@\n context\n context\n+added\n context\n")
        first = review_drift.compute(MISSION, diff, guarded_paths=[])
        second = review_drift.compute(MISSION, diff, guarded_paths=[])
        self.assertEqual(first, second)
        row = first["spotlight"]["files"][0]
        self.assertEqual(row["first_line"], 12)
        self.assertEqual(row["local"], "pkg/mod.py:12")
        self.assertEqual(row["anchor"], review_drift.github_anchor("pkg/mod.py", 12))
        self.assertRegex(row["anchor"], r"^diff-[0-9a-f]{64}R12$")

    def test_default_guarded_paths_include_policy_and_instruction_files(self):
        guarded = review_drift.default_guarded_paths()
        self.assertIn("agentos/policy.py", guarded)
        self.assertIn("AGENTS.md", guarded)
        self.assertIn("agentos/governance*", guarded)


class SurfaceTests(unittest.TestCase):
    def _record(self):
        diff = (_diff("agentos/policy.py", ["password = 'x'"])
                + _diff("agentos/review_drift.py", ["x = 1"], new=True))
        return review_drift.compute(MISSION, diff, guarded_paths=["agentos/policy.py"])

    def test_card_summary_is_bounded_and_carries_links(self):
        summary = review_drift.card_summary(self._record())
        self.assertEqual(summary["schema"], review_drift.SCHEMA)
        self.assertEqual(summary["counts"]["unrequested_changes"], 1)
        self.assertEqual(summary["spotlight"][0]["path"], "agentos/policy.py")
        self.assertEqual(set(summary["spotlight"][0]), {"path", "score", "reason", "anchor", "local"})
        self.assertLessEqual(len(summary["top"]), review_drift.TOP_N)
        self.assertIsNone(review_drift.card_summary(None))

    def test_prompt_addendum_is_observed_context_only(self):
        text = review_drift.prompt_addendum(self._record())
        self.assertIn("advisory; not a verdict", text)
        self.assertIn("outside envelope: agentos/policy.py", text)
        self.assertIn("agentos/policy.py (", text)
        self.assertEqual(review_drift.prompt_addendum(None), "")
        self.assertEqual(review_drift.prompt_addendum(review_drift.unavailable("boom")), "")

    def test_unavailable_record_keeps_the_schema(self):
        record = review_drift.unavailable("git exploded")
        self.assertEqual(record["status"], "unavailable")
        self.assertEqual(record["schema"], review_drift.SCHEMA)
        self.assertEqual(record["spotlight"]["files"], [])


class RealRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "t")
        self.git("config", "user.email", "t@t")
        self.base = self.commit("base", {"agentos/a.py": "x = 1\n"})
        self.head = self.commit("head", {"agentos/a.py": "x = 1\ny = 2\n",
                                         "agentos/review_drift.py": "def compute():\n    pass\n"})

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True,
                              capture_output=True, text=True)

    def commit(self, message: str, files: dict[str, str]) -> str:
        for name, text in files.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def test_observe_reads_the_candidate_diff(self):
        record = review_drift.observe(
            MISSION, worktree_path=str(self.repo), base_commit=self.base,
            head_commit=self.head, manifest_digest="sha256:m", guarded_paths=[])
        self.assertEqual(record["files_changed"], 2)
        self.assertEqual(record["base_commit"], self.base)
        self.assertEqual(record["manifest_digest"], "sha256:m")
        paths = {row["path"]: row for row in record["spotlight"]["files"]}
        self.assertEqual(paths["agentos/a.py"]["first_line"], 2)
        self.assertEqual(paths["agentos/review_drift.py"]["kind"], "added")
        self.assertEqual([row["path"] for row in record["drift"]["unrequested_changes"]],
                         ["agentos/a.py"])

    def test_gate_appends_the_drift_addendum_to_the_reviewer_prompt(self):
        manifest = generate_manifest(str(self.repo), self.base, self.head)
        record = review_drift.observe(
            MISSION, worktree_path=str(self.repo), base_commit=self.base,
            head_commit=self.head, guarded_paths=[])
        prompts = []

        def capture(stream_dir, label, prompt, meta):
            prompts.append(prompt)

        verdict = gate(
            mission=dict(MISSION), worktree_path=str(self.repo),
            base_commit=self.base, head_commit=self.head, stats={},
            verification_observations=[], manifest=manifest.to_dict(),
            manifest_digest=manifest.digest, review_transports=[],
            prompt_capture=capture, drift_record=record)
        self.assertFalse(verdict.approve)
        self.assertEqual(len(prompts), 1)
        self.assertIn("Harness drift observation", prompts[0])
        self.assertIn("outside envelope: agentos/a.py", prompts[0])
        without = []
        gate(
            mission=dict(MISSION), worktree_path=str(self.repo),
            base_commit=self.base, head_commit=self.head, stats={},
            verification_observations=[], manifest=manifest.to_dict(),
            manifest_digest=manifest.digest, review_transports=[],
            prompt_capture=lambda *args: without.append(args[2]))
        self.assertNotIn("Harness drift observation", without[0])

    def test_executor_final_message_is_fail_safe(self):
        class Adapter:
            def parse_stream(self, text):
                return type("Summary", (), {"final_message": text.strip()})()

        (self.repo / "stdout").write_text("done: agentos/a.py\n")
        self.assertEqual(review_drift.executor_final_message(self.repo, Adapter()),
                         "done: agentos/a.py")
        self.assertEqual(review_drift.executor_final_message(self.repo / "missing", Adapter()), "")
        self.assertEqual(review_drift.executor_final_message(self.repo, None), "")


def _js_functions(*names: str) -> str:
    chunks = []
    for name in names:
        match = re.search(rf"function {name}\((.*?)\) \{{.*?\n\}}", APP, re.S)
        if match is None:
            raise AssertionError(f"{name} is not defined in app.js")
        chunks.append(match.group(0))
    return "\n".join(chunks)


def _render(expression: str) -> str:
    harness = (
        'const esc = (value) => String(value ?? "").replace(/[&<>"\']/g,'
        ' (c) => `&#${c.charCodeAt(0)};`);\n'
        + _js_functions("safeHref", "externalLink", "detailRow", "driftView", "driftFileLink",
                        "driftSummaryText", "driftSpotlightList", "driftCardRows",
                        "driftDetailHtml")
        + f"\nprocess.stdout.write({expression});\n")
    return subprocess.run(["node", "-e", harness], check=True, text=True,
                          capture_output=True).stdout


class WebRenderingTests(unittest.TestCase):
    def setUp(self):
        diff = (_diff("agentos/policy.py", ["password = '<x>'"])
                + _diff("agentos/review_drift.py", ["x = 1"], new=True))
        self.record = review_drift.compute(MISSION, diff, guarded_paths=["agentos/policy.py"])
        self.summary = review_drift.card_summary(self.record)

    def test_verification_test_count_and_detail_section_come_first(self):
        mission = dict(MISSION, verification_commands=[
            ["python3", "-m", "unittest", "tests.test_widget"]])
        record = review_drift.compute(mission, _diff(
            "tests/test_widget.py", ["@unittest.skip('<pending>')"],
            ["self.assertEqual(actual, '<expected>')"]))
        serialized = json.dumps(record)
        summary = _render(f"driftSummaryText(driftView({serialized}))")
        self.assertTrue(summary.startswith("1 verification tests edited · "))
        card = _render(f"driftCardRows({json.dumps(review_drift.card_summary(record))})")
        self.assertIn("1 verification tests edited", card)
        self.assertIn("tests/test_widget.py", card)
        html = _render(f"driftDetailHtml({serialized}, null)")
        self.assertIn("<summary>verification tests edited (1)</summary>", html)
        self.assertLess(html.index("<summary>verification tests edited"),
                        html.index("<summary>criteria not addressed"))
        self.assertIn("tests/test_widget.py", html)
        self.assertIn("+1/-1", html)
        self.assertIn("self.assertEqual(actual, &#39;&#60;expected&#62;&#39;)", html)
        self.assertIn("@unittest.skip(&#39;&#60;pending&#62;&#39;)", html)
        self.assertNotIn("<pending>", html)
        deleted = review_drift.compute(mission, _diff(
            "tests/test_widget.py", [], ["assert False"], deleted=True))
        self.assertIn("deleted · +0/-1", _render(
            f"driftDetailHtml({json.dumps(deleted)}, null)"))

    def test_card_rows_show_counts_top_items_and_where_to_look(self):
        html = _render(f"driftCardRows({json.dumps(self.summary)})")
        self.assertIn("2 criteria not addressed", html)
        self.assertIn("1 changes no criterion asked for", html)
        self.assertIn("outside envelope: agentos/policy.py", html)
        self.assertIn('<span class="pack-k">where to look</span>', html)
        self.assertIn("agentos/policy.py:1", html)
        self.assertIn("guarded path", html)
        self.assertEqual(_render("driftCardRows(undefined)"), "")

    def test_mission_detail_links_to_the_pr_file_line_when_a_pr_exists(self):
        pr = "https://github.com/btmerr/agent-os-v1/pull/12"
        html = _render(f"driftDetailHtml({json.dumps(self.record)}, {json.dumps(pr)})")
        anchor = self.record["spotlight"]["files"][0]["anchor"]
        self.assertIn(f'href="{pr}/files#{anchor}"', html)
        self.assertIn("<dt>Drift</dt>", html)
        self.assertIn("<dt>Spotlight</dt>", html)
        self.assertIn("criteria not addressed (2)", html)
        self.assertIn("changes no criterion asked for (1)", html)
        self.assertIn("transcript vs diff (0)", html)
        self.assertIn("The reviewer prompt includes the drift addendum", html)

    def test_mission_detail_falls_back_to_local_path_without_a_pr(self):
        html = _render(f"driftDetailHtml({json.dumps(self.record)}, null)")
        self.assertNotIn("<a ", html)
        self.assertIn('<span class="mono">agentos/policy.py:1</span>', html)

    def test_rendering_escapes_record_text(self):
        record = json.loads(json.dumps(self.record))
        record["drift"]["top"][0] = "<script>alert(1)</script>"
        html = _render(f"driftCardRows({json.dumps(review_drift.card_summary(record))})")
        self.assertNotIn("<script>", html)
        self.assertIn("&#60;script&#62;", html)

    def test_unavailable_record_says_so(self):
        html = _render(f"driftDetailHtml({json.dumps(review_drift.unavailable('git failed'))}, null)")
        self.assertIn("drift not observed · git failed", html)

    def test_surfaces_are_wired(self):
        self.assertIn("rows.push(driftCardRows(decision.drift));", APP)
        self.assertEqual(APP.count(
            "driftDetailHtml(view.review && view.review.drift, view.pull_request_url)"), 2)


if __name__ == "__main__":
    unittest.main()
