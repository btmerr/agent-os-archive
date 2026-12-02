"""Mechanical block for a candidate that reverts lines main added later.

A Build re-applied from a source commit that was built on an older base can
silently drop lines main added after that older base: the executor rewrites
a file from the source commit's version and main's newer lines vanish from
the diff as ordinary removals. This module names those removals so the
binding review blocks before any reviewer runs.

The check reads only the mission text and read-only Git:

* Source commits are the full 40-hex hashes the mission's goal, outcome,
  included scope and success criteria name (at most ``MAX_SOURCE_COMMITS``).
  A hash whose commit is absent, or that is already an ancestor of the
  candidate's base, does not apply.
* The source base is the merge-base of a source commit and the candidate's
  base. When it equals the candidate's base the check is skipped.
* Every line ``git diff -U0 base..head`` removes is blamed at the base. A
  line whose adding commit is not an ancestor of any source base was added
  by main after the Build's source was cut, so removing it reverts main.
* One exception: a recorded value that a Build has to record again, replaced
  by another value for the same key. These are the numbers in the structure
  baselines file, which the structure ratchet judges, and the source digest
  in the iOS proof manifest, which the digest check judges.

It never rebases or repairs the candidate; it only reports.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence

from .git_inspection import (
    NO_EXTERNAL_DIFF, READ_ONLY_CONFIG, READ_ONLY_ENV, capture, check, execute,
    require_object_id,
)

PREFIX = "reverts_main:"
MAX_SOURCE_COMMITS = 8
MAX_FINDINGS = 10
CONTEXT_LINES = 3
MAX_QUOTED_CHARS = 160
STAGE = "review_admission"
MISSION_FIELDS = ("goal", "outcome", "included_scope", "success_criteria")

#: The structure baselines: one recorded number per measure and file.
BASELINES = "tools/slopcheck_baselines.json"
_MEASURE_RE = re.compile(r'^\s*"([A-Za-z0-9_]+)":\s*-?\d+(?:\.\d+)?,?\s*$')
#: The iOS proof manifest: one digest over the pinned sources.
PROOF_MANIFEST = "docs/design/ios-proof/current/manifest.json"
_SOURCE_DIGEST_RE = re.compile(r'^\s*"(source_digest)":\s*"(?:sha256:)?[0-9a-f]{64}",?\s*$')
#: Files whose recorded values a Build replaces, and the line shape of one value.
RERECORDED = {BASELINES: _MEASURE_RE, PROOF_MANIFEST: _SOURCE_DIGEST_RE}

# A full SHA-1 commit name, never a slice of a longer digest.
_COMMIT_RE = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{40}(?![0-9A-Fa-f])")
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")
_BLAME_HEADER_RE = re.compile(r"^([0-9a-f]{40}|[0-9a-f]{64}) \d+ (\d+)(?: \d+)?$")
# Repository-local blame configuration must not hide revisions from blame.
_BLAME_CONFIG = ("-c", "blame.ignoreRevsFile=")


def _git(worktree_path: str, argv: list[str], operation: str, *,
         config: tuple[str, ...] = ()) -> str:
    return capture(argv, cwd=worktree_path, operation=f"main_reverts.{operation}",
                   stage=STAGE, env=READ_ONLY_ENV,
                   config=READ_ONLY_CONFIG + config, text=True)


def _answer(worktree_path: str, argv: list[str], operation: str) -> tuple[bool, str]:
    """A yes/no Git question: exit 0 is yes, exit 1 is no, anything else fails."""
    name = f"main_reverts.{operation}"
    result = execute(argv, cwd=worktree_path, operation=name, stage=STAGE,
                     env=READ_ONLY_ENV, config=READ_ONLY_CONFIG, text=True)
    stdout = check(result, operation=name, stage=STAGE, ok_returncodes=(0, 1))
    return result.returncode == 0, stdout


def _mission_texts(mission: Mapping) -> list[str]:
    texts: list[str] = []
    for key in MISSION_FIELDS:
        value = mission.get(key)
        if isinstance(value, str):
            texts.append(value)
        elif isinstance(value, Sequence):
            texts.extend(str(item) for item in value if item is not None)
    return texts


def _source_commits(mission: Mapping) -> list[str]:
    """The distinct full commit hashes the mission text names, in order."""
    named: list[str] = []
    for text in _mission_texts(mission):
        for match in _COMMIT_RE.findall(text):
            commit = match.lower()
            if commit not in named:
                named.append(commit)
            if len(named) == MAX_SOURCE_COMMITS:
                return named
    return named


def _is_ancestor(worktree_path: str, ancestor: str, descendant: str) -> bool:
    return _answer(worktree_path, ["merge-base", "--is-ancestor", ancestor, descendant],
                   "is_ancestor")[0]


def _source_bases(worktree_path: str, mission: Mapping, base_commit: str) -> list[str]:
    bases: list[str] = []
    for commit in _source_commits(mission):
        present, _ = _answer(worktree_path, ["rev-parse", "-q", "--verify",
                                             f"{commit}^{{commit}}"], "source_commit")
        if not present or _is_ancestor(worktree_path, commit, base_commit):
            continue
        source_base = require_object_id(
            _git(worktree_path, ["merge-base", commit, base_commit], "merge_base"),
            operation="main_reverts.merge_base", stage=STAGE)
        if source_base != base_commit and source_base not in bases:
            bases.append(source_base)
    return bases


def _header_path(line: str) -> str | None:
    target = line[4:]
    # Git appends a tab to an unquoted header path that contains a space.
    if not target.startswith('"') and target.endswith("\t"):
        target = target[:-1]
    if target == "/dev/null":
        return None
    if target.startswith('"') and target.endswith('"'):
        target = (target[1:-1].encode("latin-1", "backslashreplace")
                  .decode("unicode_escape").encode("latin-1").decode("utf-8", "replace"))
    return target[2:] if target.startswith(("a/", "b/")) else target


def _removed_hunks(diff_text: str) -> list[tuple[str, int, int]]:
    """(old path, first old line, old line count) for every removing hunk."""
    hunks: list[tuple[str, int, int]] = []
    old_path: str | None = None
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            old_path = None
        elif line.startswith("--- "):
            old_path = _header_path(line)
        elif line.startswith("@@ ") and old_path is not None:
            match = _HUNK_RE.match(line)
            if match is None:
                continue
            count = 1 if match.group(2) is None else int(match.group(2))
            if count:
                hunks.append((old_path, int(match.group(1)), count))
    return hunks


def _rerecorded_values(diff_text: str) -> set[tuple[str, int]]:
    """(path, old line number) where a recorded value replaces a recorded value.

    Found 2026-11-11: Build 01M753GP6V added lines to agentos/service.py and
    recorded its new loc. Main had recorded that loc after the Build's source
    base, so the replaced line read as a revert, and the stated repair (keep
    main's line) would have failed the ratchet. The ratchet owns that number:
    a stale or raised value fails there, not here. The same holds for the
    iOS proof manifest's source digest and its digest check: the iPad Canvas
    Build had to advance a digest that main refreshed on 2026-11-10.
    """
    numbers: set[tuple[str, int]] = set()
    path: str | None = None
    in_hunk, old_line = False, 0
    removed: list[tuple[int, str]] = []
    added: set[str] = set()

    def close() -> None:
        numbers.update((path or "", number) for number, measure in removed if measure in added)
        removed.clear()
        added.clear()

    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            close()
            path, in_hunk = None, False
        elif not in_hunk and line.startswith("--- "):
            path = _header_path(line)
        elif line.startswith("@@ "):
            close()
            match = _HUNK_RE.match(line)
            in_hunk, old_line = True, int(match.group(1)) if match else 0
        elif in_hunk and path in RERECORDED and line[:1] in ("-", "+"):
            measure = RERECORDED[path].match(line[1:])
            if line[0] == "-":
                if measure:
                    removed.append((old_line, measure.group(1)))
                old_line += 1
            elif measure:
                added.add(measure.group(1))
    close()
    return numbers


def _blame(worktree_path: str, base_commit: str, path: str, start: int,
           count: int) -> list[tuple[int, str, str]]:
    """(line number, adding commit, content) for each line of one old-side range."""
    text = _git(worktree_path, ["blame", "--porcelain", "-L", f"{start},+{count}",
                                base_commit, "--", path], "blame", config=_BLAME_CONFIG)
    rows: list[tuple[int, str, str]] = []
    header: tuple[int, str] | None = None
    for line in text.split("\n"):
        if header is None:
            match = _BLAME_HEADER_RE.match(line)
            if match:
                header = (int(match.group(2)), match.group(1))
        elif line.startswith("\t"):
            rows.append((header[0], header[1], line[1:]))
            header = None
    return rows


def _quote(lines: Sequence[str]) -> str:
    return " | ".join(json.dumps(line[:MAX_QUOTED_CHARS], ensure_ascii=False)
                      for line in lines[:CONTEXT_LINES])


def _finding(path: str, line: int, commit: str, removed: Sequence[str],
             source_bases: Sequence[str], base_commit: str) -> str:
    more = len(removed) - CONTEXT_LINES
    extra = f" (+{more} more removed line(s))" if more > 0 else ""
    return (f"{PREFIX} {path} line {line} removes line(s) main added in commit {commit} "
            f"after this Build's source base {', '.join(source_bases)}; removed: "
            f"{_quote(removed)}{extra}. Re-apply only this Build's own change onto the "
            f"current base {base_commit} and keep main's lines.")


def findings(worktree_path: str, mission: Mapping, base_commit: str,
             head_commit: str) -> list[str]:
    """``reverts_main:`` findings for the candidate, at most ``MAX_FINDINGS``.

    Empty when no named source commit applies. Raises GitInspectionError when
    a Git observation fails; an absent named commit is skipped, not an error."""
    source_bases = _source_bases(worktree_path, mission, base_commit)
    if not source_bases:
        return []
    diff_text = _git(worktree_path, [
        "diff", "-U0", "-M", "--no-color", "--no-textconv", NO_EXTERNAL_DIFF,
        f"{base_commit}..{head_commit}", "--"], "diff")
    known: dict[str, bool] = {}

    def reverts(commit: str) -> bool:
        if commit not in known:
            known[commit] = not any(_is_ancestor(worktree_path, commit, source_base)
                                    for source_base in source_bases)
        return known[commit]

    rerecorded = _rerecorded_values(diff_text)
    rows: list[str] = []
    for path, start, count in _removed_hunks(diff_text):
        group: list[tuple[int, str, str]] = []
        blamed = [row for row in _blame(worktree_path, base_commit, path, start, count)
                  if (path, row[0]) not in rerecorded]
        for row in [*blamed, None]:
            if group and (row is None or row[1] != group[-1][1] or row[0] != group[-1][0] + 1):
                rows.append(_finding(path, group[0][0], group[0][1],
                                     [content for _, _, content in group],
                                     source_bases, base_commit))
                group = []
                if len(rows) == MAX_FINDINGS:
                    return rows
            if row is not None and reverts(row[1]):
                group.append(row)
    return rows
