#!/usr/bin/env python3
"""PreToolUse Bash guard: the session-layer rules that have each caused a
real outage, enforced mechanically instead of remembered.

Reads the hook payload on stdin (JSON with tool_input.command), and either:
- exits 2 with the rule on stderr (BLOCKS the command), or
- prints a systemMessage JSON warning (allows, but the session sees it), or
- exits 0 silently.

A payload the guard cannot read also exits 2 (fail closed), with the reason
`session_guard.payload_unreadable`. A tool other than Bash, or an empty
command, is not applicable and exits 0. A hook timeout is decided by the
harness, not by this script; keep the guard fast.

Rules (each cites its burn):
1. BLOCK test runs that will actually execute against the shared checkout
   ~/agent-os-v1 itself. Sibling sessions' uncommitted WIP reddens shards
   there; a gate run there measures their tree, not yours (2026-07-31,
   hours lost). The execution checkout is derived from the hook payload's
   cwd (normalized and symlink-resolved), overridden by a leading
   `cd <path> &&`/`cd <path>;` in the command when present — not by
   spelling the path in the command text. Runs inside .claude/worktrees/*
   are fine.
2. BLOCK raw `git push` to main. Landings go through
   `tools/fastlane.py landclean` (impacted-lane gated) or `landpr`; a raw
   push bypasses every landing proof.
3. WARN on `python3 -m unittest` without a sandboxed env. Ambient runs
   have produced both false reds and false greens (2026-08-10); the
   landing protocol's shape is `env -i PATH... AGENTOS_STATE_ROOT=$(mktemp -d)`.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import sys
from pathlib import Path

SHARED_CHECKOUT = "~/agent-os-v1"
WORKTREES_SUBPATH = (".claude", "worktrees")

# Bounded, explicit-only: a leading `cd <path> &&` or `cd <path>;`. No
# general shell parsing — chained/later `cd`s and shell expansions besides
# `~` are intentionally out of scope.
_LEADING_CD = re.compile(
    r'^\s*cd\s+(?:"([^"]+)"|\'([^\']+)\'|(\S+))\s*(?:&&|;)')
_DIRECT_PYTHON = re.compile(
    r'(?:^|[;&|])\s*python3?\s+'
    r'(?P<path>"[^"]*"|\'[^\']*\'|[^\s;&|]+)')
_REPOSITORY_TEST_FILE = re.compile(r'(?:^|/)tests/test_[^/]+\.py$')


def _resolve(path_str: str) -> Path:
    return Path(path_str).expanduser().resolve()


def _effective_checkout_dir(payload: dict, command: str) -> Path:
    """Where this command will actually execute: cd-override, else cwd."""
    match = _LEADING_CD.match(command)
    ambient = str(
        payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR")
        or os.getcwd())
    if not match:
        return _resolve(ambient)
    target = next(group for group in match.groups() if group is not None)
    candidate = Path(target).expanduser()
    if not candidate.is_absolute():
        candidate = Path(ambient).expanduser() / candidate
    return candidate.resolve()


def _is_shared_checkout(effective_dir: Path) -> bool:
    """True unless effective_dir is outside the shared root or under its
    .claude/worktrees/** exception."""
    shared_root = _resolve(SHARED_CHECKOUT)
    worktrees_root = shared_root.joinpath(*WORKTREES_SUBPATH)
    try:
        effective_dir.relative_to(worktrees_root)
        return False
    except ValueError:
        pass
    return effective_dir == shared_root or shared_root in effective_dir.parents


def _is_test_command(command: str) -> bool:
    """Recognize only the test command forms governed by Rule 1."""
    if re.search(r"unittest|test_gate\.py", command) is not None:
        return True
    for match in _DIRECT_PYTHON.finditer(command):
        path = match.group("path")
        if path[:1] in {'"', "'"}:
            path = path[1:-1]
        if _REPOSITORY_TEST_FILE.search(posixpath.normpath(path)):
            return True
    return False


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("hook payload is not a JSON object")
    except Exception as exc:
        # Fail closed: a guard that cannot read its input cannot say the
        # command is safe. Name the reason so the session can repair the
        # harness instead of running unguarded (P0-3, 2026-10-12).
        print("BLOCKED by tools/hooks/session_guard.py: "
              "session_guard.payload_unreadable: the PreToolUse payload "
              f"could not be read ({type(exc).__name__}: {str(exc)[:200]}). "
              "The guard cannot confirm the command is safe; fix the hook "
              "input or remove the hook deliberately.", file=sys.stderr)
        return 2
    if payload.get("tool_name") != "Bash":
        return 0
    command = str((payload.get("tool_input") or {}).get("command") or "")
    if not command:
        return 0

    is_test_run = _is_test_command(command)

    # Rule 1: tests that will execute against the shared checkout root
    # (not its worktrees), identified by where the command actually runs.
    if is_test_run:
        effective_dir = _effective_checkout_dir(payload, command)
        if _is_shared_checkout(effective_dir):
            print(
                "BLOCKED by tools/hooks/session_guard.py: never run tests "
                "against the shared checkout ~/agent-os-v1 — sibling "
                "sessions' uncommitted WIP reddens shards there "
                "(2026-07-31). Run them in YOUR worktree or a pristine "
                f"clone instead. Offending checkout: {str(effective_dir)!r}",
                file=sys.stderr)
            return 2

    # Rule 2: raw pushes to main bypass every landing proof.
    push = re.search(r"\bgit\b[^|;&]*\bpush\b([^|;&]*)", command)
    if push:
        args = push.group(1)
        if (re.search(r"(^|\s)(origin\s+)?(main|HEAD:main)(\s|$)", args)
                and "--delete" not in args):
            print(
                "BLOCKED by tools/hooks/session_guard.py: raw `git push` "
                "to main bypasses the landing proofs. Use "
                "`python3 tools/fastlane.py landclean <sha>` (impacted-lane "
                "gated) or `landpr <num>` from the canonical clone.",
                file=sys.stderr)
            return 2

    # Rule 4: bare `gh pr merge` bypasses the cross-process landing lock
    # (agentos/landing.py) — the mechanical form of the "One merger" rule.
    # PR #830 (2026-08-29) needed two mid-merge reconciliations because
    # main moved under an ungoverned interactive merge.
    # `pr` and `merge` need not be adjacent: `gh pr -R owner/repo merge N`
    # is valid gh syntax (cobra resolves subcommands through flags).
    if re.search(r"\bgh\b[^|;&]*\bpr\b[^|;&]*\bmerge\b", command):
        print(
            "BLOCKED by tools/hooks/session_guard.py: bare `gh pr merge` "
            "bypasses the landing lock, so main can move under a mission "
            "merge mid-gate. Use `python3 tools/fastlane.py mergepr <num>` "
            "(same gh merge, serialized; extra gh args pass through, e.g. "
            "--merge), or answer the mission's merge decision instead.",
            file=sys.stderr)
        return 2

    # Rule 3: warn on unsandboxed unittest invocations.
    if ("unittest" in command and "env -i" not in command
            and "AGENTOS_STATE_ROOT" not in command):
        print(json.dumps({
            "systemMessage": (
                "session_guard: this unittest run is NOT sandboxed. Proof "
                "runs use `env -i PATH=... HOME=... TMPDIR=... "
                "AGENTOS_STATE_ROOT=$(mktemp -d) PYTHONPATH=$PWD:$PWD/tests` "
                "— ambient runs have produced false reds AND false greens "
                "(2026-08-10). Fine for quick iteration; never as a "
                "landing proof."),
        }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
