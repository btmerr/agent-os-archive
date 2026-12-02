"""tools/hooks/session_guard.py, invoked as a real subprocess.

Rule 1 classifies the *actual execution checkout* (hook payload cwd,
normalized/symlink-resolved, overridden by a bounded leading `cd <path>`)
rather than matching the shared-checkout path spelled literally in the
command text. These tests drive the hook exactly as the harness does: a
JSON payload on stdin, exit code / stderr / stdout on the way out.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "tools/hooks/session_guard.py"
SHARED_ROOT = Path("~/agent-os-v1").expanduser().resolve()
WORKTREE_DIR = SHARED_ROOT / ".claude" / "worktrees" / "test-session-guard-fixture"


def run_hook(payload: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(payload), capture_output=True, text=True, timeout=10)


class SessionGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="session-guard-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    # -- Rule 1: checkout-identity classification --------------------------

    def test_cwd_only_shared_root_blocks_with_no_path_in_command(self):
        result = run_hook({
            "tool_name": "Bash",
            "cwd": str(SHARED_ROOT),
            "tool_input": {"command": "python3 -m unittest discover"},
        })
        self.assertEqual(result.returncode, 2)
        self.assertIn("BLOCKED", result.stderr)
        self.assertIn("never run tests", result.stderr)

    def test_worktree_cwd_is_not_blocked(self):
        result = run_hook({
            "tool_name": "Bash",
            "cwd": str(WORKTREE_DIR),
            "tool_input": {"command": "python3 -m unittest discover"},
        })
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("BLOCKED", result.stderr)

    def test_pristine_clone_cwd_is_not_blocked(self):
        result = run_hook({
            "tool_name": "Bash",
            "cwd": self.tmp,
            "tool_input": {"command": "python3 -m unittest discover"},
        })
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("BLOCKED", result.stderr)

    def test_explicit_cd_into_shared_root_blocks_despite_other_cwd(self):
        result = run_hook({
            "tool_name": "Bash",
            "cwd": self.tmp,
            "tool_input": {
                "command": f"cd {SHARED_ROOT} && python3 -m unittest discover",
            },
        })
        self.assertEqual(result.returncode, 2)
        self.assertIn("BLOCKED", result.stderr)

    def test_explicit_cd_out_of_shared_root_allows_despite_ambient_cwd(self):
        result = run_hook({
            "tool_name": "Bash",
            "cwd": str(SHARED_ROOT),
            "tool_input": {
                "command": f"cd {WORKTREE_DIR} && python3 -m unittest discover",
            },
        })
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("BLOCKED", result.stderr)

    def test_explicit_cd_with_semicolon_and_quoting_blocks(self):
        result = run_hook({
            "tool_name": "Bash",
            "cwd": self.tmp,
            "tool_input": {
                "command": f'cd "{SHARED_ROOT}"; python3 -m unittest discover',
            },
        })
        self.assertEqual(result.returncode, 2)
        self.assertIn("BLOCKED", result.stderr)

    def test_symlinked_shared_root_path_still_normalizes_to_block(self):
        link = Path(self.tmp) / "shared-link"
        os.symlink(str(SHARED_ROOT), link)
        result = run_hook({
            "tool_name": "Bash",
            "cwd": str(link),
            "tool_input": {"command": "python3 -m unittest discover"},
        })
        self.assertEqual(result.returncode, 2)
        self.assertIn("BLOCKED", result.stderr)

    def test_command_spelling_shared_root_alone_no_longer_blocks(self):
        # The literal path may appear in the command text (e.g. a comment
        # or an argument to a different tool) without the command actually
        # executing there; classification now follows execution identity,
        # not command-text spelling.
        result = run_hook({
            "tool_name": "Bash",
            "cwd": self.tmp,
            "tool_input": {
                "command": f"echo {SHARED_ROOT} && python3 -m unittest discover",
            },
        })
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("BLOCKED", result.stderr)

    def test_direct_repository_test_file_blocks_in_shared_checkout(self):
        result = run_hook({
            "tool_name": "Bash",
            "cwd": str(SHARED_ROOT),
            "tool_input": {"command": "python3 tests/test_graph.py"},
        })
        self.assertEqual(result.returncode, 2)
        self.assertIn("BLOCKED", result.stderr)
        self.assertIn("never run tests", result.stderr)

    def test_direct_repository_test_file_is_allowed_in_worktree(self):
        result = run_hook({
            "tool_name": "Bash",
            "cwd": str(WORKTREE_DIR),
            "tool_input": {"command": "python3 tests/test_graph.py"},
        })
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("BLOCKED", result.stderr)

    def test_direct_repository_test_file_normalizes_supported_paths(self):
        commands = (
            "python ./tests/test_graph.py",
            "python3 tests/../tests/test_graph.py",
            "python3 /tmp/repo/tests/test_graph.py",
            "python3 'tests/test_graph.py'",
        )
        for command in commands:
            with self.subTest(command=command):
                result = run_hook({
                    "tool_name": "Bash",
                    "cwd": str(SHARED_ROOT),
                    "tool_input": {"command": command},
                })
                self.assertEqual(result.returncode, 2)
                self.assertIn("BLOCKED", result.stderr)

    def test_non_test_python_commands_are_not_recognized(self):
        commands = (
            "python3 tools/foo.py tests/data.py",
            "python3 tools/foo.py tests/test_graph.py",
            "python3 tests/data.py",
            "python3 other/test_graph.py",
            "python3 tests/test_.py",
        )
        for command in commands:
            with self.subTest(command=command):
                result = run_hook({
                    "tool_name": "Bash",
                    "cwd": str(SHARED_ROOT),
                    "tool_input": {"command": command},
                })
                self.assertEqual(result.returncode, 0)
                self.assertNotIn("BLOCKED", result.stderr)

    def test_existing_test_gate_form_still_blocks(self):
        result = run_hook({
            "tool_name": "Bash",
            "cwd": str(SHARED_ROOT),
            "tool_input": {"command": "python3 tools/test_gate.py fast"},
        })
        self.assertEqual(result.returncode, 2)
        self.assertIn("BLOCKED", result.stderr)

    # -- Rule 2 regression: raw push to main --------------------------------

    def test_raw_push_to_main_still_blocked(self):
        result = run_hook({
            "tool_name": "Bash",
            "cwd": self.tmp,
            "tool_input": {"command": "git push origin main"},
        })
        self.assertEqual(result.returncode, 2)
        self.assertIn("raw `git push`", result.stderr)

    def test_push_to_feature_branch_still_allowed(self):
        result = run_hook({
            "tool_name": "Bash",
            "cwd": self.tmp,
            "tool_input": {"command": "git push origin my-feature-branch"},
        })
        self.assertEqual(result.returncode, 0)

    def test_push_delete_still_allowed(self):
        result = run_hook({
            "tool_name": "Bash",
            "cwd": self.tmp,
            "tool_input": {"command": "git push origin --delete main"},
        })
        self.assertEqual(result.returncode, 0)

    # -- Rule 3 regression: unsandboxed unittest warning ---------------------

    def test_bare_gh_pr_merge_is_blocked_toward_mergepr(self):
        for command in (
                "gh pr merge 830 --squash --delete-branch",
                "gh pr -R btmerr/agent-os-v1 merge 830",
                "gh pr --repo btmerr/agent-os-v1 merge 830 --squash"):
            with self.subTest(command=command):
                result = run_hook({
                    "tool_name": "Bash",
                    "cwd": self.tmp,
                    "tool_input": {"command": command},
                })
                self.assertEqual(result.returncode, 2)
                self.assertIn("landing lock", result.stderr)
                self.assertIn("fastlane.py mergepr", result.stderr)

    def test_gh_pr_view_and_governed_mergepr_stay_allowed(self):
        for command in (
                "gh pr view 830 --json state",
                "gh pr list --state open",
                "python3 tools/fastlane.py mergepr 830"):
            with self.subTest(command=command):
                result = run_hook({
                    "tool_name": "Bash",
                    "cwd": self.tmp,
                    "tool_input": {"command": command},
                })
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_unsandboxed_unittest_still_warns(self):
        result = run_hook({
            "tool_name": "Bash",
            "cwd": self.tmp,
            "tool_input": {"command": "python3 -m unittest discover"},
        })
        self.assertEqual(result.returncode, 0)
        message = json.loads(result.stdout)
        self.assertIn("NOT sandboxed", message["systemMessage"])

    def test_sandboxed_unittest_does_not_warn(self):
        result = run_hook({
            "tool_name": "Bash",
            "cwd": self.tmp,
            "tool_input": {
                "command": (
                    "env -i PATH=$PATH AGENTOS_STATE_ROOT=$(mktemp -d) "
                    "python3 -m unittest discover"),
            },
        })
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "")

    # -- unreadable input fails closed; non-Bash tools are not applicable ----

    def test_malformed_json_fails_closed_with_a_named_reason(self):
        result = subprocess.run(
            [sys.executable, str(HOOK)],
            input="not json {{{", capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertIn("session_guard.payload_unreadable", result.stderr)

    def test_non_object_payload_fails_closed(self):
        result = subprocess.run(
            [sys.executable, str(HOOK)],
            input="[1, 2]", capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertIn("session_guard.payload_unreadable", result.stderr)

    def test_non_bash_tool_name_fails_open(self):
        result = run_hook({
            "tool_name": "Read",
            "cwd": str(SHARED_ROOT),
            "tool_input": {"file_path": "/tmp/whatever"},
        })
        self.assertEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
