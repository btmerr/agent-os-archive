"""Hermetic contract tests for tools/agent-tmux.sh.

tools/agent-tmux.sh is a convergent desired-state launcher for the "agents"
tmux session: every invocation must ensure the session and its five
required windows (claude, codex, grok, serve, shell) exist, without
touching any window -- required or otherwise -- that is already there, and
must attach only for an interactive caller.

A fake, stateful tmux stands in for the real binary: it persists a
session's window list on disk (so state survives across the multiple
`tmux` subcommands one script run makes, and across separate script runs
within one test) and can be told to fail exactly once at creating a named
window, to exercise fail-then-rerun convergence.
"""

from __future__ import annotations

import os
from pathlib import Path
import pty
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/agent-tmux.sh"

REQUIRED_WINDOWS = ("claude", "codex", "grok", "serve", "shell")

FAKE_TMUX = '''#!/bin/bash
set -euo pipefail

STATE="$FAKE_TMUX_STATE"
LOG="$STATE/log"
SESS_DIR="$STATE/sessions"
mkdir -p "$SESS_DIR"

session_file() { printf '%s/%s' "$SESS_DIR" "$1"; }
log() { printf '%s\\n' "$*" >> "$LOG"; }

cmd="$1"; shift

case "$cmd" in
  has-session)
    session=""
    while [ $# -gt 0 ]; do
      case "$1" in -t) session="$2"; shift 2;; *) shift;; esac
    done
    log "HAS-SESSION $session"
    [ -f "$(session_file "$session")" ]
    ;;
  new-session)
    session=""; window=""; dir=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -d) shift;;
        -s) session="$2"; shift 2;;
        -n) window="$2"; shift 2;;
        -c) dir="$2"; shift 2;;
        *) shift;;
      esac
    done
    if [ "${FAKE_FAIL_WINDOW:-}" = "$window" ]; then
      log "FAIL new-session $session $window"
      exit 1
    fi
    : > "$(session_file "$session")"
    printf '%s\\n' "$window" >> "$(session_file "$session")"
    log "NEW-SESSION $session $window $dir"
    ;;
  new-window)
    session=""; window=""; dir=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -t) session="$2"; shift 2;;
        -n) window="$2"; shift 2;;
        -c) dir="$2"; shift 2;;
        *) shift;;
      esac
    done
    if [ "${FAKE_FAIL_WINDOW:-}" = "$window" ]; then
      log "FAIL new-window $session $window"
      exit 1
    fi
    printf '%s\\n' "$window" >> "$(session_file "$session")"
    log "NEW-WINDOW $session $window $dir"
    ;;
  send-keys)
    target=""; keys=()
    while [ $# -gt 0 ]; do
      case "$1" in
        -t) target="$2"; shift 2;;
        *) keys+=("$1"); shift;;
      esac
    done
    log "SEND $target ${keys[*]}"
    ;;
  select-window)
    target=""
    while [ $# -gt 0 ]; do
      case "$1" in -t) target="$2"; shift 2;; *) shift;; esac
    done
    log "SELECT $target"
    ;;
  list-windows)
    session=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -t) session="$2"; shift 2;;
        -F) shift 2;;
        *) shift;;
      esac
    done
    f="$(session_file "$session")"
    if [ ! -f "$f" ]; then
      log "LIST-WINDOWS-MISSING $session"
      exit 1
    fi
    log "LIST-WINDOWS $session"
    cat "$f"
    ;;
  attach)
    session=""
    while [ $# -gt 0 ]; do
      case "$1" in -t) session="$2"; shift 2;; *) shift;; esac
    done
    log "ATTACH $session"
    ;;
  *)
    echo "fake tmux: unsupported command $cmd" >&2
    exit 1
    ;;
esac
'''


class FakeTmux:
    """One isolated fake-tmux fixture: its own temp state, PATH, and HOME."""

    def __init__(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.state = root / "state"
        (self.state / "sessions").mkdir(parents=True)
        self.log = self.state / "log"
        self.log.touch()
        self.home = root / "home"
        self.home.mkdir()
        path = self.bin / "tmux"
        path.write_text(FAKE_TMUX)
        path.chmod(0o755)
        self.base_env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "FAKE_TMUX_STATE": str(self.state),
        }

    def close(self):
        self.temp.cleanup()

    def run_launcher(self, *, interactive=False, extra_env=None):
        """Run the script; return (CompletedProcess, new_log_lines)."""
        before = len(self._log_lines())
        env = {**self.base_env, **(extra_env or {})}
        # Noninteractive fixtures must not inherit the gate runner's terminal.
        stdin = subprocess.DEVNULL
        stdin_source = None
        if interactive:
            leader, follower = pty.openpty()
            stdin_source = leader
            stdin = follower
        try:
            result = subprocess.run(
                [str(SCRIPT)], env=env, stdin=stdin,
                text=True, capture_output=True, timeout=10)
        finally:
            if interactive:
                os.close(stdin)
            if stdin_source is not None:
                os.close(stdin_source)
        return result, self._log_lines()[before:]

    def _log_lines(self):
        if not self.log.exists():
            return []
        return [line for line in self.log.read_text().splitlines() if line]

    def session_windows(self):
        f = self.state / "sessions" / "agents"
        if not f.exists():
            return []
        return [line for line in f.read_text().splitlines() if line]

    def seed_session(self, windows):
        f = self.state / "sessions" / "agents"
        f.write_text("".join(w + "\n" for w in windows))

    @staticmethod
    def sent_windows(log_lines):
        """Window names that received a send-keys in these log lines."""
        sent = set()
        for line in log_lines:
            if line.startswith("SEND "):
                target = line.split(" ", 2)[1]
                sent.add(target.split(":", 1)[1])
        return sent

    @staticmethod
    def created_windows(log_lines):
        created = set()
        for line in log_lines:
            if line.startswith("NEW-SESSION ") or line.startswith("NEW-WINDOW "):
                created.add(line.split(" ")[2])
        return created


class FakeTmuxHarness(unittest.TestCase):
    def setUp(self):
        self.tmux = FakeTmux()
        self.addCleanup(self.tmux.close)


class FreshSessionTests(FakeTmuxHarness):
    def test_creates_exactly_the_five_required_windows(self):
        result, _log = self.tmux.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tmux.session_windows(), list(REQUIRED_WINDOWS))

    def test_each_created_window_receives_its_startup_command_once(self):
        result, log = self.tmux.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        sends = [l for l in log if l.startswith("SEND ")]
        self.assertEqual(self.tmux.sent_windows(log),
                         {"claude", "codex", "grok", "serve"})
        [claude_send] = [l for l in sends if l.startswith("SEND agents:claude ")]
        self.assertIn("claude", claude_send)
        [grok_send] = [l for l in sends if l.startswith("SEND agents:grok ")]
        self.assertIn(str(self.tmux.home / ".grok/downloads/grok-macos-aarch64"),
                      grok_send)
        [serve_send] = [l for l in sends if l.startswith("SEND agents:serve ")]
        self.assertIn("tail -f /tmp/agentos-serve.log", serve_send)
        [codex_send] = [l for l in sends if l.startswith("SEND agents:codex ")]
        self.assertIn("codex", codex_send)

    def test_selects_the_claude_window(self):
        _result, log = self.tmux.run_launcher()
        self.assertIn("SELECT agents:claude", log)

    def test_noninteractive_never_attaches(self):
        result, log = self.tmux.run_launcher(interactive=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(l.startswith("ATTACH") for l in log))
        self.assertIn("agents", result.stdout)

    def test_interactive_attaches_after_reconciliation(self):
        try:
            result, log = self.tmux.run_launcher(interactive=True)
        except OSError as exc:
            self.skipTest(f"pseudo-terminal unavailable in this sandbox: {exc}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(l.startswith("ATTACH agents") for l in log))
        attach_index = next(
            i for i, l in enumerate(log) if l.startswith("ATTACH"))
        creation_lines = [
            i for i, l in enumerate(log)
            if l.startswith("NEW-SESSION") or l.startswith("NEW-WINDOW")]
        self.assertTrue(all(i < attach_index for i in creation_lines))


class FailureRecoveryTests(unittest.TestCase):
    def test_rerun_after_failure_at_each_window_converges_without_duplicates(self):
        for failed_window in REQUIRED_WINDOWS:
            with self.subTest(failed_window=failed_window):
                tmux = FakeTmux()
                try:
                    first, _log = tmux.run_launcher(
                        extra_env={"FAKE_FAIL_WINDOW": failed_window})
                    self.assertNotEqual(first.returncode, 0)

                    second, _log2 = tmux.run_launcher()
                    self.assertEqual(second.returncode, 0, second.stderr)
                    windows = tmux.session_windows()
                    self.assertEqual(sorted(windows), sorted(REQUIRED_WINDOWS))
                    self.assertEqual(len(windows), len(set(windows)))
                finally:
                    tmux.close()


class PartialSessionTests(FakeTmuxHarness):
    def test_restores_every_missing_required_window(self):
        self.tmux.seed_session(["claude", "shell"])
        result, log = self.tmux.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(self.tmux.session_windows()),
                         sorted(REQUIRED_WINDOWS))
        self.assertEqual(self.tmux.created_windows(log),
                         {"codex", "grok", "serve"})
        self.assertEqual(self.tmux.sent_windows(log), {"codex", "grok", "serve"})

    def test_preexisting_windows_receive_no_startup_input(self):
        self.tmux.seed_session(["claude", "shell"])
        _result, log = self.tmux.run_launcher()
        self.assertNotIn("claude", self.tmux.sent_windows(log))


class CompleteSessionTests(FakeTmuxHarness):
    def test_leaves_every_existing_required_window_unchanged(self):
        self.tmux.seed_session(list(REQUIRED_WINDOWS))
        result, log = self.tmux.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tmux.session_windows(), list(REQUIRED_WINDOWS))
        self.assertEqual(self.tmux.created_windows(log), set())
        self.assertEqual(self.tmux.sent_windows(log), set())

    def test_extra_windows_remain_present(self):
        self.tmux.seed_session(list(REQUIRED_WINDOWS) + ["notes"])
        result, _log = self.tmux.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tmux.session_windows(),
                         list(REQUIRED_WINDOWS) + ["notes"])

    def test_user_created_required_window_is_not_replaced_or_initialized(self):
        self.tmux.seed_session(["claude", "codex", "grok", "serve", "shell"])
        result, log = self.tmux.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tmux.created_windows(log), set())
        self.assertNotIn("grok", self.tmux.sent_windows(log))
        self.assertEqual(self.tmux.session_windows(), list(REQUIRED_WINDOWS))

    def test_interactive_attaches_after_reconciliation_of_an_old_session(self):
        self.tmux.seed_session(["claude", "shell"])
        try:
            result, log = self.tmux.run_launcher(interactive=True)
        except OSError as exc:
            self.skipTest(f"pseudo-terminal unavailable in this sandbox: {exc}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(l.startswith("ATTACH agents") for l in log))
        self.assertEqual(sorted(self.tmux.session_windows()),
                         sorted(REQUIRED_WINDOWS))


if __name__ == "__main__":
    unittest.main()
