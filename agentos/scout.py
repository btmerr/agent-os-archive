"""The Scout report contract: schema, path allowlist, revalidation,
mission-bound recording, and primary-facts completion.

See ``agentos.mission.Scout`` for what a Scout mission is and why its
external-evidence enforcement lives in this module's report contract rather
than in prose scanning: no field here is derived from a specification's
goal, outcome, or other free text.
"""

from __future__ import annotations

import posixpath
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from .mission import Scout

_REQUIRED_REPORT_FIELDS = (
    "schema", "mission_id", "kind", "summary", "table", "evidence_refs",
)
#: Single-letter drive spellings ("C:", "c:", ...) are rejected outright,
#: whether or not a path separator follows — "C:\\Users\\x" and "C:temp"
#: are both drive-relative, never repository-relative.
_DRIVE_LETTER_PREFIXES = tuple(
    f"{letter}:" for letter in
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)


class ScoutError(RuntimeError):
    def __init__(self, code: str, detail: object = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


def reference_problem(reference: object) -> str | None:
    """Why ``reference`` fails the repository-reference allowlist, or None.

    The sole allowlist a Scout report's evidence references must pass: a
    plain relative POSIX path that remains inside the repository after
    normalization. No scheme, no absolute path, no home path, no
    traversal, no drive spelling.
    """
    if not isinstance(reference, str) or not reference.strip():
        return "must be a non-empty string"
    if reference != reference.strip():
        return "carries surrounding whitespace; store the canonical form"
    text = reference
    if "\\" in text or "\0" in text:
        return "must use forward-slash POSIX spelling with no null bytes"
    if text.startswith(_DRIVE_LETTER_PREFIXES):
        return "uses a drive-letter spelling, not a repository-relative path"
    parsed = urlsplit(text)
    if parsed.scheme or parsed.netloc:
        return "declares a URL scheme, not a repository-relative path"
    if text.startswith("~"):
        return "is a home-directory path, not a repository-relative path"
    if text.startswith("/"):
        return "is an absolute path, not a repository-relative path"
    if text != posixpath.normpath(text):
        return ("is not in normalized POSIX form; store the canonical "
                "repository-relative spelling")
    parts = PurePosixPath(text).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        return "is empty or traverses outside the repository"
    normalized = posixpath.normpath(text)
    if normalized in (".", "..") or normalized.startswith(("../", "/")):
        return "normalizes outside the repository"
    return None


def validate_report(report: object) -> list[str]:
    """Structural and reference-allowlist validation of a Scout report.

    Called both when a report is first built and again, unconditionally,
    when it is recorded — a previously validated report is never trusted on
    its own say-so.
    """
    if not isinstance(report, dict):
        return ["invalid:report"]
    problems = [f"missing:{field}" for field in _REQUIRED_REPORT_FIELDS
                if field not in report]
    if report.get("schema") != Scout.REPORT_SCHEMA:
        problems.append("invalid:schema")
    if report.get("kind") not in Scout.REPORT_KINDS:
        problems.append("invalid:kind")
    if not isinstance(report.get("mission_id"), str) or not report.get("mission_id"):
        problems.append("invalid:mission_id")
    if not isinstance(report.get("summary"), str) or not report.get("summary").strip():
        problems.append("invalid:summary")
    table = report.get("table")
    if not isinstance(table, list) or not table:
        problems.append("invalid:table")
    refs = report.get("evidence_refs")
    if not isinstance(refs, list) or not refs:
        problems.append("invalid:evidence_refs")
    else:
        problems.extend(
            f"invalid:evidence_refs.{index}" for index, ref in enumerate(refs)
            if reference_problem(ref) is not None
        )
    return problems


def build_report(
    *, kind: str, summary: str, table: list, evidence_refs: list, mission_id: str,
) -> dict:
    """Assemble one schema-valid Scout report, or raise ``ScoutError``."""
    report = {
        "schema": Scout.REPORT_SCHEMA, "mission_id": mission_id, "kind": kind,
        "summary": summary, "table": table, "evidence_refs": list(evidence_refs),
    }
    problems = validate_report(report)
    if problems:
        raise ScoutError("scout.report_invalid", problems)
    return report


def record_report(report: dict, *, mission_id: str, graph) -> object:
    """Record a Scout report as one graph Evidence node.

    The report is revalidated here, unconditionally, against the recording
    mission: a previously validated report is not trusted, since the caller
    may have mutated it or handed in one built elsewhere. ``mission_id``
    always wins over whatever the report claims — the model's own account
    of which mission produced it is not evidence.
    """
    normalized = dict(report) if isinstance(report, dict) else {}
    normalized["mission_id"] = str(mission_id)
    problems = validate_report(normalized)
    if problems:
        raise ScoutError("scout.report_invalid", problems)
    return graph.put_node(
        "Evidence", normalized, {"creator": "agentos", "mission": mission_id})


def observed_unchanged(
    *, base_commit: str, observed_commit: str, tree_clean: bool,
) -> bool:
    """Whether the repository is unchanged, derived only from these facts.

    There is no narration parameter: nothing an executor says can substitute
    for the commit comparison and the tree-clean observation.
    """
    return (
        bool(base_commit) and bool(observed_commit)
        and observed_commit == base_commit and bool(tree_clean)
    )


def latest_recorded_report(graph, mission_id: str):
    """The newest RECORDED Scout report Evidence node for a mission.

    Only nodes written by ``record_report`` count: completion judges the
    committed artifact, never a payload a caller happens to hold."""
    from .storage.node_reads import select
    if hasattr(graph, 'database'):
        return next(iter(select(graph, 'Evidence', payload={
            'schema': Scout.REPORT_SCHEMA, 'mission_id': str(mission_id)}, limit=1)), None)
    return max((node for node in graph.iter_type('Evidence')
        if node.payload.get('schema') == Scout.REPORT_SCHEMA
        and node.payload.get('mission_id') == str(mission_id)), key=lambda node: node.id, default=None)


def completion(
    graph, *, mission_id: str, base_commit: str, observed_commit: str,
    tree_clean: bool,
) -> dict:
    """Artifact-anchored primary-facts completion.

    The judged report is resolved from the graph — the latest Evidence
    node ``record_report`` committed for this mission. An unrecorded
    payload has no standing: artifact-available-only completion, and
    model narration cannot substitute for the commit comparison."""
    node = latest_recorded_report(graph, mission_id)
    unchanged = observed_unchanged(
        base_commit=base_commit, observed_commit=observed_commit,
        tree_clean=tree_clean)
    if node is None:
        return {
            "report_valid": False,
            "report_problems": ["missing:recorded_report"],
            "unchanged": unchanged,
            "complete": False,
            "evidence_id": None,
        }
    report = dict(node.payload)
    problems = validate_report(report)
    report_valid = (
        not problems and report.get("mission_id") == str(mission_id))
    return {
        "report_valid": report_valid,
        "report_problems": problems,
        "unchanged": unchanged,
        "complete": report_valid and unchanged,
        "evidence_id": node.id,
    }


__all__ = [
    "latest_recorded_report",
    "ScoutError", "reference_problem", "validate_report", "build_report",
    "record_report", "observed_unchanged", "completion",
]
