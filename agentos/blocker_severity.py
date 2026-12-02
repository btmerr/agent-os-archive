"""Mechanical severity classification for exhausted executor fixes."""

from __future__ import annotations

from collections.abc import Iterable

SEVERITIES = frozenset({"light", "behavioral", "enforcement"})

_ENFORCEMENT = (
    "enforcement", "security", "permission", "authorization", "approval",
    "digest", "writable path", "protected path", "invariant", "policy gate",
    "sandbox", "boundary", "hard violation", "envelope",
)
_BEHAVIORAL = (
    "behavior", "functional", "incorrect", "regression", "test fail",
    "exception", "traceback", "crash", "timeout",
    "data loss", "race", "state transition", "api contract", "schema",
)
_LIGHT = (
    "wording", "copy", "typo", "documentation", "doc claim", "docs claim",
    "repo convention", "repository convention", "formatting", "lint",
    "proof formalit", "evidence formalit", "citation", "comment",
)


def _strings(value: object) -> Iterable[str]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, dict):
        return (str(item) for pair in value.items() for item in pair)
    if isinstance(value, (list, tuple, set, frozenset)):
        return (str(item) for item in value)
    return (str(value),)


def classify_blocker_severity(
    cause: object = None, blockers: object = None,
    drift_reasons: object = None, enforcement_markers: object = None,
    docs_only: bool = False, *, blocked: object = None,
    blocker_strings: object = None, candidate_diff_docs_only: bool | None = None,
) -> str:
    """Classify known signals by enforcement, behavioral, then light precedence.

    No recognized signal defaults to behavioral. The docs-only arguments remain
    compatibility inputs; they do not determine severity. Callers separately
    decide whether a light classification permits any continuation.
    """
    if blocker_strings is not None:
        blockers = (blockers, blocker_strings)
    if candidate_diff_docs_only is not None:
        docs_only = candidate_diff_docs_only
    fields = (cause, blockers, blocked, drift_reasons, enforcement_markers)
    text = " ".join(part for value in fields for part in _strings(value)).casefold()
    if enforcement_markers or any(marker in text for marker in _ENFORCEMENT):
        return "enforcement"
    if any(marker in text for marker in _BEHAVIORAL):
        return "behavioral"
    if text.strip() and any(marker in text for marker in _LIGHT):
        return "light"
    return "behavioral"


# Concise alias for callers/tests that treat the module as a classifier.
classify = classify_blocker_severity
