"""tools/attention.py raises one deduplicated owner-attention issue.

Every test patches subprocess.run, so no git or gh process ever starts.
"""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "attention_tool", ROOT / "tools/attention.py")
attention = importlib.util.module_from_spec(spec)
spec.loader.exec_module(attention)

ARGS = [
    "--repo", "/work/agent-os-v1", "raise",
    "--needed", "Approve the Postgres restore window",
    "--safe-default", "Restore stays paused",
    "--risk", "Backups stay stale",
    "--proof", "restore dry run passed",
    "--route-back", "btmerr/agent-os-v1#1138",
]
REMOTE = "git@github.com:btmerr/agent-os-v1.git\n"


class FakeProcesses:
    """Answer git and gh calls; record every gh call."""

    def __init__(self, issues=()):
        self.issues = list(issues)
        self.gh_calls = []

    def __call__(self, argv, **kwargs):
        if argv[0] == "git":
            return subprocess.CompletedProcess(argv, 0, REMOTE, "")
        self.gh_calls.append((argv, kwargs.get("input")))
        if argv[1:3] == ["issue", "list"]:
            out = json.dumps(self.issues)
        elif argv[1:3] == ["issue", "create"]:
            out = "https://github.com/btmerr/jamburgr/issues/900\n"
        else:
            out = ""
        return subprocess.CompletedProcess(argv, 0, out, "")


def run(argv, fake):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(attention.subprocess, "run", fake), \
            redirect_stdout(out), redirect_stderr(err):
        try:
            code = attention.main(argv)
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


class AttentionRaiseTest(unittest.TestCase):
    def test_first_raise_creates_a_labeled_jamburgr_issue(self):
        fake = FakeProcesses()
        code, out, _ = run(ARGS, fake)

        self.assertEqual(code, 0)
        self.assertEqual(out, "https://github.com/btmerr/jamburgr/issues/900\n")
        create, body = fake.gh_calls[-1]
        self.assertEqual(create[1:5], ["issue", "create", "-R", "btmerr/jamburgr"])
        self.assertIn("human-attention", create)
        self.assertIn("needs-brian", create)
        self.assertIn("[btmerr/agent-os-v1] Needs Brian: Approve the Postgres "
                      "restore window", create)
        for text in ("Approve the Postgres restore window",
                     "Restore stays paused", "Backups stay stale",
                     "restore dry run passed", "btmerr/agent-os-v1#1138"):
            self.assertIn(text, body)
        self.assertIn("<!-- agent-os-attention-key: btmerr/agent-os-v1:", body)

    def test_same_key_refreshes_the_open_issue_with_a_comment(self):
        key = attention.attention_key(
            "btmerr/agent-os-v1", "restore-window", "ignored")
        fake = FakeProcesses(issues=[
            {"number": 12, "url": "https://github.com/btmerr/jamburgr/issues/12",
             "body": "other <!-- agent-os-attention-key: btmerr/another-repository:x -->"},
            {"number": 41, "url": "https://github.com/btmerr/jamburgr/issues/41",
             "body": f"old\n<!-- agent-os-attention-key: {key} -->\n"},
        ])
        code, out, _ = run([*ARGS, "--key", "restore-window"], fake)

        self.assertEqual(code, 0)
        self.assertEqual(out, "https://github.com/btmerr/jamburgr/issues/41\n")
        commands = [argv[1:3] for argv, _ in fake.gh_calls]
        self.assertEqual(commands, [["issue", "list"], ["issue", "comment"]])
        comment, body = fake.gh_calls[-1]
        self.assertEqual(comment[3], "41")
        self.assertTrue(body.startswith("Refreshed "))
        self.assertIn(f"<!-- agent-os-attention-key: {key} -->", body)

    def test_default_key_is_stable_for_the_same_needed_answer(self):
        first = attention.attention_key("r/x", None, "Approve it")
        self.assertEqual(first, attention.attention_key("r/x", "", " Approve it "))
        self.assertNotEqual(first, attention.attention_key("r/x", None, "Other"))

    def test_dry_run_prints_the_body_and_never_calls_gh(self):
        fake = FakeProcesses()
        code, out, _ = run([*ARGS, "--deadline", "2026-09-30", "--dry-run"],
                           fake)

        self.assertEqual(code, 0)
        self.assertEqual(fake.gh_calls, [])
        self.assertIn("**Deadline:** 2026-09-30", out)
        self.assertIn("**Needed answer or action:** Approve the Postgres", out)

    def test_missing_or_blank_required_field_refuses_without_gh(self):
        without_risk = [arg for arg in ARGS
                        if arg not in ("--risk", "Backups stay stale")]
        fake = FakeProcesses()
        code, _, err = run(without_risk, fake)
        self.assertEqual(code, 2)
        self.assertIn("--risk", err)

        blank = [("  " if arg == "Restore stays paused" else arg) for arg in ARGS]
        code, _, err = run(blank, fake)
        self.assertEqual(code, 2)
        self.assertIn("--safe-default", err)
        self.assertEqual(fake.gh_calls, [])

    def test_gh_failure_is_reported_not_swallowed(self):
        def failing(argv, **kwargs):
            if argv[0] == "git":
                return subprocess.CompletedProcess(argv, 0, REMOTE, "")
            return subprocess.CompletedProcess(argv, 1, "", "HTTP 401")

        code, out, err = run(ARGS, failing)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("HTTP 401", err)


if __name__ == "__main__":
    unittest.main()
