"""Drift beside the diff: intent-vs-output drift and a per-file spotlight.

For every candidate that reaches the binding review, this module computes
one deterministic record from the spec, the diff and the executor's own
completion framing. It costs one read-only ``git diff`` and no engine call.

The record is advisory: it never approves, blocks or changes the reviewer's
verdict. It is stored on the Review node (``schema`` versioned), shown
beside the diff on the delivery card and the mission detail, and appended
to the reviewer prompt as observed context.

Drift classes:

* ``verification_test_edited``: a changed Python module run by the mission's
  own verification commands, including removed assertions and skip changes.
* ``criteria_unaddressed``: a success criterion that names paths or code
  identifiers, none of which the diff touches.
* ``unrequested_changes``: changed files outside the writable envelope, or
  files the spec never names when the spec does name files.
* ``transcript``: the executor's completion claim (``AGENTOS-NO-CHANGES``
  versus a non-empty diff, paths it claims to have changed but did not).

Spotlight: every changed file scored by guarded-path status, envelope,
size, security-sensitive additions, criteria served and test coverage,
ordered by score with a one-line reason; the top entries are "where to
look" first.
"""
from __future__ import annotations

import fnmatch
import hashlib
import posixpath
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from .git_inspection import NO_EXTERNAL_DIFF, READ_ONLY_CONFIG, READ_ONLY_ENV, capture
from .mission_contract import MissionContract, mission_contract

SCHEMA = "agentos.review_drift/1"
TOP_N = 5
DIFF_OPERATION = "review_drift.diff"
DIFF_STAGE = "review_gate"
#: Added and removed lines scanned per file; a generated blob beyond
#: this is already declared metadata by the manifest policy.
MAX_SCANNED_LINES = 4000
MAX_TEST_EVIDENCE_LINES = 20
MAX_TEST_EVIDENCE_LENGTH = 300

_PATH_RE = re.compile(r"(?<![\w./:])((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]*[A-Za-z0-9_])")
_MODULE_RE = re.compile(r"\b(tests?\.[a-z0-9_]+(?:\.[a-z0-9_]+)*)\b")
_BACKTICK_RE = re.compile(r"`([^`\n]{3,80})`")
_SNAKE_RE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")
_CAMEL_RE = re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+\b")
_CONST_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")
_DOTTED_RE = re.compile(r"\b[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]+)+\b")
_STOPWORDS = frozenset({
    "python3", "unittest", "pytest", "git", "diff", "tests", "test", "main",
    "self", "none", "true", "false", "e.g", "i.e", "etc", "vs",
})
_TEST_DEF_RE = re.compile(r"^\+\s*(?:def test_|it\(|test\()")
_SKIP_RE = re.compile(r"\b(?:skip\w*|expectedFailure)\b")
_ASSERTION_RE = re.compile(r"\bassert\b|\bassert\w*\s*\(|" + _SKIP_RE.pattern)

_SECURITY_PATTERNS = (
    ("credentials", re.compile(
        r"(?i)\b(password|passwd|secret|api[_-]?key|credential|private[_-]?key"
        r"|bearer|auth[_-]?token|access[_-]?token|refresh[_-]?token)\b")),
    ("subprocess", re.compile(
        r"\b(subprocess\.|os\.system|os\.popen|Popen\(|check_output\(|check_call\("
        r"|shell=True|\bexec\(|\beval\()")),
    ("network", re.compile(
        r"\b(urllib|requests\.|http\.client|httpx|aiohttp|socket\.|fetch\(|curl\s)")),
    ("permissions", re.compile(
        r"\b(chmod|chown|setuid|setgid|umask|sudo\b|0o[0-7]{3}|grant[_a-z]*\("
        r"|authoriz[a-z]*\(|permission[_a-z]*\()")),
)
_SCORE = {
    "guarded": 40, "outside_envelope": 30, "security": 15, "deleted": 10,
    "uncovered": 10, "no_criterion": 5, "binary": 5, "size_cap": 20,
}


# --------------------------------------------------------------------------
# Diff observation and parsing
# --------------------------------------------------------------------------

def observe_diff(worktree_path: str, base_commit: str, head_commit: str, *,
                 exclude: Sequence[str] = (), operation: str = DIFF_OPERATION,
                 stage: str = DIFF_STAGE) -> str:
    """The candidate's text diff, observed read-only; raises on failure.

    ``exclude`` lists paths reviewed as bounded metadata, left out of the
    text so a declared generated blob never swamps the reviewable diff."""
    argv = ["diff", "--no-textconv", NO_EXTERNAL_DIFF, f"{base_commit}..{head_commit}", "--"]
    argv += [f":(exclude,literal){path}" for path in exclude]
    return capture(argv, cwd=worktree_path, operation=operation, stage=stage,
                   env=READ_ONLY_ENV, config=READ_ONLY_CONFIG, text=True)


def _new_file(path: str | None) -> dict:
    return {"path": path, "old_path": None, "kind": "modified", "added": 0,
            "removed": 0, "hunks": 0, "first_line": None, "binary": False,
            "added_lines": [], "removed_lines": []}


def _diff_header_path(line: str) -> str | None:
    target = line[4:].strip()
    if target == "/dev/null":
        return None
    if target.startswith(("a/", "b/")):
        target = target[2:]
    return target.split("\t")[0]


def parse_unified_diff(text: str) -> list[dict]:
    """Per-file change facts from one unified diff (paths, counts, hunks,
    first changed new-side line, bounded added and removed line text)."""
    files: list[dict] = []
    current: dict | None = None
    new_line = 0
    for line in text.splitlines():
        if line.startswith("diff --git "):
            current = _new_file(None)
            files.append(current)
            continue
        if current is None:
            continue
        if line.startswith("--- "):
            current["old_path"] = _diff_header_path(line)
        elif line.startswith("+++ "):
            current["path"] = _diff_header_path(line)
        elif line.startswith("@@ "):
            current["hunks"] += 1
            match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", line)
            new_line = int(match.group(1)) if match else 0
        elif line.startswith("Binary files "):
            current["binary"] = True
        elif line.startswith("+"):
            current["added"] += 1
            if current["first_line"] is None:
                current["first_line"] = new_line
            if len(current["added_lines"]) < MAX_SCANNED_LINES:
                current["added_lines"].append(line[1:])
            new_line += 1
        elif line.startswith("-"):
            current["removed"] += 1
            if len(current["removed_lines"]) < MAX_SCANNED_LINES:
                current["removed_lines"].append(line[1:])
            if current["first_line"] is None:
                current["first_line"] = new_line
        elif line.startswith(" "):
            new_line += 1
    for entry in files:
        if entry["path"] is None and entry["old_path"] is not None:
            entry["kind"], entry["path"] = "deleted", entry["old_path"]
        elif entry["old_path"] is None:
            entry["kind"] = "added"
        elif entry["old_path"] != entry["path"]:
            entry["kind"] = "renamed"
    return [entry for entry in files if entry["path"]]


# --------------------------------------------------------------------------
# Spec intent
# --------------------------------------------------------------------------

def _module_path(module: str) -> str:
    return module.replace(".", "/") + ".py"


def intent_tokens(text: str) -> tuple[list[str], list[str]]:
    """(paths, identifiers) a spec sentence names; empty means prose only."""
    paths: set[str] = set()
    identifiers: set[str] = set()
    for match in _PATH_RE.findall(text or ""):
        paths.add(posixpath.normpath(match.rstrip("/.,;:")))
    for match in _MODULE_RE.findall(text or ""):
        paths.add(_module_path(match))
    for pattern in (_BACKTICK_RE, _SNAKE_RE, _CAMEL_RE, _CONST_RE, _DOTTED_RE):
        for match in pattern.findall(text or ""):
            token = match.strip()
            if "/" in token or " " in token:
                continue
            if len(token) >= 4 and token.lower() not in _STOPWORDS:
                identifiers.add(token)
    return sorted(paths), sorted(identifiers)


def _path_names(path: str, token: str) -> bool:
    token = token.rstrip("/")
    if not token:
        return False
    stem = posixpath.basename(path).rsplit(".", 1)[0]
    return (path == token or path.startswith(token + "/")
            or posixpath.basename(path) == posixpath.basename(token)
            or posixpath.basename(token).rsplit(".", 1)[0] == stem)


def _file_serves(entry: Mapping, paths: Sequence[str], identifiers: Sequence[str]) -> bool:
    path = str(entry["path"])
    if any(_path_names(path, token) for token in paths):
        return True
    haystack = "\n".join(entry.get("added_lines") or []).lower()
    stem = posixpath.basename(path).rsplit(".", 1)[0].lower()
    return any(token.lower() == stem or token.lower() in haystack
               for token in identifiers)


def _writable_covers(writable: str, path: str) -> bool:
    writable = posixpath.normpath(writable)
    if any(char in writable for char in "*?["):
        return fnmatch.fnmatch(path, writable)
    return path == writable or path.startswith(writable.rstrip("/") + "/")


def _guarded(path: str, patterns: Sequence[str]) -> bool:
    """A guarded-path glob matches as the Brain's approval check matches it:
    by fnmatch, or as a directory prefix for ``dir/`` and ``dir/*``."""
    return any(fnmatch.fnmatch(path, pattern)
               or (pattern.endswith("/") and path.startswith(pattern))
               or (pattern.endswith("/*") and path.startswith(pattern[:-1]))
               for pattern in patterns)


def default_guarded_paths() -> list[str]:
    from . import policy
    return sorted({*policy.REGISTRY["workflow.guarded_paths"].default,
                   *policy.GOVERNANCE_GUARDED_PATHS, *policy.AGENT_INSTRUCTION_PATHS})


# --------------------------------------------------------------------------
# Drift classes
# --------------------------------------------------------------------------

def _test_evidence(lines: Sequence[str], pattern: re.Pattern) -> list[str]:
    return [line.strip()[:MAX_TEST_EVIDENCE_LENGTH] for line in lines
            if pattern.search(line)][:MAX_TEST_EVIDENCE_LINES]


def _verification_tests(mission: MissionContract, files: Sequence[Mapping]) -> list[dict]:
    from .spec_gate import _command_exercises
    rows = []
    for entry in files:
        path = str(entry["path"])
        if not path.endswith(".py") or not any(
                _command_exercises(command, path[:-3].replace("/", "."))
                for command in mission.verification_commands):
            continue
        rows.append({
            "path": path, "deleted": entry["kind"] == "deleted",
            "lines_added": entry["added"], "lines_removed": entry["removed"],
            "removed_assertions": _test_evidence(entry["removed_lines"], _ASSERTION_RE),
            "added_skips": _test_evidence(entry["added_lines"], _SKIP_RE),
        })
    return rows


def _verification_test_summary(row: Mapping) -> str:
    return (f"verification test edited: {row['path']}"
            + (" (deleted)" if row['deleted'] else "")
            + f" (+{row['lines_added']}/-{row['lines_removed']}; "
              f"{len(row['removed_assertions'])} removed assertions/skips; "
              f"{len(row['added_skips'])} added skips)")


def _criteria_drift(criteria: Sequence[str], files: Sequence[Mapping]) -> tuple[list, list, dict]:
    unaddressed, unassessable, served = [], [], {}
    for index, criterion in enumerate(criteria):
        paths, identifiers = intent_tokens(str(criterion))
        if not paths and not identifiers:
            unassessable.append({"index": index, "criterion": str(criterion)[:300]})
            continue
        hits = [str(entry["path"]) for entry in files
                if _file_serves(entry, paths, identifiers)]
        for path in hits:
            served.setdefault(path, []).append(index)
        if not hits:
            unaddressed.append({
                "index": index, "criterion": str(criterion)[:300],
                "paths": paths[:10], "identifiers": identifiers[:10],
                "reason": "no changed file names or contains "
                          + ", ".join((paths + identifiers)[:4])})
    return unaddressed, unassessable, served


def _unrequested(mission: MissionContract, files: Sequence[Mapping]) -> list[dict]:
    writable = [str(item) for item in mission.writable_paths]
    named: set[str] = set()
    for text in (mission.outcome, *mission.success_criteria, *mission.included_scope):
        named.update(intent_tokens(str(text or ""))[0])
    named.update(path for path in writable if "*" not in path and "." in posixpath.basename(path))
    rows = []
    for entry in files:
        path = str(entry["path"])
        lines = int(entry["added"]) + int(entry["removed"])
        if writable and not any(_writable_covers(item, path) for item in writable):
            rows.append({"path": path, "kind": "outside_envelope", "hunks": entry["hunks"],
                         "lines": lines, "reason": "outside the writable envelope"})
        elif named and not any(_path_names(path, token) for token in named):
            rows.append({"path": path, "kind": "unreferenced", "hunks": entry["hunks"],
                         "lines": lines, "reason": "no criterion, outcome or scope names it"})
    return rows


def _transcript_drift(files: Sequence[Mapping], ledger: Mapping | None,
                      final_message: str | None) -> tuple[list[dict], str]:
    rows: list[dict] = []
    changed = {str(entry["path"]) for entry in files}
    sources = []
    if ledger:
        sources.append("executor_decision_ledger")
        kind = ledger.get("completion_kind")
        if kind == "no_changes" and changed:
            rows.append({"kind": "no_changes_claimed",
                         "detail": f"AGENTOS-NO-CHANGES recorded but {len(changed)} file(s) changed"})
        elif kind == "changed" and not changed:
            rows.append({"kind": "changes_claimed",
                         "detail": "AGENTOS-COMPLETE recorded but the diff is empty"})
    if final_message:
        sources.append("executor_final_message")
        claimed = {path for path in intent_tokens(final_message)[0]
                   if "." in posixpath.basename(path)}
        for path in sorted(claimed):
            if not any(_path_names(existing, path) for existing in changed):
                rows.append({"kind": "claimed_not_changed", "path": path,
                             "detail": f"final summary names {path}; the diff does not touch it"})
        unclaimed = [path for path in sorted(changed)
                     if not any(_path_names(path, token) for token in claimed)]
        if claimed and unclaimed:
            rows.append({"kind": "changed_not_claimed", "paths": unclaimed,
                         "detail": f"{len(unclaimed)} changed file(s) the final summary "
                                   "never names: " + ", ".join(unclaimed[:4])})
    return rows, "+".join(sources) or "unavailable"


# --------------------------------------------------------------------------
# Spotlight
# --------------------------------------------------------------------------

def _is_test(path: str) -> bool:
    name = posixpath.basename(path)
    return "/tests/" in f"/{path}" or name.startswith("test_") or name.endswith("_test.py")


def _security_hits(entry: Mapping) -> list[str]:
    text = "\n".join(entry.get("added_lines") or [])
    return [label for label, pattern in _SECURITY_PATTERNS if pattern.search(text)]


def _covered_by_tests(path: str, tests: Sequence[Mapping]) -> bool:
    stem = posixpath.basename(path).rsplit(".", 1)[0].lower()
    if len(stem) < 3:
        return False
    for entry in tests:
        if stem in str(entry["path"]).lower():
            return True
        if stem in "\n".join(entry.get("added_lines") or []).lower():
            return True
    return False


def github_anchor(path: str, line: int | None) -> str:
    """GitHub's PR files-tab anchor: diff-<sha256(path)> plus the new-side line."""
    digest = hashlib.sha256(path.encode("utf-8")).hexdigest()
    return f"diff-{digest}" + (f"R{line}" if line else "")


def _score_file(entry: Mapping, *, guarded: Sequence[str], outside: set[str],
                served: Mapping[str, list[int]], tests: Sequence[Mapping]) -> dict:
    path = str(entry["path"])
    lines = int(entry["added"]) + int(entry["removed"])
    score, reasons = 0, []
    if _guarded(path, guarded):
        score += _SCORE["guarded"]
        reasons.append("guarded path")
    if path in outside:
        score += _SCORE["outside_envelope"]
        reasons.append("outside the writable envelope")
    security = _security_hits(entry)
    if security:
        score += _SCORE["security"] * len(security)
        reasons.append("adds " + "/".join(security) + " code")
    if entry["kind"] == "deleted":
        score += _SCORE["deleted"]
        reasons.append("deleted")
    if entry.get("binary"):
        score += _SCORE["binary"]
        reasons.append("binary")
    test_file = _is_test(path)
    coverage = "test file"
    if not test_file and entry["kind"] != "deleted":
        if _covered_by_tests(path, tests):
            coverage = "a changed test names it"
        else:
            coverage = "no changed test names it"
            score += _SCORE["uncovered"]
            reasons.append(coverage)
    criteria = list(served.get(path) or [])
    if not criteria and not test_file:
        score += _SCORE["no_criterion"]
        reasons.append("serves no criterion")
    score += min(_SCORE["size_cap"], round(lines / 10))
    reasons.append(f"{lines} lines changed")
    first_line = entry.get("first_line")
    return {
        "path": path, "kind": entry["kind"], "score": score,
        "lines_added": entry["added"], "lines_removed": entry["removed"],
        "hunks": entry["hunks"], "first_line": first_line,
        "guarded": "guarded path" in reasons, "security": security,
        "criteria": criteria, "test_coverage": coverage,
        "tests_added": sum(1 for line in entry.get("added_lines") or []
                           if _TEST_DEF_RE.match("+" + line)) if test_file else 0,
        "reasons": reasons, "reason": "; ".join(reasons[:3]),
        "anchor": github_anchor(path, first_line),
        "local": f"{path}:{first_line}" if first_line else path,
    }


# --------------------------------------------------------------------------
# Record
# --------------------------------------------------------------------------

def compute(mission: Mapping | MissionContract, diff_text: str, *,
            executor_decision_ledger: Mapping | None = None,
            final_message: str | None = None, guarded_paths: Sequence[str] | None = None,
            base_commit: str | None = None, head_commit: str | None = None,
            manifest_digest: str | None = None) -> dict:
    """The versioned drift-and-spotlight record for one candidate diff."""
    contract = mission if isinstance(mission, MissionContract) else mission_contract(mission)
    files = parse_unified_diff(diff_text)
    verification_tests = _verification_tests(contract, files)
    guarded = list(guarded_paths if guarded_paths is not None else default_guarded_paths())
    unaddressed, unassessable, served = _criteria_drift(list(contract.success_criteria), files)
    unrequested = _unrequested(contract, files)
    transcript, transcript_source = _transcript_drift(
        files, executor_decision_ledger, final_message)
    outside = {row["path"] for row in unrequested if row["kind"] == "outside_envelope"}
    tests = [entry for entry in files if _is_test(str(entry["path"]))]
    scored = sorted(
        (_score_file(entry, guarded=guarded, outside=outside, served=served, tests=tests)
         for entry in files),
        key=lambda row: (-row["score"], row["path"]))
    top_items = (
        [_verification_test_summary(row) for row in verification_tests]
        + [f"criterion {row['index'] + 1} not addressed: {row['criterion'][:80]}"
         for row in unaddressed]
        + [f"{row['kind'].replace('_', ' ')}: {row['path']}" for row in unrequested]
        + [row["detail"] for row in transcript])
    return {
        "schema": SCHEMA, "status": "computed",
        "base_commit": base_commit, "head_commit": head_commit,
        "manifest_digest": manifest_digest,
        "files_changed": len(files),
        "lines_added": sum(entry["added"] for entry in files),
        "lines_removed": sum(entry["removed"] for entry in files),
        "drift": {
            "counts": {"verification_test_edited": len(verification_tests),
                       "criteria_unaddressed": len(unaddressed),
                       "unrequested_changes": len(unrequested),
                       "transcript_mismatch": len(transcript)},
            "verification_test_edited": verification_tests,
            "criteria_unaddressed": unaddressed,
            "criteria_unassessable": unassessable,
            "unrequested_changes": unrequested,
            "transcript": transcript,
            "transcript_source": transcript_source,
            "top": top_items[:TOP_N],
        },
        "spotlight": {"top": [row["path"] for row in scored[:TOP_N]], "files": scored},
    }


def unavailable(reason: str) -> dict:
    """The record when the diff could not be observed; never blocks."""
    return {"schema": SCHEMA, "status": "unavailable", "reason": str(reason)[:300],
            "drift": {"counts": {}, "top": []}, "spotlight": {"top": [], "files": []}}


def observe(mission: Mapping | MissionContract, *, worktree_path: str, base_commit: str, head_commit: str,
            manifest_digest: str | None = None, **kwargs) -> dict:
    """Observe the diff read-only and compute the record."""
    diff_text = observe_diff(worktree_path, base_commit, head_commit)
    return compute(mission, diff_text, base_commit=base_commit, head_commit=head_commit,
                   manifest_digest=manifest_digest, **kwargs)


def executor_final_message(run_dir: object, adapter: object) -> str:
    """The executor's final summary from the run stream, or '' when absent."""
    if not run_dir or adapter is None or not hasattr(adapter, "parse_stream"):
        return ""
    try:
        stdout = (Path(str(run_dir)) / "stdout").read_text(encoding="utf-8", errors="replace")
        return str(getattr(adapter.parse_stream(stdout), "final_message", None) or "")
    except (OSError, ValueError, TypeError, AttributeError):
        return ""


# --------------------------------------------------------------------------
# Surfaces
# --------------------------------------------------------------------------

def card_summary(record: Mapping | None) -> dict | None:
    """The bounded summary a delivery Decision card carries."""
    if not record:
        return None
    drift = record.get("drift") or {}
    files = (record.get("spotlight") or {}).get("files") or []
    return {
        "schema": record.get("schema"), "status": record.get("status"),
        "counts": dict(drift.get("counts") or {}),
        "top": list(drift.get("top") or [])[:TOP_N],
        "spotlight": [{"path": row["path"], "score": row["score"], "reason": row["reason"],
                       "anchor": row["anchor"], "local": row["local"]}
                      for row in files[:TOP_N]],
    }


def prompt_addendum(record: Mapping | None) -> str:
    """Observed drift context for the reviewer; no verdict, no instruction."""
    if not record or record.get("status") != "computed":
        return ""
    drift = record.get("drift") or {}
    counts = drift.get("counts") or {}
    lines = [
        "", "Harness drift observation (mechanical, advisory; not a verdict):",
        f"verification tests edited: {counts.get('verification_test_edited', 0)}; "
        f"criteria not addressed by the diff: {counts.get('criteria_unaddressed', 0)}; "
        f"changes no criterion asked for: {counts.get('unrequested_changes', 0)}; "
        f"transcript mismatches: {counts.get('transcript_mismatch', 0)}.",
    ]
    verification_tests = drift.get("verification_test_edited") or []
    for row in verification_tests:
        lines.append(f"- {_verification_test_summary(row)}")
        lines += [f"  - removed assertion/skip: {line}" for line in row['removed_assertions']]
        lines += [f"  - added skip: {line}" for line in row['added_skips']]
    lines += [f"- {item}" for item in (drift.get("top") or [])[len(verification_tests):]]
    files = (record.get("spotlight") or {}).get("files") or []
    if files:
        lines.append("Spotlight (files ranked by risk, highest first):")
        lines += [f"- {row['path']} ({row['score']}): {row['reason']}"
                  for row in files[:TOP_N]]
    return "\n".join(lines)
